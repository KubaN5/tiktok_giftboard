#!/usr/bin/env python3
"""
Výroba overlaye z fronty na Google Drivu (běží v GitHub Actions, workflow .github/workflows/overlay.yml)
------------------------------------------------------------------------------------------------------
Sběrač na Raspberry (RECORD_UPLOAD + RECORD_OVERLAY=github) po vysílání nahraje video a události na Drive
a do <cíl>/_fronta/ uloží úlohu (JSON). Tenhle skript projde frontu, pro každou úlohu stáhne video a události,
vyrobí *_overlay.mp4 stejným kódem jako sběrač (tracker.render_overlays → overlay.py), nahraje výsledek zpátky
(<cíl>/YouTube/ + .txt s názvem a popisem, nebo <cíl>/<účet>/) a pošle zprávu na Telegram.
S YOUTUBE_UPLOAD v úloze (z .env na malině) a secrets YOUTUBE_CLIENT_ID / _SECRET / _REFRESH_TOKEN video i Shorts
rovnou nahraje na YouTube (výchozí neveřejně) a pod kandidáty na miniaturu pošle tlačítka 1–4 (obslouží je malina).

Hotové úlohy se přesunou do _fronta/hotovo/, po 3 neúspěšných pokusech do _fronta/chyba/
(zpět do fronty = přesunout soubor o složku výš a workflow spustit znovu).

Použití:  python render_job.py --remote gdrive:Shopadel [--job NAZEV.json] [--work /tmp/overlay]
Potřeba: ffmpeg, rclone (s nastaveným cílem), httpx; volitelně TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import tracker
import youtube_api

log = logging.getLogger("render_job")
MAX_ATTEMPTS = 3
TIME_BUDGET = 4.5 * 3600      # s; po této době už další úlohu nezačínat (GitHub job má limit 6 h)
QUEUE, DONE, FAILED = "_fronta", "_fronta/hotovo", "_fronta/chyba"


def rclone(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    cmd = [os.getenv("RCLONE_PATH") or "rclone", *args, "--retries", "5", "--low-level-retries", "20"]
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)


def rclone_ok(*args: str) -> bool:
    r = rclone(*args)
    if r.returncode != 0:
        log.warning("rclone %s selhal: %s", args[0], (r.stderr or "").strip()[-500:])
    return r.returncode == 0


def list_jobs(remote: str) -> list[str]:
    r = rclone("lsjson", f"{remote}/{QUEUE}", "--files-only", capture=True)
    if r.returncode != 0:
        if "directory not found" in (r.stderr or ""):
            return []
        raise SystemExit(f"Frontu {remote}/{QUEUE} se nepodařilo načíst: {(r.stderr or '').strip()[-500:]}")
    return sorted(e["Name"] for e in json.loads(r.stdout or "[]") if e["Name"].endswith(".json"))


class JobStore:
    """Náhrada tracker.Store pro popis videa: top dárce už do úlohy uložil sběrač (po konci vysílání)."""

    def __init__(self, top: list, totals: dict, alltime: list | None = None, stats: dict | None = None):
        self.top, self.totals, self.alltime, self.stats = top or [], totals or {}, alltime or [], stats or {}

    async def stream_top(self, streamer: str, stream_id: int, limit: int = 10):
        return self.top[:limit], self.totals

    async def alltime_before(self, streamer: str, stream_id: int, limit: int = 100):
        return self.alltime[:limit]                     # celkový žebříček před vysíláním (pro overlay)

    async def overlay_stats(self, streamer: str, stream_id: int):
        return self.stats                               # rekord, nováčci (sběrač je uložil po konci vysílání)


def run_url() -> str:
    if os.getenv("GITHUB_RUN_ID"):
        return (f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{os.getenv('GITHUB_REPOSITORY')}"
                f"/actions/runs/{os.getenv('GITHUB_RUN_ID')}")
    return ""


async def send(messages: list) -> None:
    """Zprávy na Telegram; položka (text, tlačítka) = zpráva s tlačítky pod ní."""
    if tracker.TELEGRAM:
        for m in messages:
            text, markup = m if isinstance(m, tuple) else (m, None)
            await tracker.TELEGRAM.send(text, retries=2, markup=markup)


async def fill_from_db(job: dict) -> None:
    """Úloha bez údajů z databáze (např. dohraná po restartu, kdy se vysílání nespárovalo): dohledá vysílání
    a celkový žebříček / rekord / top dárce přes veřejné funkce webu (publishable klíč, jen čtení)."""
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    if not url or not key or (job.get("stream_id") and job.get("stats") and "day_no" in job["stats"]
                              and job.get("alltime")):
        return
    store = tracker.Store(url, key)
    s, base = job["streamer"], job.get("base") or ""
    try:
        if not job.get("stream_id"):
            rows = await store.public_rpc("list_streams", p_streamer=s) or []
            job["stream_id"] = tracker.match_stream(rows, base)
            log.info("Vysílání k úloze dohledáno: %s", job["stream_id"])
        sid = job.get("stream_id")
        if not sid:
            return
        if not job.get("alltime"):
            job["alltime"] = await store.alltime_before(s, sid)
        if not job.get("stats"):
            job["stats"] = await store.overlay_stats(s, sid)
        elif "day_no" not in job["stats"]:              # úloha uložená před 3. 12.: doplnit pořadí vysílání v den
            job["stats"]["day_no"] = (await store.overlay_stats(s, sid)).get("day_no")
        if job.get("youtube") and not job.get("top"):
            job["top"], job["totals"] = await store.stream_top(s, sid)
    except Exception as ex:
        log.warning("Údaje z databáze pro úlohu se nepodařilo doplnit: %s", ex)
    finally:
        await store.http.aclose()


async def process(remote: str, name: str, work: Path, ffmpeg: str) -> bool:
    r = rclone("cat", f"{remote}/{QUEUE}/{name}", capture=True)
    if r.returncode != 0:
        log.warning("Úlohu %s se nepodařilo přečíst: %s", name, (r.stderr or "").strip()[-300:])
        return False
    try:
        job = json.loads(r.stdout)
        streamer, videos, events = job["streamer"], job["videos"], job["events"]
    except (ValueError, KeyError, TypeError) as ex:
        log.warning("Úloha %s je poškozená (%s) – přesouvám do %s", name, ex, FAILED)
        rclone_ok("moveto", f"{remote}/{QUEUE}/{name}", f"{remote}/{FAILED}/{name}")
        return False

    log.info("=== Úloha %s: @%s, %s video/a", name, streamer, len(videos))
    await fill_from_db(job)
    shutil.rmtree(work, ignore_errors=True)
    src, out, up = work / "src", work / "out", work / "up"
    ok = True
    local: list[Path] = []
    for v in videos:
        dest = src / streamer / Path(v).name
        log.info("Stahuji %s…", v)
        if not rclone_ok("copyto", f"{remote}/{v}", str(dest)):
            ok = False
            break
        local.append(dest)
    merged = f"{streamer}/{job['combine']}.mp4" if job.get("combine") else None
    if not ok and merged and videos and videos[0].startswith("_prace/"):
        # díly z pracovní složky už nejsou (úloha vrácená do fronty po smazání dílů) → spojené video z <účet>/.
        # Mezery mezi díly (navázání po výpadku) ve spojeném videu nejsou → overlay se po nich může o pár s rozejít.
        log.warning("Díly vysílání v _prace/ chybí – použiji spojené video %s (po navázání dílů může být "
                    "overlay posunutý o pár sekund)", merged)
        shutil.rmtree(src / streamer, ignore_errors=True)
        dest = src / streamer / Path(merged).name
        ok = rclone_ok("copyto", f"{remote}/{merged}", str(dest))
        local = [dest] if ok else []
        job["combine"] = None
    ev = src / streamer / Path(events).name
    if ok and not rclone_ok("copyto", f"{remote}/{events}", str(ev)):
        ok = False
    if ok and job.get("avatars"):                             # fotky komentujících (zip vedle událostí)
        zdest = ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))
        if not rclone_ok("copyto", f"{remote}/{job['avatars']}", str(zdest)):
            log.warning("Zip s profilovkami komentujících se nepodařilo stáhnout – komentáře budou bez fotek")

    assets = work / "assets"                                  # obrázky/GIFy pro overlay (Adél po duelu) z <cíl>/_assety
    if ok and rclone("copy", f"{remote}/_assety", str(assets)).returncode == 0 and any(assets.glob("*")):
        os.environ["OVERLAY_ASSETS"] = str(assets)
        log.info("Obrázky pro overlay: %s", ", ".join(sorted(p.name for p in assets.iterdir())))
    else:
        os.environ.pop("OVERLAY_ASSETS", None)

    if ok:
        await announce_start(name, job, local, ffmpeg)

    messages: list[str] = []
    tracker.notify = lambda *m: messages.extend(m)          # zprávy poslat až po nahrání na Drive
    albums: list[tuple[list, str, dict | None]] = []         # kandidáti na miniaturu – album až po zprávě o videu
    tracker.notify_photos = lambda photos, caption="", meta=None: albums.append((photos, caption, meta))
    privacy = (job.get("youtube") or {}).get("upload")
    yt = youtube_api.YouTube.from_env() if privacy else None
    if privacy and yt is None:
        log.warning("Úloha chce nahrát na YouTube (%s), ale chybí secrets YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / "
                    "YOUTUBE_REFRESH_TOKEN – zůstává ruční nahrání", privacy)
        messages.append("⚠️ <b>Automatický upload na YouTube je zapnutý, ale v GitHubu chybí secrets</b> "
                        "<code>YOUTUBE_CLIENT_ID</code> / <code>YOUTUBE_CLIENT_SECRET</code> / "
                        "<code>YOUTUBE_REFRESH_TOKEN</code> – video nahraj ručně.")
    tracker.YT_AUTO = yt is not None
    done: list[Path] = []
    if ok:
        ytj = job.get("youtube")                            # nastavení popisu (ne klient `yt` pro upload!)
        cfg = tracker.RecordConfig(
            ffmpeg, out, "origin", share_dir=up, overlay=True,
            youtube_dir=(up / "YouTube") if ytj else None,
            youtube_title=(ytj or {}).get("title") or tracker.DEFAULT_YT_TITLE,
            youtube_link=(ytj or {}).get("link") or "")
        (up / streamer).mkdir(parents=True, exist_ok=True)
        (out / streamer).mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        done = await tracker.render_overlays(
            streamer, local, ev, cfg, JobStore(job.get("top"), job.get("totals"), job.get("alltime"), job.get("stats")),
            job.get("stream_id"),
            combine=job.get("combine"), cleanup=[])
        log.info("Výroba trvala %.1f min", (time.monotonic() - started) / 60)
        ok = bool(done)
    if ok:
        log.info("Nahrávám výsledek na Drive…")
        # s uploadem na YouTube se kopíruje (videa jsou pak potřeba ještě lokálně), pracovní složka se maže na konci
        ok = rclone_ok("copy" if yt else "move", str(up), remote, "--drive-chunk-size", "64M")
    if ok:
        # díly vysílání a zip s profilovkami zůstávají v _prace/ ještě KEEP_WORK_DAYS dní (přerender = vrátit úlohu
        # z _fronta/hotovo do _fronta); starší se mažou na začátku každého běhu (clean_work)
        if yt:
            messages.extend(await upload_youtube(yt, privacy, up, remote, job, streamer))
            write_thumb_maps(remote, work, job, albums)
            tmp = work / "_done" / name                     # do hotovo/ i s ID videí (přerender nenahraje znovu)
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
            if rclone_ok("moveto", str(tmp), f"{remote}/{DONE}/{name}"):
                rclone_ok("deletefile", f"{remote}/{QUEUE}/{name}")
        else:
            rclone_ok("moveto", f"{remote}/{QUEUE}/{name}", f"{remote}/{DONE}/{name}")
        shown = str(up)
        fix = lambda t: t.replace(tracker.tg_escape(shown), tracker.tg_escape(remote))
        await send([(fix(m[0]), m[1]) if isinstance(m, tuple) else fix(m) for m in messages])
        if tracker.TELEGRAM:
            ids = job.get("youtube_ids") or {}
            for photos, caption, meta in albums:
                await tracker.TELEGRAM.send_photos(
                    photos, caption.replace(tracker.tg_escape(shown), tracker.tg_escape(remote)), retries=2)
                vid = ids.get((meta or {}).get("video") or "")
                if vid:
                    await tracker.TELEGRAM.send("🖼 Kterou miniaturu nastavit na YouTube? (pořadí jako v albu)",
                                                retries=2, markup=thumb_buttons(vid, len(photos)))
        log.info("Hotovo: %s", ", ".join(p.name for p in done))
    else:
        job["attempts"] = int(job.get("attempts") or 0) + 1
        final = job["attempts"] >= MAX_ATTEMPTS
        tmp = work / name
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        rclone_ok("moveto", str(tmp), f"{remote}/{FAILED if final else QUEUE}/{name}")
        if final:
            rclone_ok("deletefile", f"{remote}/{QUEUE}/{name}")
        url = run_url()
        await send([f"⚠️ <b>Overlay na GitHubu se nepovedl</b> (pokus {job['attempts']}/{MAX_ATTEMPTS})\n"
                    f"@{tracker.tg_escape(streamer)} · <code>{tracker.tg_escape(name)}</code>\n"
                    + ("Úloha přesunuta do <code>_fronta/chyba</code>." if final else "Zkusí se znovu při dalším běhu.")
                    + (f"\n<a href=\"{url}\">Log běhu</a>" if url else "")])
    shutil.rmtree(work, ignore_errors=True)
    return ok


async def announce_start(name: str, job: dict, local: list, ffmpeg: str) -> None:
    """21. 12.: zpráva na Telegram, že render začíná (u čerstvého vysílání i že Adéla dovysílala)."""
    if not tracker.TELEGRAM or os.getenv("RENDER_START_NOTICE", "1").strip().lower() in ("0", "ne", "no", "false"):
        return
    try:
        dur = 0.0
        for v in local:
            dur += await tracker.video_duration(ffmpeg, v) or 0.0
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})", name)
        start = (datetime(*map(int, m.groups()), tzinfo=ZoneInfo("Europe/Prague")) if m else None)
        h, mi = divmod(int(dur // 60), 60)
        length = (f"{h} h {mi} min" if h else f"{mi} min") if dur else ""
        when = f"{start.day}.{start.month}.{start.year} {start:%H:%M}" if start else name
        fresh = (start is not None and not job.get("attempts") and not job.get("youtube_ids")
                 and datetime.now(start.tzinfo) - start - timedelta(seconds=dur) < timedelta(hours=2))
        head = "🔴 <b>Adéla dovysílala</b> – startuje render" if fresh else "🎬 <b>Startuje render</b>"
        await send([f"{head}\nVysílání {tracker.tg_escape(when)}" + (f" · {length}" if length else "")
                    + ("\nO hotovém videu ti dám vědět." if fresh else "")])
    except Exception as ex:                                   # zpráva je jen pro info – render kvůli ní nespadne
        log.warning("Zpráva o startu renderu se nepovedla: %s", ex)


def is_short(video: Path) -> bool:
    return "_short" in video.stem and not video.stem.endswith("_overlay")


async def upload_youtube(yt: "youtube_api.YouTube", privacy: str, up: Path, remote: str, job: dict,
                         streamer: str) -> list:
    """Nahraje hotová videa z <práce>/up/YouTube (hlavní video první, pak Shorts). ID ukládá do job["youtube_ids"]
    (klíč = název souboru) – přerender stejné úlohy už nahrané video nenahraje podruhé. Vrací zprávy na Telegram."""
    esc = tracker.tg_escape
    ids: dict = job.setdefault("youtube_ids", {})
    cz = youtube_api.PRIVACY_CZ.get(privacy, privacy)
    msgs: list[str] = []
    main: tuple[int, str] | None = None                  # (index zprávy, id) hlavního videa – tlačítka až nakonec
    shorts: list[str] = []
    main_title = ""                                     # hlavní video jde první – Shorts na něj odkážou
    for v in sorted((up / "YouTube").glob("*.mp4"), key=lambda p: (is_short(p), p.name)):
        short = is_short(v)
        drive = f"{remote}/YouTube/{v.name}"
        try:
            title, desc = youtube_api.parse_info(v.with_suffix(".txt"))
        except Exception as ex:
            log.warning("YouTube: %s – %s", v.name, ex)
            msgs.append(f"⚠️ <b>Upload na YouTube se nepovedl</b> ({esc(ex)})\nNahraj ručně: 📁 <code>{esc(drive)}</code>")
            continue
        if v.name in ids:
            if short:
                shorts.append(ids[v.name])
            else:
                main_title = title
            log.info("YouTube: %s už je nahrané (%s) – přeskakuji", v.name, ids[v.name])
            msgs.append(f"ℹ️ Video už bylo na YouTube nahrané dřív: "
                        f"<a href=\"{youtube_api.watch_url(ids[v.name], short)}\">{esc(title)}</a>")
            continue
        log.info("YouTube: nahrávám %s (%.2f GB, %s)…", v.name, v.stat().st_size / 1e9, privacy)
        started = time.monotonic()
        try:
            res = await yt.upload(v, title, desc, privacy)
        except Exception as ex:
            log.warning("YouTube: upload %s selhal: %s", v.name, ex)
            msgs.append(f"⚠️ <b>Upload {'Shortu' if short else 'videa'} na YouTube se nepovedl</b>\n"
                        f"{esc(str(ex)[:400])}\n\nNahraj ručně: 📁 <code>{esc(drive)}</code>\n"
                        f"Název (klepnutím zkopíruješ):\n<code>{esc(title)}</code>")
            if not short:
                msgs.append(f"Popis:\n<pre>{esc(desc[:3500])}</pre>")
            continue
        vid = res["id"]
        ids[v.name] = vid
        log.info("YouTube: hotovo za %.1f min → %s (viditelnost %s)", (time.monotonic() - started) / 60, vid,
                 res.get("privacy"))
        link = f"<a href=\"{youtube_api.watch_url(vid, short)}\">{esc(title)}</a>"
        if short:
            shorts.append(vid)
            msg = f"📱 <b>Short nahrán na YouTube</b> ({cz})\n{link}"
            if main_title:                              # 21. 12.: API související video neumí → ručně ve Studiu
                msg += (f"\n🔗 Související video nastavíš v <a href=\"{youtube_api.studio_url(vid)}\">YouTube Studiu</a>"
                        f" → Související video → „{esc(main_title)}“")
        else:
            main = (len(msgs), vid)
            main_title = title
            sync = v.with_suffix(".sync.json")         # 14. 12.: pro odkazy ▶️ na webu (zapíše malina)
            if sync.exists():
                rclone_ok("copyto", str(sync), f"{remote}/{youtube_api.sync_map_name(vid)}")
            msg = (f"✅ <b>Video nahráno na YouTube</b> ({cz})\n@{esc(streamer)} · {link}\n"
                   f"Zkontroluj a zveřejni v <a href=\"{youtube_api.studio_url(vid)}\">YouTube Studiu</a>.")
            playlist = ((job.get("youtube") or {}).get("playlist") or "").strip()
            if playlist:                                # 8. 12.: jen hlavní video, Shorts ne
                try:
                    await yt.add_to_playlist(vid, playlist)
                    log.info("YouTube: %s zařazeno do playlistu %s", vid, playlist)
                    msg += f"\n📂 Zařazeno do playlistu „{esc(playlist)}“."
                except Exception as ex:
                    log.warning("YouTube: zařazení %s do playlistu %s selhalo: %s", vid, playlist, ex)
                    msg += f"\n⚠️ Do playlistu „{esc(playlist)}“ se nezařadilo: {esc(str(ex)[:300])}"
        got = res.get("privacy")
        if got and got != privacy:
            msg += (f"\n⚠️ YouTube ho nastavil jako <b>{esc(youtube_api.PRIVACY_CZ.get(got, got))}</b> místo {cz} – "
                    "zámek neověřených API projektů možná pořád platí.")
        if (got or privacy) != "public":                 # 14. 12.: tlačítko „Zveřejnit“ (obslouží malina)
            msgs.append((msg, youtube_api.publish_buttons(vid, short=short)))
        else:
            msgs.append(msg)
    if main is not None and isinstance(msgs[main[0]], tuple):
        i, vid = main
        msgs[i] = (msgs[i][0], youtube_api.publish_buttons(vid, len(shorts)))
        if shorts:
            write_publish_map(remote, vid, [vid, *shorts])
    return msgs


def write_publish_map(remote: str, vid: str, videos: list[str]) -> None:
    """<cíl>/_youtube/<id>.publish.json – co zveřejní tlačítko „Zveřejnit vše“ (hlavní video + Shorts)."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "publish.json"
        f.write_text(json.dumps({"videos": videos}), encoding="utf-8")
        rclone_ok("copyto", str(f), f"{remote}/{youtube_api.publish_map_name(vid)}")


