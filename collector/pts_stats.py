"""Kolik času přidá fix_pts(): rozbor rozdílů časových značek snímků v surovém videu (ffprobe)."""
import subprocess, sys

for f in sys.argv[1:]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", f], capture_output=True, text=True).stdout.split()
    pts = []
    for x in out:
        try: pts.append(float(x))
        except ValueError: pts.append(None)
    n = len(pts); nan = sum(p is None for p in pts)
    pts = sorted(p for p in pts if p is not None)   # snímky přicházejí do filtru v pořadí zobrazení
    small = neg = big = 0; real = fake = 0.0; ok = 0
    prev = pts[0]; first = pts[0]
    for p in pts[1:]:
        if p is None or prev is None: fake += 1/30; prev = p; continue
        d = p - prev
        if 0.005 < d < 5: real += d; ok += 1
        else:
            fake += 1/30
            if d < 0: neg += 1
            elif d >= 5: big += 1
            else: small += 1
        prev = p
    span = (max(pts) - first)
    print(f"{f}: snímků {n}, bez pts {nan}, rozpětí {span:.1f} s")
    print(f"  normální rozdíly {ok} (součet {real:.1f} s); malé (<5 ms) {small}, záporné {neg}, skoky >5 s {big}")
    print(f"  fix_pts přidá za nenormální snímky {fake:.1f} s, celková délka obrazu po fix_pts {real+fake:.1f} s")
