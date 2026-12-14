#!/usr/bin/env python3
"""
Zkušební render vzhledů overlaye (14. 12. 2026) – workflow .github/workflows/nahled.yml
------------------------------------------------------------------------------------
Vezme nejnovější hotovou úlohu z <cíl>/_fronta/hotovo (skutečné vysílání: video, události, profilovky komentujících,
celkový žebříček z databáze), najde v prvním dílu nejrušnější úsek (dary + komentáře) a vyrobí z něj krátké video
v každém vzhledu ze souboru .github/nahled.txt. Videa nahraje na Drive do <cíl>/_nahledy/<čas>/ a menší verzi
(720p) pošle na Telegram. Na YouTube nic nenahrává a nic dalšího nemění.

nahled.txt: řádek „název: PROMENNA=hodnota PROMENNA=hodnota …“; volitelně „delka: 90“, „uloha: <soubor úlohy>“,
„start: 1234“ (sekunda prvního dílu).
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
        if name.lower() in ("delka", "uloha", "start"):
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


def busiest(events: list[dict], t0: float, dur: float, length: float) -> float:
    """Začátek (s od začátku dílu) úseku délky `length` s nejvíc dary a komentáři (dary ×3, duely ×2)."""
    w = {"gift": 3, "comment": 1, "battle": 2, "score": 0.2}
    pts = [(e["t"] - t0, w[e["type"]]) for e in events if e.get("type") in w and e.get("t")]
    best, best_s = 60.0, -1.0
    s = 60.0
    while s + length < dur - 5:
        score = sum(v for t, v in pts if s <= t < s + length)
        if score > best_s:
            best, best_s = s, score
        s += 15
    return best


async def send_video(path: Path, caption: str, length: float = 0) -> None:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat or path.stat().st_size > 49 * 1024 * 1024:
        return
    async with httpx.AsyncClient(timeout=300) as http:
        with path.open("rb") as f:
            r = await http.post(f"https://api.telegram.org/bot{token}/sendVideo",
                                # rozměry posílat vždy – bez nich Telegram občas video zobrazí roztažené / smáčknuté
                                data={"chat_id": chat, "caption": caption, "supports_streaming": "true",
                                      "width": "1280", "height": "720", "duration": str(int(length))},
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

    name = opts.get("uloha")
    if not name:
        jobs = sorted(f["Name"] for f in json.loads(render_job.rclone("lsjson", f"{remote}/_fronta/hotovo", "--files-only",
                                                                       capture=True).stdout or "[]")
                      if f["Name"].endswith(".json"))
        if not jobs:
            raise SystemExit("V _fronta/hotovo není žádná úloha")
        name = jobs[-1]
    job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
    log.info("Úloha %s: @%s, díly %s", name, job["streamer"], ", ".join(Path(v).name for v in job["videos"]))
    await render_job.fill_from_db(job)
    video = work / Path(job["videos"][0]).name
    if not render_job.rclone_ok("copyto", f"{remote}/{job['videos'][0]}", str(video)):
        if job.get("combine"):
            video = work / f"{job['combine']}.mp4"
            if not render_job.rclone_ok("copyto", f"{remote}/{job['streamer']}/{job['combine']}.mp4", str(video)):
                raise SystemExit("Video vysílání se nepodařilo stáhnout")
        else:
            raise SystemExit("Video vysílání se nepodařilo stáhnout")
    ev = work / Path(job["events"]).name
    if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
        raise SystemExit("Události vysílání se nepodařilo stáhnout")
    if job.get("avatars"):
        render_job.rclone_ok("copyto", f"{remote}/{job['avatars']}",
                             str(ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))))
    extra = []
    if job.get("alltime"):
        p = work / "alltime.json"
        p.write_text(json.dumps(job["alltime"], ensure_ascii=False), encoding="utf-8")
        extra += ["--alltime", str(p)]
    if job.get("stats"):
        p = work / "stats.json"
        p.write_text(json.dumps(job["stats"], ensure_ascii=False), encoding="utf-8")
        extra += ["--stats", str(p)]

    import overlay
    events = overlay.load_events(ev)
    t0 = overlay.part_start(events, video)
    dur = duration(ffmpeg, video)
    start = float(opts["start"]) if opts.get("start") else busiest(events, t0, dur, length)
    log.info("Úsek %d:%02d – %d:%02d z %d min", start // 60, start % 60, (start + length) // 60, (start + length) % 60,
             dur // 60)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    dest = f"{remote}/_nahledy/{stamp}"
    done = []
    for i, (vname, env) in enumerate(variants, 1):
        out = work / f"{i:02d}_{vname}.mp4"
        log.info("=== %s (%s)", vname, " ".join(f"{k}={v}" for k, v in env.items()))
        r = subprocess.run([sys.executable, "overlay.py", str(video), "--events", str(ev), "--out", str(out),
                            "--start", f"{start:.1f}", "--duration", f"{length:.1f}", "--crf", "22", *extra],
                           env={**os.environ, **env}, capture_output=True, text=True)
        if r.returncode != 0 or not out.exists():
            log.warning("%s se nepovedl: %s", vname, (r.stderr or "")[-800:])
            continue
        render_job.rclone_ok("copyto", str(out), f"{dest}/{out.name}")
        small = out.with_name(out.stem + "_720p.mp4")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(out), "-vf", "scale=1280:720,setsar=1", "-c:v", "libx264",
                        "-preset", "veryfast", "-crf", "27", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                        str(small)], capture_output=True)
        if small.exists():
            await send_video(small, f"{i}. {vname}", length)
        done.append(out.name)
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send(
            f"🎬 <b>Zkušební render vzhledů hotový</b> ({len(done)} z {len(variants)})\n"
            f"Úsek {int(start // 60)}:{int(start % 60):02d} vysílání {tracker.tg_escape(name.replace('.json', ''))}\n"
            f"Plná kvalita na Drivu: <code>{tracker.tg_escape(dest)}</code>")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