def write_thumb_maps(remote: str, work: Path, job: dict, albums: list) -> None:
    """<cíl>/_youtube/<id>.json = cesty ke kandidátům na miniaturu na Drivu (pro tlačítka 1–4, obslouží malina)."""
    ids = job.get("youtube_ids") or {}
    for _, _, meta in albums:
        vid = ids.get((meta or {}).get("video") or "")
        if not vid or not meta.get("files"):
            continue
        f = work / "_youtube" / f"{vid}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(youtube_api.thumb_map([f"_miniatury/{n}" for n in meta["files"]], meta["video"]),
                     encoding="utf-8")
        rclone_ok("copyto", str(f), f"{remote}/{youtube_api.thumb_map_name(vid)}")


def thumb_buttons(vid: str, count: int) -> dict:
    return {"inline_keyboard": [[{"text": str(n), "callback_data": f"ytt:{vid}:{n}"} for n in range(1, count + 1)]]}


KEEP_WORK_DAYS = int(os.getenv("KEEP_WORK_DAYS", "14"))


def clean_work(remote: str) -> None:
    """Smaže pracovní soubory (díly vysílání, zipy s profilovkami) starší než KEEP_WORK_DAYS dní."""
    if rclone("lsf", f"{remote}/_prace", "--max-depth", "1", capture=True).returncode != 0:
        return
    rclone("delete", f"{remote}/_prace", "--min-age", f"{KEEP_WORK_DAYS}d")
    rclone("rmdirs", f"{remote}/_prace", "--leave-root")


