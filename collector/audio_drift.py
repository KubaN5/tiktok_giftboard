"""Porovná časové značky zvuku se skutečně dekódovanými vzorky (python audio_drift.py video.mp4).

Overlay dřív stavěl zvuk na počtu vzorků (asetpts=N/SR/TB), přehrávač surového videa na časových značkách.
Zvuk se dekóduje, převede na 48 kHz a rozdělí na 1s bloky; blok i má podle vzorků začínat v čase i,
podle značek v pts_time. Rozdíl = o kolik by overlay posunul zvuk proti surovému videu."""
import re
import shutil
import subprocess
import sys


def fmt(t: float) -> str:
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def main(path: str) -> None:
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    err = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af",
                          "aresample=48000,asetnsamples=n=48000:p=0,ashowinfo", "-f", "null", "-"],
                         capture_output=True, text=True, errors="replace").stderr
    pts = [float(m.group(1)) for m in re.finditer(r"pts_time:\s*([-\d.]+)", err)]
    fmts = re.findall(r"rate:(\d+).*?(?:channels|layout):(\S+)", err)
    print(f"bloků {len(pts)}")
    if not pts:
        print(err[-2000:])
        return
    p0 = pts[0]
    prev = 0.0
    for i, p in enumerate(pts):
        d = (p - p0) - i                 # kladně = značky napřed → overlay má zvuk dřív než surové video
        if abs(d - prev) > 0.02:
            print(f"  {fmt(i)}  skok {d - prev:+.3f} s (celkem {d:+.3f} s)")
        if i % 300 == 0:
            print(f"{fmt(i)}  značky−vzorky {d:+.3f} s")
        prev = d
    print(f"konec {fmt(len(pts))}  značky−vzorky {prev:+.3f} s")


if __name__ == "__main__":
    for f in sys.argv[1:]:
        main(f)
