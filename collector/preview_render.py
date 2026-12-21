#!/usr/bin/env python3
"""
Zkušební render vzhledů overlaye (14. 12. 2026) – workflow .github/workflows/nahled.yml
------------------------------------------------------------------------------------
Vezme nejnovější hotovou úlohu z <cíl>/_fronta/hotovo (skutečné vysílání: video, události, profilovky komentujících,
celkový žebříček z databáze), najde v prvním dílu nejrušnější úsek (dary + komentáře) a vyrobí z něj krátké video
v každém vzhledu ze souboru .github/nahled.txt. Videa nahraje na Drive do <cíl>/_nahledy/<čas>/ a menší verzi
(720p) pošle na Telegram. Na YouTube nic nenahrává a nic dalšího nemění.

nahled.txt: řádek „název: PROMENNA=hodnota PROMENNA=hodnota …“; volitelně „delka: 90“, „uloha: <soubor úlohy>“,
„start: 1234“ (sekunda prvního dílu), „usek: duel“ (celý duel s nejvíc dary z nejnovějšího vysílání s duelem).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import httpx

import render_job
import tracker

log = logging.getLogger("nahled")


def read_config(path: Path) -> tuple[dict, list[tuple[str, dict]]]:
    opts, variants = {}, []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        name, rest = (x.strip() for x in line.split(":", 1))
        if name.lower() in ("delka", "uloha", "start", "usek", "dily", "miniatury", "asset", "dil"):
            opts[name.lower()] = rest
            continue
        env = {}
        for tok in shlex.split(rest):
            if "=" in tok:
                k, v = tok.split("=", 1)
                env[k] = v
        variants.append((name, env))
    return opts, variants


def duration(ffmpeg: str, video: Path) -> float:
    probe = shutil.which("ffprobe") or str(Path(ffmpeg).with_name("ffprobe"))
    r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def busiest(events: list[dict], t0: float, dur: float, length: float, skip: list | None = None) -> float:
    """Začátek (s od začátku dílu) úseku délky `length` s nejvíc dary a komentáři (dary ×3, duely ×2)."""
    w = {"gift": 3, "comment": 1, "battle": 2, "score": 0.2}
    pts = [(e["t"] - t0, w[e["type"]]) for e in events if e.get("type") in w and e.get("t")]
    best, best_s = 60.0, -1.0
    s = 60.0
    while s + length < dur - 5:
        score = sum(v for t, v in pts if s <= t < s + length)
        if skip and any(s < b and s + length > a for a, b in skip):     # úsek bez duelu
            score = -1
        if score > best_s:
            best, best_s = s, score
        s += 15
    return best


async def send_video(path: Path, caption: str, length: float = 0) -> None:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat or path.stat().st_size > 49 * 1024 * 1024:
        return
    w, h = ("1280", "720") if path.stat().st_size > 0 else ("", "")
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=width,height",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip().split(",")
    if len(probe) == 2:
        w, h = probe
    async with httpx.AsyncClient(timeout=300) as http:
        with path.open("rb") as f:
            r = await http.post(f"https://api.telegram.org/bot{token}/sendVideo",
                                # rozměry posílat vždy – bez nich Telegram občas video zobrazí roztažené / smáčknuté
                                data={"chat_id": chat, "caption": caption, "supports_streaming": "true",
                                      "width": w, "height": h, "duration": str(int(length))},
                                files={"video": (path.name, f, "video/mp4")})
        if r.status_code != 200:
            log.warning("Telegram video %s: %s %s", path.name, r.status_code, r.text[:200])


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tracker.TELEGRAM = tracker.Telegram.from_env()
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    opts, variants = read_config(Path(sys.argv[1] if len(sys.argv) > 1 else "../.github/nahled.txt"))
    length = float(opts.get("delka") or 90)
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "nahled"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    duel = (opts.get("usek") or "").lower().startswith("duel")
    names = [opts["uloha"]] if opts.get("uloha") else sorted(
        (f["Name"] for f in json.loads(render_job.rclone("lsjson", f"{remote}/_fronta/hotovo", "--files-only",
                                                         capture=True).stdout or "[]") if f["Name"].endswith(".json")),
        reverse=True)
    if not names:
        raise SystemExit("V _fronta/hotovo není žádná úloha")
    import overlay
    pick = None
    for name in names[:15]:                       # u duelu: nejnovější vysílání, ve kterém nějaký duel byl
        job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
        ev = work / Path(job["events"]).name
        if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
            continue
        events = overlay.load_events(ev)
        if not duel:
            vid = job["videos"][0]
            if (opts.get("usek") or "").lower().startswith("vypnut"):   # 20. 12.: díl, ve kterém vypnutí začalo
                offs = overlay.comments_off(events, float("inf"))
                if offs:
                    w_ = max(offs, key=lambda w: sum(1 for e in events if e.get("type") == "gift"
                                                     and w[0] <= e["t"] < w[1]))
                    a_ = w_[1] - 1 if "konec" in opts["usek"].lower() else w_[0]   # „vypnute-konec“ = zapnutí
                    for t, f in sorted((float(e["t"]), e.get("file")) for e in events if e.get("type") == "part"):
                        if t <= a_ and f:
                            vid = next((v for v in job["videos"] if Path(v).stem in (f, f + "_dil1")), vid)
            if opts.get("dil"):                     # 21. 12.: „dil: 5“ = díl vysílání (start pak od jeho začátku)
                # „dil: 2+5“ = od startu do konce dílu 2 a hned za ním začátek dílu 5 (jako ve spojeném videu)
                ids = [x.strip() for x in opts["dil"].split("+")]
                find = lambda i: next((v for v in job["videos"] if Path(v).stem.endswith(f"_dil{i}")), None)
                vid = find(ids[0]) or vid
                opts["_navaz"] = find(ids[1]) if len(ids) > 1 else None
            pick = (name, job, ev, events, vid, None)
            break
        gifts = [e["t"] for e in events if e.get("type") == "gift"]
        battles = [b for b in overlay.parse_battles(events) if b.get("finish") or b.get("end_at")]
        if "prohra" in (opts.get("usek") or "").lower():   # 20. 12.: „usek: duel-prohra“ = jen prohrané duely
            ours = overlay.our_side(events, job["streamer"])

            def lost(b: dict) -> bool:
                tk = (b.get("outcome") or {}).get(ours)
                if tk:
                    return tk == "LOSE"
                sc = b["scores"][-1][1] if b["scores"] else {}
                return bool(sc) and ours in sc and sc[ours] < max(v for k, v in sc.items() if k != ours) \
                    if len(sc) > 1 else False
            battles = [b for b in battles if b.get("finish") and lost(b)]
        if battles:                               # duel s nejvíc dary
            b = max(battles, key=lambda b: sum(1 for g in gifts if b["start"] <= g <= (b["finish"] or b["end_at"])))
            parts = sorted((float(e["t"]), e.get("file")) for e in events if e.get("type") == "part")
            vid = job["videos"][0]
            for t, f in parts:                    # díl, ve kterém duel začal
                if t <= b["start"] and f:
                    vid = next((v for v in job["videos"] if Path(v).stem in (f, f + "_dil1")), vid)
            pick = (name, job, ev, events, vid, b)
            break
        log.info("%s: bez duelu, zkouším starší vysílání", name)
    if pick is None:
        raise SystemExit("Žádné vysílání s duelem v posledních úlohách" if duel else "Úlohu se nepodařilo načíst")
    name, job, ev, events, vid, battle = pick
    log.info("Úloha %s: @%s, díl %s", name, job["streamer"], Path(vid).name)
    await render_job.fill_from_db(job)
    video = work / Path(vid).name
    if not render_job.rclone_ok("copyto", f"{remote}/{vid}", str(video)):
        if job.get("combine") and len(job["videos"]) == 1:
            video = work / f"{job['combine']}.mp4"
            if not render_job.rclone_ok("copyto", f"{remote}/{job['streamer']}/{job['combine']}.mp4", str(video)):
                raise SystemExit("Video vysílání se nepodařilo stáhnout")
        else:
            raise SystemExit("Video vysílání se nepodařilo stáhnout")
    if job.get("avatars"):
        render_job.rclone_ok("copyto", f"{remote}/{job['avatars']}",
                             str(ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))))
    video2 = None
    if opts.get("_navaz"):
        video2 = work / Path(opts["_navaz"]).name
        if not render_job.rclone_ok("copyto", f"{remote}/{opts['_navaz']}", str(video2)):
            video2 = None
    extra = []
    if job.get("alltime"):
        p = work / "alltime.json"
        p.write_text(json.dumps(job["alltime"], ensure_ascii=False), encoding="utf-8")
        extra += ["--alltime", str(p)]
    if job.get("stats"):
        p = work / "stats.json"
        p.write_text(json.dumps(job["stats"], ensure_ascii=False), encoding="utf-8")
        extra += ["--stats", str(p)]

    # 20. 12.: obrázky / videa po duelu jako ve výrobě z <cíl>/_assety; soubory v .github/assety-test je nahradí
    # (stejný název bez přípony) a „asset: prohra6“ nechá z dané skupiny jen ten jeden (aby byl vidět v náhledu)
    assets = work / "assets"
    render_job.rclone("copy", f"{remote}/_assety", str(assets))
    test = Path(__file__).resolve().parent.parent / ".github" / "assety-test"
    if test.is_dir():
        assets.mkdir(exist_ok=True)
        for f in test.iterdir():
            for old in assets.glob(f.stem + ".*"):
                old.unlink()
            shutil.copy2(f, assets / f.name)
    if opts.get("asset"):
        want = opts["asset"].strip().lower()
        group = want.rstrip("0123456789 _-")
        for f in list(assets.glob("*")):
            if f.stem.lower().startswith(group) and f.stem.lower() != want:
                f.unlink()
    if assets.is_dir() and any(assets.glob("*")):
        os.environ["OVERLAY_ASSETS"] = str(assets)
        log.info("Obrázky po duelu: %s", ", ".join(sorted(p.name for p in assets.iterdir())))

    t0 = overlay.part_start(events, video)
    dur = duration(ffmpeg, video)
    segs = []                                     # (popisek, začátek, délka)
    if battle:                                    # celý duel: 15 s před startem až 25 s po konci (výsledek)
        st = max(0.0, battle["start"] - t0 - 15)
        segs.append(("duel", st, min(dur - st, (battle["finish"] or battle["end_at"]) - t0 + 25 - st)))
    if (opts.get("usek") or "").lower().startswith("vypnut"):   # 19. 12.: „usek: vypnute“ = vypnuté komentáře
        offs = overlay.comments_off(events, t0 + dur)
        if offs:
            a_, b_ = max(offs, key=lambda w: sum(1 for e in events if e.get("type") == "gift" and w[0] <= e["t"] < w[1]))
            if "konec" in opts["usek"].lower():  # 20. 12.: jen chvíle zapnutí (40 s před, 20 s po)
                st = max(0.0, b_ - t0 - 40)
                segs.append(("zapnutí komentářů", st, min(dur - st, 60.0)))
            else:
                st = max(0.0, a_ - t0 - 10)
                segs.append(("vypnuté komentáře", st, min(dur - st, max(length, b_ - a_ + 30))))
    elif not battle or "bez" in (opts.get("usek") or ""):   # „usek: duel+bez“ = navíc nejrušnější úsek mimo duely
        skip = [(b["start"] - t0 - 20, (b["finish"] or b["end_at"] or b["start"] + 330) - t0 + 30)
                for b in overlay.parse_battles(events)]
        st = float(opts["start"]) if opts.get("start") and not battle else busiest(events, t0, dur, length, skip)
        segs.append(("bez duelu" if battle else "", st, max(5.0, dur - st) if opts.get("_navaz") else length))
    for tag, st, ln in segs:
        log.info("Úsek %s %d:%02d – %d:%02d z %d min", tag, st // 60, st % 60, (st + ln) // 60, (st + ln) % 60, dur // 60)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    dest = f"{remote}/_nahledy/{stamp}"
    done = []
    total = len(variants) * len(segs)
    n = 0
    for tag, start, length in segs:
        for vname, env in variants:
            n += 1
            label = vname + (f" – {tag}" if tag else "")
            out = work / f"{n:02d}_{label.replace(' – ', ' ')}.mp4"
            log.info("=== %s (%s)", label, " ".join(f"{k}={v}" for k, v in env.items()))
            r = subprocess.run([sys.executable, "overlay.py", str(video), "--events", str(ev), "--out", str(out),
                                "--start", f"{start:.1f}", "--duration", f"{length:.1f}", "--crf", "22", *extra],
                               env={**os.environ, **env}, capture_output=True, text=True)
            if r.returncode != 0 or not out.exists():
                log.warning("%s se nepovedl: %s", label, (r.stderr or "")[-800:])
                continue
            if video2 is not None:                        # 21. 12.: navazující díl (dil: 2+5)
                out2 = out.with_name(out.stem + "_navaz.mp4")
                r2 = subprocess.run([sys.executable, "overlay.py", str(video2), "--events", str(ev), "--out", str(out2),
                                     "--start", "0", "--duration", f"{length:.1f}", "--crf", "22", *extra],
                                    env={**os.environ, **env}, capture_output=True, text=True)
                if r2.returncode == 0 and out2.exists():
                    both = out.with_name(out.stem + "_spoj.mp4")
                    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(out), "-i", str(out2), "-filter_complex",
                                    "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]", "-map", "[v]", "-map", "[a]",
                                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac",
                                    str(both)], capture_output=True)
                    if both.exists():
                        both.replace(out)
                else:
                    log.warning("Navazující díl se nepovedl: %s", (r2.stderr or "")[-800:])
            render_job.rclone_ok("copyto", str(out), f"{dest}/{out.name}")
            small = out.with_name(out.stem + "_720p.mp4")
            # 15. 12.: YouTube některé 720p verze nezpracoval („Zpracování zrušeno“, soubor jinak v pořádku); se
            # standardním 30 fps, GOP 2 s a profilem High prošly → stejné nastavení i tady
            subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(out), "-vf", "scale=1280:720,setsar=1", "-r", "30",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-profile:v", "high",
                            "-pix_fmt", "yuv420p", "-g", "60", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                            "-movflags", "+faststart", str(small)], capture_output=True)
            if small.exists() and small.stat().st_size > 48 * 1024 * 1024:    # dlouhý duel → menší rozlišení
                subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(out), "-vf", "scale=854:480,setsar=1", "-c:v",
                                "libx264", "-preset", "veryfast", "-crf", "30", "-c:a", "aac", "-b:a", "64k",
                                "-movflags", "+faststart", str(small)], capture_output=True)
            if small.exists():
                await send_video(small, label, length)
            done.append(out.name)
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send(
            f"🎬 <b>Zkušební render vzhledů hotový</b> ({len(done)} z {total})\n"
            f"Vysílání {tracker.tg_escape(name.replace('.json', ''))}\n"
            f"Plná kvalita na Drivu: <code>{tracker.tg_escape(dest)}</code>")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