def redo(remote: str, name: str) -> None:
    """1. 1. 2027: přerender – vrátí hotovou úlohu do fronty. Úloha, která měla jít na YouTube, ale nemá uložená ID
    nahraných videí, se odmítne (nahrála by se podruhé)."""
    r = rclone("cat", f"{remote}/{DONE}/{name}", capture=True) if name else None
    if r is None or r.returncode != 0:
        raise SystemExit(f"Přerender: úloha „{name}“ v {remote}/{DONE} není")
    job = json.loads(r.stdout)
    if (job.get("youtube") or {}).get("upload") and not job.get("youtube_ids"):
        raise SystemExit(f"Přerender: úloha {name} nemá ID videí z YouTube – nahrála by se podruhé")
    log.info("Přerender %s, na YouTube už je: %s", name, job.get("youtube_ids") or "nic")
    if not rclone_ok("copyto", f"{remote}/{DONE}/{name}", f"{remote}/{QUEUE}/{name}"):
        raise SystemExit(f"Přerender: úlohu {name} se nepodařilo vrátit do fronty")


async def main() -> int:
    p = argparse.ArgumentParser(description="Overlay videí z fronty na Google Drivu")
    p.add_argument("--remote", default=os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel")
    p.add_argument("--job", default="", help="jen informativně – zpracuje se vždy celá fronta (tahle úloha první)")
    p.add_argument("--redo", action="store_true", help="vrátit hotovou úlohu --job do fronty a vyrobit znovu")
    p.add_argument("--work", type=Path, default=Path(os.getenv("RUNNER_TEMP") or "/tmp") / "overlay")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tracker.log = logging.getLogger("collector")
    tracker.TELEGRAM = tracker.Telegram.from_env()
    ffmpeg = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg nebyl nalezen")
    remote = a.remote.rstrip("/")
    clean_work(remote)
    if a.redo:
        redo(remote, a.job)
    jobs = list_jobs(remote)
    if a.job in jobs:
        jobs.remove(a.job)
        jobs.insert(0, a.job)
    if not jobs:
        log.info("Fronta %s/%s je prázdná – není co dělat", remote, QUEUE)
        return 0
    log.info("Ve frontě: %s", ", ".join(jobs))
    start, failed = time.monotonic(), 0
    for name in jobs:
        if time.monotonic() - start > TIME_BUDGET:
            log.info("Došel čas – zbytek fronty zpracuje další běh")
            break
        if not await process(remote, name, a.work, ffmpeg):
            failed += 1
    if tracker.BACKGROUND:                               # 22. 12.: dořeší zprávy na Telegram poslané na pozadí
        await asyncio.wait(list(tracker.BACKGROUND), timeout=60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
