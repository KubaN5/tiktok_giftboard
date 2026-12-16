"""Diagnostika (16. 12.): jak se během videa mění rozdíl „čas zachycení kamerou (SEI) − čas snímku ve videu“.
Overlay bere čas 0 podle mediánu z prvních 4 minut; když se rozdíl později změní (sekání streamu, výpadky),
události ujíždějí o tolik, o kolik se rozdíl změnil. python sei_drift.py video.mp4 [...]"""
import re
import sys

import av

pat = re.compile(rb'"capture_camera"\s*:\s*(\d{12,14})')
for path in sys.argv[1:]:
    rows, first = [], None
    with av.open(path) as c:
        st = c.streams.video[0]
        for pkt in c.demux(st):
            if pkt.pts is None:
                continue
            pts = float(pkt.pts * st.time_base)
            first = pts if first is None else min(first, pts)
            m = pat.search(bytes(pkt))
            if m:
                rows.append((pts - first, int(m.group(1)) / 1000.0))
    print(f"=== {path.split('/')[-1]}: {len(rows)} snímků se SEI")
    if not rows:
        continue
    base = sorted(cap - p for p, cap in rows if p < 240)
    base = base[len(base) // 2] if base else rows[0][1] - rows[0][0]
    win, cur = 30.0, []
    t_next = win
    for p, cap in rows:
        cur.append(cap - p - base)
        if p >= t_next:
            cur.sort()
            print(f"  {int(p // 60):3d}:{int(p % 60):02d}  posun {cur[len(cur) // 2]:+7.2f} s  (min {cur[0]:+.2f}, max {cur[-1]:+.2f})")
            cur, t_next = [], t_next + win
    if cur:
        cur.sort()
        print(f"  konec  posun {cur[len(cur) // 2]:+7.2f} s")
