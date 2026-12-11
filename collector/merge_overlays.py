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
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CH = re.compile(r"^((?:\d+:)?\d{1,2}:\d{2})\s+(.+)$")
OUTRO = "Závěr"



# 11. 12.: barevný prostor jako v overlay.py (obraz BT.601, omezený rozsah) – bez značky video na mobilu vybledlo
COLOR_TAGS = ["-colorspace", "smpte170m", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]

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


def render_outro(remote: str, account: str, stems: list[str], work: Path, day_name: str) -> Path | None:
    """Společná závěrečná karta: overlay.py s událostmi všech vysílání (top dárci, součet coinů a dárců za celek)
    nad prázdným videem; karta je neprůhledná, takže podklad nevadí. Při chybě None → použije se závěr --outro-from."""
    try:
        evs = []
        for st in stems:
            f = work / f"{st}.events.jsonl"
            subprocess.run(["rclone", "copyto", f"{remote}/{account}/{st}.events.jsonl", str(f)], check=True)
            evs += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
        evs.sort(key=lambda e: float(e.get("t") or 0))
        merged = work / f"{day_name}.events.jsonl"
        merged.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in evs) + "\n", encoding="utf-8")
        last = max(float(e.get("t") or 0) for e in evs)
        from datetime import datetime
        start = datetime.fromtimestamp(last + 5).strftime("%Y-%m-%d %H:%M:%S")   # TZ=Europe/Prague ve workflow
        fake = work / f"{day_name}.mp4"                  # datum v názvu → kurz Kč ke dni vysílání
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=0x101010:s=720x1280:r=30:d=3", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                        "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(fake)],
                       check=True)
        full = work / "outro_full.mp4"
        subprocess.run([sys.executable, str(Path(__file__).with_name("overlay.py")), str(fake), "--events", str(merged),
                        "--start-time", start, "--outro", "--out", str(full)], check=True)
        clip = work / "outro_spolecny.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "3.6", "-i", str(full),
                        "-vf", "fade=t=in:d=0.4", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-bf", "0",
                        "-pix_fmt", "yuv420p", *COLOR_TAGS, "-c:a", "aac", "-b:a", "160k", "-ac", "2", str(clip)], check=True)
        print(f"Společná závěrečná karta: {fmt(duration(clip))}", flush=True)
        return clip
    except Exception as ex:                              # noqa: BLE001
        print(f"⚠️ společnou závěrečnou kartu se nepodařilo vyrobit ({ex}) – použiji závěr z --outro-from", flush=True)
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", required=True)
    ap.add_argument("--videos", nargs="+", required=True, help="názvy bez přípony v <remote>/YouTube/, v pořadí")
    ap.add_argument("--outro-from", required=True)
    ap.add_argument("--out", required=True, help="název výsledku bez přípony")
    ap.add_argument("--outro-events", nargs="*", default=[],
                    help="názvy .events.jsonl (bez přípony) v <remote>/<účet>/ → společná závěrečná karta")
    ap.add_argument("--account", default="a_d_e_ll_o_ff_i_c_i_a_l_")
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
    common = render_outro(a.remote, a.account, a.outro_events, work, a.outro_events[0]) if a.outro_events else None
    if common:
        cmd += ["-i", str(common)]
    else:
        o = info[a.outro_from]
        cmd += ["-ss", f"{o['outro']:.3f}", "-i", str(work / f"{a.outro_from}.mp4")]
    pieces.append(len(a.videos))
    merged.append((off, "Závěr – top dárci vysílání"))
    merged.sort()

    graph = "".join(f"[{k}:v][{k}:a]" for k in pieces) + f"concat=n={len(pieces)}:v=1:a=1[v][a]"
    out = work / f"{a.out}.mp4"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf), "-bf", "0", "-pix_fmt", "yuv420p", *COLOR_TAGS,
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
