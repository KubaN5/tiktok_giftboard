"""Diagnostika miniatur / animací darů (16. 12.): kdy se ve hotovém videu opravdu objeví animace nebo efekt daru.

python diag_thumbs.py <část názvu úlohy> [remote]
Stáhne úlohu z _fronta/hotovo, události, hotové video z YouTube/ a jeho .sync.json (čas vysílání → čas ve videu),
pro největší dary vytáhne snímky v časech bublina +0…+10 s a vypíše je do logu (diag_dump), aby se dalo porovnat,
kdy animace / efekt na obličeji skutečně hraje oproti času, který se bere na miniaturu (+2 s)."""
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

prefix, remote = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "gdrive:Shopadel")
tmp = Path("/tmp/dthumbs")
tmp.mkdir(exist_ok=True)


def rc(*args, capture=False):
    return subprocess.run(["rclone", *args], capture_output=capture, text=True, check=False)


names = [l for l in rc("lsf", f"{remote}/_fronta/hotovo", capture=True).stdout.split() if prefix in l and l.endswith(".json")]
print("úlohy:", names)
job_name = names[0]
job = json.loads(rc("cat", f"{remote}/_fronta/hotovo/{job_name}", capture=True).stdout)
stem = Path(job_name).stem
rc("copyto", f"{remote}/{job['events']}", str(tmp / "ev.jsonl"))
rc("copyto", f"{remote}/YouTube/{stem}_overlay.sync.json", str(tmp / "sync.json"))
rc("copyto", f"{remote}/YouTube/{stem}_overlay.mp4", str(tmp / "final.mp4"))
sync = json.loads((tmp / "sync.json").read_text())
segs = sync["segments"] if isinstance(sync, dict) else sync
print("úseky:", segs)
gifts = []
for line in (tmp / "ev.jsonl").open(encoding="utf-8"):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if e.get("type") == "gift" and not e.get("streak"):
        tot = int(e.get("unit") or 0) * int(e.get("count") or 1)
        gifts.append((tot, e))
gifts.sort(key=lambda x: -x[0])
pick = gifts[:5]
for tot, e in pick:
    vt = None
    for s in segs:
        if s["a"] <= e["t"] < s["b"]:
            vt = e["t"] - s["a"] + s["o"]
    print(f"dar {e.get('gift')} (id {e.get('gift_id')}) x{e.get('count')} = {tot} coinů od {e.get('nick')}: "
          f"ve videu {vt if vt is None else round(vt, 1)} s")
    if vt is None:
        continue
    tiles = []
    for d in (-1, 0, 1, 2, 3, 4, 5, 6, 8, 10, 12):
        f = tmp / "f.png"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, vt + d):.2f}", "-i", str(tmp / "final.mp4"),
                        "-frames:v", "1", "-vf", "crop=iw*0.5:ih:iw*0.24:0,scale=330:-2", str(f)], check=False)
        try:
            im = Image.open(f).convert("RGB")
        except Exception:
            continue
        ImageDraw.Draw(im).text((6, 6), f"{d:+d} s", fill=(255, 255, 0))
        tiles.append(im)
    if tiles:
        w, h = tiles[0].size
        sheet = Image.new("RGB", (w * 6, h * 2), "black")
        for i, t in enumerate(tiles):
            sheet.paste(t, ((i % 6) * w, (i // 6) * h))
        out = tmp / f"dar_{int(vt)}_{str(e.get('gift'))[:20].replace(' ', '_')}.jpg"
        sheet.save(out, quality=80)
        subprocess.run([sys.executable, str(Path(__file__).with_name("diag_dump.py")), str(out)], check=False,
                       env={**__import__("os").environ, "DUMP_MAX": "2000"})
