#!/usr/bin/env python3
"""Spojí hotová overlay videa několika vysílání do jednoho (6. 12. 2026: TikTok během jednoho vysílání dvakrát
založil novou místnost → 3 krátce po sobě jdoucí vysílání).

Z každého videa se vezme úsek do začátku závěrečné obrazovky („Závěr – top dárci vysílání“ v kapitolách .txt),
na konec se připojí závěrečná obrazovka jednoho zvoleného videa (--outro-from, typicky nejdelší vysílání).
Vše se překóduje jedním průchodem (stejné nastavení jako overlay), takže na spojích nic necuká.
Výsledek + soubor s posunutými kapitolami se nahraje zpět do <remote>/YouTube/.

  python merge_overlays.py --remote gdrive:Shopadel --out NAZEV \\
      --videos A_overlay B_overlay C_overlay --outro-from B_overlay
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CH = re.compile(r"^((?:\d+:)?\d{1,2}:\d{2})\s+(.+)$")
OUTRO = "Závěr"


def ts(s: str) -> float:
    v = 0.0
    for p in s.split(":"):
        v = v * 60 + float(p)
    return v


def fmt(t: float) -> str:
    t = int(round(t))
    h, m, s = t // 3600, t // 60 % 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def duration(p: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def chapters(txt: Path) -> list[tuple[float, str]]:
    res = []
    for line in txt.read_text(encoding="utf-8", errors="replace").splitlines():
        m = CH.match(line.strip())
        if m:
            res.append((ts(m[1]), m[2].strip()))
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", required=True)
    ap.add_argument("--videos", nargs="+", required=True, help="názvy bez přípony v <remote>/YouTube/, v pořadí")
    ap.add_argument("--outro-from", required=True)
    ap.add_argument("--out", required=True, help="název výsledku bez přípony")
    ap.add_argument("--preset", default="veryfast")
    ap.add_argument("--crf", default="23")
    a = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="merge_"))
    names = list(dict.fromkeys([*a.videos, a.outro_from]))
    for n in names:
        for ext in (".mp4", ".txt"):
            subprocess.run(["rclone", "copyto", f"{a.remote}/YouTube/{n}{ext}", str(work / f"{n}{ext}")], check=True)

    info = {}
    for n in names:
        chs = chapters(work / f"{n}.txt")
        dur = duration(work / f"{n}.mp4")
        outro = next((t for t, title in chs if title.startswith(OUTRO)), None)
        if outro is None:
            outro = dur
            print(f"⚠️ {n}: v kapitolách není „{OUTRO}“ – beru celé video", flush=True)
        info[n] = {"chapters": chs, "dur": dur, "outro": outro}
        print(f"{n}: délka {fmt(dur)}, závěr od {fmt(outro)}", flush=True)

    cmd = ["ffmpeg", "-hide_banner", "-y"]
    pieces, merged, off = [], [], 0.0
    for i, n in enumerate(a.videos):
        cut = info[n]["outro"]
        cmd += ["-to", f"{cut:.3f}", "-i", str(work / f"{n}.mp4")]
        pieces.append(i)
        for t, title in info[n]["chapters"]:
            if 0 < t < cut and not title.startswith(OUTRO) and not title.startswith("Začátek"):
                merged.append((off + t, title))
        if i:
            merged.append((off, "Pokračování vysílání (nová místnost TikToku)"))
        off += cut
    o = info[a.outro_from]
    cmd += ["-ss", f"{o['outro']:.3f}", "-i", str(work / f"{a.outro_from}.mp4")]
    pieces.append(len(a.videos))
    merged.append((off, "Závěr – top dárci vysílání"))
    merged.sort()

    graph = "".join(f"[{k}:v][{k}:a]" for k in pieces) + f"concat=n={len(pieces)}:v=1:a=1[v][a]"
    out = work / f"{a.out}.mp4"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf), "-bf", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-movflags", "+faststart", str(out)]
    print(" ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)

    lines = ["0:00 Začátek vysílání"] + [f"{fmt(t)} {title}" for t, title in merged]
    (work / f"{a.out}.kapitoly.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines), flush=True)
    print(f"Výsledek: {fmt(duration(out))}, {out.stat().st_size / 1e6:.0f} MB", flush=True)
    for f in (out, work / f"{a.out}.kapitoly.txt"):
        subprocess.run(["rclone", "copyto", str(f), f"{a.remote}/YouTube/{f.name}"], check=True)
    print("Nahráno na Drive do YouTube/", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
