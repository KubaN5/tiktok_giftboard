"""Diagnostika synchronizace zvuku a obrazu (jen čte, nic nemění).

Použití:  python av_check.py video.mp4 [další.mp4 ...]

Pro každé video vypíše začátky a délky stop, mezery v časových značkách (výpadky streamu) a odhad,
o kolik by se zvuk rozešel s obrazem při současném zpracování v overlay.py:
  obraz  – fix_pts(): mezery do MAX_PTS_GAP s zachová, delší skok / rozbitou značku nahradí 1/30 s, začátek = 0
  zvuk   – aresample async: čas podle značek, mezery vyplní tichem (zachová je), začátek = 0
Kladný rozjezd = zvuk běží PŘED obrazem (rty se hýbou až po zvuku).
"""
from __future__ import annotations

import shutil
import subprocess
import sys

MAX_PTS_GAP = 60.0   # stejně jako overlay.MAX_PTS_GAP


def packets(path: str, sel: str) -> list[tuple[float, float]]:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", sel, "-show_entries",
                          "packet=pts_time,duration_time", "-of", "csv=p=0", path],
                         capture_output=True, text=True, errors="replace").stdout
    res = []
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or parts[0] in ("", "N/A"):
            continue
        try:
            pts = float(parts[0])
            dur = float(parts[1]) if parts[1] not in ("", "N/A") else 0.0
        except ValueError:
            continue
        res.append((pts, dur))
    res.sort()
    return res


def fmt(t: float) -> str:
    t = max(t, 0.0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def gaps(pk: list[tuple[float, float]], limit: float) -> list[tuple[float, float]]:
    """[(čas zdroje, délka mezery)] – záporná délka = skok zpět / překryv."""
    res = []
    for (p0, d0), (p1, _) in zip(pk, pk[1:]):
        g = p1 - (p0 + d0)
        if abs(g) > limit:
            res.append((p1, g))
    return res


def check(path: str) -> None:
    print(f"\n=== {path}")
    v = packets(path, "v:0")
    a = packets(path, "a:0")
    if not v or not a:
        print(f"  obraz paketů {len(v)}, zvuk paketů {len(a)} – nelze porovnat")
        return
    v0, a0 = v[0][0], a[0][0]
    vend, aend = v[-1][0] + v[-1][1], a[-1][0] + a[-1][1]
    print(f"  obraz: začátek {v0:.3f} s, konec {vend:.3f} s, paketů {len(v)}")
    print(f"  zvuk:  začátek {a0:.3f} s, konec {aend:.3f} s, paketů {len(a)}, součet délek {sum(d for _, d in a):.3f} s")
    print(f"  zvuk začíná o {a0 - v0:+.3f} s oproti obrazu (kladně = později)")

    vg = gaps(v, 0.2)
    ag = gaps(a, 0.03)
    print(f"  mezery v obraze > 0,2 s: {len(vg)}, celkem {sum(g for _, g in vg):+.3f} s")
    print(f"  mezery ve zvuku > 30 ms: {len(ag)}, celkem {sum(g for _, g in ag):+.3f} s")
    for t, g in sorted(ag, key=lambda x: -abs(x[1]))[:15]:
        print(f"    zvuk  {fmt(t - v0)}  {g:+.3f} s")
    for t, g in sorted(vg, key=lambda x: -abs(x[1]))[:10]:
        print(f"    obraz {fmt(t - v0)}  {g:+.3f} s")

    # odhad rozjezdu při současném zpracování (viz docstring)
    def video_out(T: float) -> float:          # čas ve výstupu pro čas zdroje T (fix_pts())
        lost = sum(g - 1 / 30 for t, g in vg if t <= T and (g >= MAX_PTS_GAP or g < 0))
        return T - v0 - lost

    def audio_out(T: float) -> float:          # aresample async: mezery zůstanou (ticho)
        return T - a0

    print("  odhad rozjezdu (zvuk před obrazem):")
    step = 300.0
    T = max(v0, a0)
    marks = []
    while T < min(vend, aend):
        marks.append(T)
        T += step
    marks.append(min(vend, aend) - 0.1)
    for T in marks:
        print(f"    {fmt(T - v0)}  {video_out(T) - audio_out(T):+.3f} s")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    for p in sys.argv[1:]:
        check(p)
