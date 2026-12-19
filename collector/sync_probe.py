#!/usr/bin/env python3
"""19. 12.: měření zpoždění obrazu proti zprávám TikToku pro úlohu z _fronta/hotovo (diagnostika, nic nemění).
Pro každý díl stáhne video a spustí overlay.py --ass-only s OVERLAY_SYNC_PROBE=1 → řádky „SYNC …“ do logu.
Použití: python sync_probe.py <úloha.json> <rclone cíl>"""
import json
import os
import subprocess
import sys
from pathlib import Path

job_name, remote = sys.argv[1], sys.argv[2]
if not job_name.endswith(".json"):
    job_name += ".json"
work = Path(os.getenv("RUNNER_TEMP", "/tmp")) / "sync"
work.mkdir(parents=True, exist_ok=True)
rc = lambda *a: subprocess.run(["rclone", *a], capture_output=True, text=True)
job = json.loads(rc("cat", f"{remote}/_fronta/hotovo/{job_name}").stdout)
ev = work / Path(job["events"]).name
rc("copyto", f"{remote}/{job['events']}", str(ev))
print(f"=== {job_name}: {len(job['videos'])} díl(y)", flush=True)
for v in job["videos"]:
    vid = work / Path(v).name
    if rc("copyto", f"{remote}/{v}", str(vid)).returncode != 0 or not vid.exists():
        print("chybí video", v)
        continue
    r = subprocess.run([sys.executable, "overlay.py", str(vid), "--events", str(ev), "--out", str(work / "x.ass"),
                        "--ass-only"], env={**os.environ, "OVERLAY_SYNC_PROBE": "1"}, capture_output=True, text=True)
    print(f"--- {Path(v).name}")
    for line in (r.stdout + r.stderr).splitlines():
        if line.startswith(("SYNC", "Synchronizace")) or "Traceback" in line or "Error" in line:
            print("  " + line[:900])
    vid.unlink(missing_ok=True)
