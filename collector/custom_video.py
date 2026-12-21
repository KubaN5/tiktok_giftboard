#!/usr/bin/env python3
"""
Vlastní video v našem layoutu (17. 12. 2026) – workflow .github/workflows/vlastni-video.yml
-------------------------------------------------------------------------------------------
Libovolné video z Drivu (např. sestříhaný projekt) do vzhledu overlaye bez dat vysílání: vlevo jen „Celkově – top 3“
z databáze (aktuální stav), „Top dárci vysílání“ a komentáře prázdné, bez štítku „Aktuálně vybráno“ (OVERLAY_PLAIN=1).
Vzhled = ostrý (proměnné v workflow), ne vánoční. Výsledek na Drive <cíl>/_nahledy/vlastni/<název>_overlay.mp4,
náhled jednoho snímku a zpráva na Telegram. Databáze, fronta ani YouTube se nemění.

Konfigurace .github/vlastni-video.txt: „video: _prace/Video Project 4.mp4“ (cesta na Drivu), volitelně „cekat: 90“
(minut čekat, než se soubor na Drive nahraje), „ucet: a_d_e_ll_o_ff_i_c_i_a_l_“, „profilovky: _prace/x.avatars.zip“,
„miniatura: Zpět v pekle!“ (kandidáti na miniaturu s tímto nápisem místo částky), „styl: peklo“ (vzhled miniatury),
„jen miniatury: ano“ (video už je hotové na Drivu → jen miniatury z něj), „live: ne“ (miniatura bez štítku LIVE),
„nahled miniatur: ano“ (zmenšené kandidáty do logu – diag_dump), „youtube: ano“ + „titulek: …“ + „vybrana: N“
(nahrát hotové video neveřejně na YouTube a nastavit N-tého kandidáta jako miniaturu).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

import render_job
import tracker

log = logging.getLogger("vlastni-video")


def read_cfg(path: Path) -> dict:
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        cfg[k.strip().lower()] = v.strip()
    return cfg


def alltime(streamer: str) -> list[dict]:
    """Celkový žebříček teď (stejné RPC jako web, veřejný klíč)."""
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/rpc/leaderboard"
    key = os.environ["SUPABASE_PUBLISHABLE_KEY"]
    r = httpx.post(url, headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=30,
                   json={"p_streamer": streamer, "p_period": "all", "p_limit": 100})
    r.raise_for_status()
    return [{"user_id": str(x.get("user_id")), "unique_id": x.get("unique_id"), "nickname": x.get("nickname"),
             "diamonds": int(x.get("diamonds") or 0)} for x in r.json() or [] if int(x.get("diamonds") or 0) > 0]


async def make_thumbs(cfg: dict, video: Path, name: str, folder: str, ffmpeg: str) -> None:
    """Kandidáti na miniaturu z hotového videa: snímky rovnoměrně po videu, nápis z „miniatura:“ místo částky."""
    if cfg.get("styl"):
        os.environ["THUMB_STYLE"] = cfg["styl"]
    if (cfg.get("live") or "").lower() in ("ne", "0", "no"):
        os.environ["THUMB_LIVE"] = "0"
    import thumbs                                        # až po nastavení stylu (čte se při importu)
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                str(video)], capture_output=True, text=True).stdout.strip() or 0)
    n = int(cfg.get("pocet") or 8)
    moments = [{"t": round(dur * (i + 0.5) / n, 1), "kind": "gift", "score": 1} for i in range(n)]
    out_dir = video.parent / "miniatury"
    views, canvas = None, None
    side = video.with_suffix(".thumbs.json")             # kde je v overlayi obraz (po renderu je soubor vedle videa)
    if side.exists():
        info = json.loads(side.read_text(encoding="utf-8"))
        views, canvas = info.get("views"), info.get("canvas")
    if cfg.get("obraz"):                                 # ručně „obraz: x,y,w,h“ (na plátně 1920×1080)
        views, canvas = [[0, 1e7, [int(v) for v in cfg["obraz"].split(",")]]], [1920, 1080]
    files = thumbs.make(ffmpeg, video, moments, cfg["miniatura"], out_dir, dur, count=n, views=views, canvas=canvas)
    if not files:
        log.warning("Miniatury: žádný snímek")
        return
    for f in files:
        render_job.rclone_ok("copyto", str(f), f"{folder}/miniatury_{name}/{f.name}")
    log.info("Miniatury: %s", ", ".join(f.name for f in files))
    if (cfg.get("nahled miniatur") or "").lower() in ("ano", "1"):
        from PIL import Image
        small = []
        for f in files:
            im = Image.open(f).convert("RGB")
            im.thumbnail((480, 270))
            sp = f.with_name(f"nahled_{f.name}")
            im.save(sp, quality=70)
            small.append(str(sp))
        subprocess.run([sys.executable, str(Path(__file__).with_name("diag_dump.py")), *small], check=False,
                       env={**os.environ, "DUMP_MAX": "2000"})
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send_photos([(f.name, f.read_bytes()) for f in files][:10],
                                           f"🖼 <b>Kandidáti na miniaturu</b> · {tracker.tg_escape(name)} · "
                                           f"„{tracker.tg_escape(cfg['miniatura'])}“\nDrive: <code>"
                                           f"{tracker.tg_escape(folder)}/miniatury_{tracker.tg_escape(name)}</code>")


async def set_thumb(cfg: dict, out: Path, vid: str) -> int:
    from youtube_api import YouTube
    yt = YouTube.from_env()
    n = int(cfg.get("vybrana") or 1)
    thumb = out.parent / "miniatury" / f"{out.stem}_miniatura_{n}.jpg"
    if not yt or not thumb.exists():
        log.warning("Miniaturu nejde nastavit (YouTube %s, soubor %s)", bool(yt), thumb.exists())
        return 1
    await yt.set_thumbnail(vid, thumb.read_bytes())
    log.info("Miniatura č. %d nastavena u https://youtu.be/%s", n, vid)
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send_photos([(thumb.name, thumb.read_bytes())],
                                           f"🖼 Nová miniatura nastavena: https://youtu.be/{vid}")
    return 0


async def upload(cfg: dict, out: Path, name: str) -> int:
    """Hotové video neveřejně na YouTube + vybraný kandidát jako miniatura, odkaz na Telegram."""
    from youtube_api import YouTube
    yt = YouTube.from_env()
    if not yt:
        log.warning("Chybí YOUTUBE_* secrets")
        return 1
    title = cfg.get("titulek") or name
    r = await yt.upload(out, title, cfg.get("popis") or "Galerie hanby – Shopaholic Adel", privacy="unlisted")
    vid = r["id"]
    log.info("Nahráno → https://youtu.be/%s (%s)", vid, r.get("privacy"))
    n = int(cfg.get("vybrana") or 1)
    thumb = out.parent / "miniatury" / f"{out.stem}_miniatura_{n}.jpg"
    note = ""
    if thumb.exists():
        try:
            await yt.set_thumbnail(vid, thumb.read_bytes())
            note = f"\nMiniatura: kandidát č. {n}"
        except Exception as ex:
            note = f"\n⚠️ Miniatura se nenastavila: {tracker.tg_escape(str(ex)[:200])}"
    log.info("Miniatura %s: %s", thumb.name, note.strip())
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send(f"📺 <b>{tracker.tg_escape(title)}</b> na YouTube (neveřejné)\n"
                                    f"https://youtu.be/{vid}{note}")
    return 0


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = read_cfg(Path(sys.argv[1]))
    remote = os.getenv("DRIVE_REMOTE", "gdrive:Shopadel")
    ffmpeg = __import__("shutil").which("ffmpeg") or "ffmpeg"
    tracker.TELEGRAM = tracker.Telegram.from_env()
    src_rel = cfg["video"]
    streamer = cfg.get("ucet") or "a_d_e_ll_o_ff_i_c_i_a_l_"
    name = Path(src_rel).stem
    work = Path(os.getenv("RUNNER_TEMP", "/tmp")) / "vlastni"
    work.mkdir(parents=True, exist_ok=True)
    folder = f"{remote}/_nahledy/vlastni"
    if cfg.get("soubor"):                                # 21. 12.: hotové video z repa (např. Short) rovnou na YouTube
        out = Path(__file__).resolve().parent.parent / cfg["soubor"]
        return await upload(cfg, out, out.stem)
    if (cfg.get("jen miniatury") or "").lower() in ("ano", "1", "yes"):   # video už je hotové na Drivu
        out = work / f"{name}_overlay.mp4"
        if not render_job.rclone_ok("copyto", f"{folder}/{out.name}", str(out)):
            log.warning("Hotové video %s na Drivu není", out.name)
            return 1
        await make_thumbs(cfg, out, name, folder, ffmpeg)
        if cfg.get("youtube id"):                        # video už na YouTube je → jen vyměnit miniaturu
            return await set_thumb(cfg, out, cfg["youtube id"])
        if (cfg.get("youtube") or "").lower() in ("ano", "1"):
            return await upload(cfg, out, name)
        return 0

    # video může být ještě na cestě na Drive (Disk Google v počítači nahrává) → počkat
    video = work / f"{name.replace(' ', '_')}.mp4"
    deadline = time.monotonic() + float(cfg.get("cekat") or 90) * 60
    while True:
        if render_job.rclone_ok("copyto", f"{remote}/{src_rel}", str(video)) and video.exists():
            break
        if time.monotonic() > deadline:
            msg = f"⚠️ Video <code>{tracker.tg_escape(src_rel)}</code> na Drivu není ani po čekání"
            log.warning(msg)
            if tracker.TELEGRAM:
                await tracker.TELEGRAM.send(msg)
            return 1
        log.info("Video na Drivu zatím není – zkusím za 2 min")
        await asyncio.sleep(120)
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height,r_frame_rate:format=duration",
                           "-of", "compact", str(video)], capture_output=True, text=True).stdout
    log.info("Video: %s", info.replace("\n", " | "))

    # prázdné události (bez darů a komentářů) + profilovky z posledního vysílání (fotky celkových top 3)
    ev = work / f"{name.replace(' ', '_')}.events.jsonl"
    ev.write_text("", encoding="utf-8")
    zips = [cfg["profilovky"]] if cfg.get("profilovky") else sorted(
        (z for z in render_job.rclone("lsf", f"{remote}/_prace", "--include", "20*.avatars.zip",
                                      capture=True).stdout.split() if z), reverse=True)[:1]
    for z in zips:
        z = z if "/" in z else f"_prace/{z}"
        render_job.rclone_ok("copyto", f"{remote}/{z}", str(ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))))
        log.info("Profilovky: %s", z)
    at = work / "alltime.json"
    rows = alltime(streamer)
    at.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    log.info("Celkově top 3: %s", ", ".join(f"{r['nickname']} {r['diamonds']}" for r in rows[:3]))

    env = {**os.environ, "OVERLAY_PLAIN": "1", "OVERLAY_XMAS": "0"}
    start = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base = [sys.executable, "overlay.py", str(video), "--events", str(ev), "--alltime", str(at),
            "--ffmpeg", ffmpeg, "--start-time", start]
    shot = work / f"{name}_nahled.png"                   # náhled jednoho snímku (uprostřed videa) hned na Telegram
    dur = float((info.split("duration=")[-1].split()[0] if "duration=" in info else "0") or 0)
    subprocess.run([*base, "--out", str(shot), "--frame", f"{max(1.0, dur / 2):.1f}"], env=env, check=False)
    if shot.exists() and tracker.TELEGRAM:
        await tracker.TELEGRAM.send_photos([(shot.name, shot.read_bytes())],
                                           f"🖼 Náhled: <b>{tracker.tg_escape(name)}</b> v našem layoutu – render běží")
    out = work / f"{name}_overlay.mp4"
    t = time.monotonic()
    r = subprocess.run([*base, "--out", str(out)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for x in (r.stdout or "").splitlines():
        if x.startswith(("⏱", "Události", "Hotovo")):
            log.info("   %s", x[:300])
    if r.returncode == 0 and out.exists() and render_job.rclone_ok("copyto", str(out), f"{folder}/{out.name}"):
        length = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                       str(out)], capture_output=True, text=True).stdout.strip() or 0)
        msg = (f"🎬 <b>{tracker.tg_escape(name)}</b> v našem layoutu je hotové\n{int(length // 60)} min "
               f"{int(length % 60)} s · render {(time.monotonic() - t) / 60:.0f} min\n"
               f"Drive: <code>{tracker.tg_escape(folder + '/' + out.name)}</code>")
        code = 0
    else:
        log.warning("Render se nepovedl: %s", (r.stderr or "")[-1500:])
        msg = f"⚠️ <b>{tracker.tg_escape(name)}</b> v našem layoutu se nepovedlo"
        code = 1
    log.info(msg)
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send(msg)
    if code == 0 and cfg.get("miniatura"):
        await make_thumbs(cfg, out, name, folder, ffmpeg)
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
