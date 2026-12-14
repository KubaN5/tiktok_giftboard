#!/usr/bin/env python3
"""
Oprava poměru bodů (SAR) u videí v <cíl>/_nahledy (15. 12. 2026) – workflow .github/workflows/oprava-sar.yml
--------------------------------------------------------------------------------------------------------
Vzhledy „sklo“ s OVERLAY_GLASS=barvy do 15. 12. zapisovaly do videa chybný poměr bodů (81:256 místo 1:1),
přehrávač pak 1920×1080 zobrazil smáčknuté na výšku. Obraz sám je v pořádku → jen se přepíše údaj ve videu
(bez nového kódování, -c copy) a soubor se nahradí na Drivu.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import render_job


def sar(p: Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=sample_aspect_ratio",
                           "-of", "csv=p=0", str(p)], capture_output=True, text=True).stdout.strip()


def main() -> int:
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "sar"
    work.mkdir(parents=True, exist_ok=True)
    files = json.loads(render_job.rclone("lsjson", "-R", "--files-only", f"{remote}/_nahledy", capture=True).stdout or "[]")
    fixed = 0
    for f in files:
        if not f["Path"].endswith(".mp4"):
            continue
        src, out = work / "in.mp4", work / "out.mp4"
        if not render_job.rclone_ok("copyto", f"{remote}/_nahledy/{f['Path']}", str(src)):
            continue
        s = sar(src)
        if s in ("1:1", "N/A", "0:1", ""):
            print(f"v pořádku ({s}): {f['Path']}")
        else:
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0", "-c", "copy",
                                "-bsf:v", "h264_metadata=sample_aspect_ratio=1/1", "-aspect", "16:9",
                                "-movflags", "+faststart", str(out)], capture_output=True, text=True)
            if r.returncode == 0 and sar(out) == "1:1" and render_job.rclone_ok("copyto", str(out), f"{remote}/_nahledy/{f['Path']}"):
                fixed += 1
                print(f"OPRAVENO ({s} → 1:1): {f['Path']}")
            else:
                print(f"NEPOVEDLO SE: {f['Path']} {r.stderr[-300:]}")
        for p in (src, out):
            p.unlink(missing_ok=True)
    print(f"Opraveno {fixed} videí")
    return 0


if __name__ == "__main__":
    sys.exit(main())
