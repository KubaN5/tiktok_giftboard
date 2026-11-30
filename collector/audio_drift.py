"""Porovná časové značky zvuku se skutečně dekódovanými vzorky (python audio_drift.py video.mp4).

Overlay staví zvuk na počtu vzorků (asetpts=N/SR/TB), přehrávač surového videa na časových značkách.
Když se ty dvě osy rozejdou (překryvy, drobné mezery, změna vzorkovací frekvence při připojení
co-hostu), overlay se proti surovému videu posune. Vypíše rozdíl každou minutu a místa skoků."""
import shutil
import subprocess
import sys


def fmt(t: float) -> str:
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def main(path: str) -> None:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "frame=pts_time,duration_time,nb_samples,channels", "-of", "compact=p=0", path],
                         capture_output=True, text=True, errors="replace").stdout
    rows = []
    for line in out.splitlines():
        d = dict(kv.split("=", 1) for kv in line.strip().split("|") if "=" in kv)
        try:
            dur, n = float(d["duration_time"]), int(d["nb_samples"])
            rows.append((float(d["pts_time"]), n, round(n / dur) if dur else 0, int(d.get("channels") or 0)))
        except (ValueError, KeyError):
            continue
    if not rows:
        sys.exit("žádné zvukové snímky")
    a0 = rows[0][0]
    acc = 0.0                       # čas podle vzorků (to dělá overlay)
    last_min = -1
    prev_drift = 0.0
    prev_fmt = rows[0][2:]
    print(f"snímků {len(rows)}, start {a0:.3f}")
    for pts, n, sr, ch in rows:
        if not 7000 < sr < 100000:          # zkrácený snímek (konec, střih) – frekvenci nevěř
            sr = prev_fmt[0]
        drift = (pts - a0) - acc    # kladně = značky utíkají dopředu (overlay by měl zvuk dřív)
        if (sr, ch) != prev_fmt:
            print(f"  {fmt(pts - a0)}  změna formátu {prev_fmt} -> {(sr, ch)}  rozdíl {drift:+.3f} s")
            prev_fmt = (sr, ch)
        if abs(drift - prev_drift) > 0.02:
            print(f"  {fmt(pts - a0)}  skok {drift - prev_drift:+.3f} s (celkem {drift:+.3f} s)")
        prev_drift = drift
        m = int((pts - a0) // 60)
        if m != last_min and m % 5 == 0:
            print(f"{fmt(pts - a0)}  rozdíl značky−vzorky {drift:+.3f} s")
            last_min = m
        acc += n / sr if sr else 0
    print(f"konec: značky {rows[-1][0] - a0:.3f} s, vzorky {acc:.3f} s, rozdíl {(rows[-1][0] - a0) - acc + rows[-1][1] / rows[-1][2]:+.3f} s")


if __name__ == "__main__":
    for f in sys.argv[1:]:
        main(f)
