#!/usr/bin/env python3
"""
Nahrání zkušebních renderů na YouTube jako NEVEŘEJNÁ videa (15. 12. 2026) – workflow .github/workflows/nahrat-nahledy.yml
------------------------------------------------------------------------------------------------------------------
Vezme všechna .mp4 ze složky <cíl>/_nahledy/<složka> (.github/nahrat-nahledy.txt, řádek „slozka: …“), nahraje je
jako neveřejná (unlisted, jen s odkazem), bez playlistu, a pošle odkazy na Telegram. Co už nahrané je
(<složka>/_youtube.json), se nenahrává znovu.
"""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import render_job
import tracker
from youtube_api import YouTube

log = logging.getLogger("nahrat-nahledy")


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = {}
    for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            cfg[k.strip().lower()] = v.strip()
    folder = cfg["slozka"].strip("/")
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    if folder.lower() == "posledni":                     # 15. 12.: nejnovější složka s krátkými náhledy (RRRR-MM-DD_HH-MM)
        dirs = sorted(d["Name"] for d in json.loads(render_job.rclone("lsjson", f"{remote}/_nahledy", "--dirs-only",
                                                                      capture=True).stdout or "[]") if d["Name"][:2] == "20")
        if not dirs:
            raise SystemExit("V _nahledy není žádná složka s náhledy")
        folder = dirs[-1]
        log.info("Nejnovější složka: %s", folder)
    src = f"{remote}/_nahledy/{folder}"
    yt = YouTube.from_env()
    if not yt:
        raise SystemExit("Chybí YOUTUBE_* secrets")
    tracker.TELEGRAM = tracker.Telegram.from_env()
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "upl"
    work.mkdir(parents=True, exist_ok=True)
    state_f = work / "_youtube.json"
    state = json.loads(render_job.rclone("cat", f"{src}/_youtube.json", capture=True).stdout or "{}") \
        if render_job.rclone_ok("lsjson", f"{src}/_youtube.json") else {}
    files = sorted(f["Name"] for f in json.loads(render_job.rclone("lsjson", src, "--files-only", capture=True).stdout or "[]")
                   if f["Name"].endswith(".mp4"))
    if cfg.get("pouze"):                                  # „pouze: Ocel, Jako web“ = jen soubory s těmito slovy v názvu
        want = [w.strip().lower() for w in cfg["pouze"].split(",") if w.strip()]
        files = [f for f in files if any(w in f.lower() for w in want)]
    log.info("Ve složce %s: %s", src, ", ".join(files) or "nic")
    limit = int(cfg.get("max") or 99)                    # kvóta YouTube API: nahrání videa = 1 600 z 10 000 bodů / den
    done_now = 0
    stream = folder.split("__")[-1] if "__" in folder else folder   # 2026-12-09_16-00
    date = stream[:10]
    pretty = f"{int(date[8:10])}. {int(date[5:7])}. {date[:4]}" if len(date) == 10 else stream
    for name in files:
        if name in state:
            log.info("Už nahráno: %s → %s", name, state[name])
            continue
        if done_now >= limit:
            log.info("Limit %d nahrání v tomto běhu – %s počká na příští běh", limit, name)
            continue
        local = work / name
        if not render_job.rclone_ok("copyto", f"{src}/{name}", str(local)):
            log.warning("Nepodařilo se stáhnout %s", name)
            continue
        look = Path(name).stem
        title = f"Náhled vzhledu – {look} (vysílání {pretty})"
        desc = (f"Zkušební render celého vysílání z {pretty} ve vzhledu „{look}“.\n"
                "Neveřejné video jen pro výběr vzhledu overlaye – Galerie hanby.")
        r = await yt.upload(local, title, desc, privacy="unlisted")
        done_now += 1
        state[name] = r["id"]
        state_f.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        render_job.rclone_ok("copyto", str(state_f), f"{src}/_youtube.json")
        log.info("Nahráno %s → https://youtu.be/%s (%s)", name, r["id"], r.get("privacy"))
        local.unlink(missing_ok=True)
    lines = [f"• {tracker.tg_escape(Path(n).stem)}: https://youtu.be/{v}" for n, v in sorted(state.items())]
    if tracker.TELEGRAM and lines:
        await tracker.TELEGRAM.send(f"📺 <b>Náhledy vzhledů na YouTube (neveřejné)</b> – vysílání {pretty}\n" + "\n".join(lines))
    print("\n".join(f"{n}: https://youtu.be/{v}" for n, v in sorted(state.items())))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
