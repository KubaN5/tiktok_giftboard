#!/usr/bin/env python3
"""
Diagnostika výřezu duelu / co-hostu (15. 12. 2026) – workflow .github/workflows/crop-diag.yml
---------------------------------------------------------------------------------------------
Jakub: po odpojení soupeřky trvá pár sekund, než se obraz „srovná“ (pořád je přiblížený výřez duelu). Overlay hledá
okna co-hostu jen na klíčových snímcích (detect_crops). Tady se pro každý díl vysílání porovná:
  * úseky z detect_crops (jako ve výrobě) a rozestup klíčových snímků,
  * skutečné přechody z KAŽDÉHO snímku (cropdetect bez -skip_frame) → o kolik se konec / začátek výřezu liší.
Nic nenahrává, jen výpis do logu. Konfigurace .github/crop-diag.txt: „uloha: <část názvu úlohy>“.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import overlay
import render_job


def hms(s: float) -> str:
    s = max(0.0, s)
    return f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{s % 60:05.2f}"


def main() -> int:
    cfg = Path(sys.argv[1]).read_text(encoding="utf-8")
    key = next((l.split(":", 1)[1].strip() for l in cfg.splitlines() if l.lower().startswith("uloha:")), "")
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "cropdiag"
    work.mkdir(parents=True, exist_ok=True)
    names = sorted(f["Name"] for f in json.loads(render_job.rclone("lsjson", f"{remote}/_fronta/hotovo", "--files-only",
                                                                   capture=True).stdout or "[]")
                   if f["Name"].endswith(".json") and key in f["Name"])
    if not names:
        raise SystemExit(f"Úloha „{key}“ není")
    name = names[0]
    job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
    print("Úloha", name, "díly:", job["videos"], flush=True)
    joined = 0.0
    for vid in job["videos"]:
        local = work / Path(vid).name
        if not render_job.rclone_ok("copyto", f"{remote}/{vid}", str(local)):
            print("nejde stáhnout", vid)
            continue
        w, h = 720, 1280
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    str(local)], capture_output=True, text=True).stdout.strip() or 0)
        spans = overlay.detect_crops(ffmpeg, local, w, h, 0.0, 0.0)
        # klíčové snímky: rozestup
        r = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-skip_frame", "nokey",
                            "-reinit_filter", "0", "-i",
                            str(local), "-an", "-vf", f"{overlay.normalize_vf(w, h)},{overlay.fix_pts()},showinfo",
                            "-f", "null", "-"], capture_output=True, text=True, errors="replace")
        kts = [float(m.group(1)) for m in re.finditer(r"pts_time:(-?[\d.]+)", r.stderr)]
        gaps = sorted(b - a for a, b in zip(kts, kts[1:]))
        print(f"\n=== {Path(vid).name}: {hms(dur)} (ve spojeném videu od {hms(joined)}), klíčových snímků {len(kts)}, "
              f"rozestup medián {gaps[len(gaps) // 2] if gaps else 0:.2f} s, max {gaps[-1] if gaps else 0:.2f} s", flush=True)
        # každý snímek (zmenšeně kvůli rychlosti), stejná pravidla „vypadá jako duel“ jako detect_crops
        r = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-reinit_filter", "0", "-i",
                            str(local), "-an", "-vf",
                            f"{overlay.normalize_vf(w, h)},{overlay.fix_pts()},fps=10,"
                            "cropdetect=limit=24:round=2:reset=1:skip=0", "-f", "null", "-"],
                           capture_output=True, text=True, errors="replace")
        frames = []
        for m in re.finditer(r"\bt:(-?[\d.]+).*?crop=(\d+):(\d+):(\d+):(\d+)", r.stderr):
            t = float(m.group(1))
            cw, ch, cx, cy = map(int, m.groups()[1:])
            mid = cy + ch / 2
            frames.append((t, 0.2 * h < ch < 0.92 * h and cw > 0.4 * w and abs(mid - h / 2) < 0.15 * h, (cx, cy, cw, ch)))
        flips = [(frames[i][0], frames[i][1], frames[i][2]) for i in range(1, len(frames)) if frames[i][1] != frames[i - 1][1]]
        print(f"  každý snímek (10/s): {len(frames)} vzorků, přechodů {len(flips)}")
        for s, e, box in spans:
            near_s = min(flips, key=lambda f: abs(f[0] - s), default=None)
            near_e = min(flips, key=lambda f: abs(f[0] - e), default=None)
            print(f"  výřez {box}: {hms(s)} – {hms(e)} (spojené {hms(joined + s)} – {hms(joined + e)})")
            if near_s:
                print(f"     začátek: klíčové snímky {s:.2f}, každý snímek {near_s[0]:.2f} "
                      f"({'duel' if near_s[1] else 'bez'}) → rozdíl {s - near_s[0]:+.2f} s")
            if near_e:
                print(f"     konec:   klíčové snímky {e:.2f}, každý snímek {near_e[0]:.2f} "
                      f"({'duel' if near_e[1] else 'bez'}) → rozdíl {e - near_e[0]:+.2f} s")
                ctx = [f for f in frames if near_e[0] - 3 <= f[0] <= near_e[0] + 6][::5]
                print("     okolí konce:", "; ".join(f"{f[0]:.1f} {'D' if f[1] else '-'} {f[2][2]}x{f[2][3]}@{f[2][1]}"
                                                     for f in ctx))
        tail = [f for f in frames if f[0] >= (frames[-1][0] - 20 if frames else 0)][::5]
        print("  posledních 20 s:", "; ".join(f"{f[0]:.1f} {'D' if f[1] else '-'} {f[2][2]}x{f[2][3]}@{f[2][1]}" for f in tail))
        print("  klíčové snímky na konci:", ", ".join(f"{t:.2f}" for t in kts[-8:]))
        joined += dur
        local.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
