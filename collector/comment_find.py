"""Najde komentář v .events.jsonl: python comment_find.py soubor.events.jsonl borec
Vypíše čas ve videu (od začátku dílu 1) a okolní komentáře ±20 s."""
import json, sys

ev = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
word = sys.argv[2].lower()
win = (float(sys.argv[3]), float(sys.argv[4])) if len(sys.argv) > 4 else None
parts = [e for e in ev if e.get("type") == "part"]
t0 = parts[0]["t"] if parts else ev[0]["t"]
print("díly:", [(p.get("file"), round(p["t"] - t0)) for p in parts])
cm = [e for e in ev if e.get("type") == "comment"]
print("komentářů celkem:", len(cm), "| poslední v čase", round(cm[-1]["t"] - t0), "s")
hits = [e for e in cm if word in (e.get("text") or "").lower() or word in (e.get("nick") or "").lower()]
print(f"nalezeno „{word}“: {len(hits)}")
fmt = lambda s: f"{int(s // 60)}:{int(s % 60):02d}"
for h in hits:
    print(f"\n>>> {fmt(h['t'] - t0)} @{h.get('user')} ({h.get('nick')}): {h.get('text')}")
    for e in cm:
        if abs(e["t"] - h["t"]) <= 20 and e is not h:
            print(f"    {fmt(e['t'] - t0)} {e.get('nick')}: {(e.get('text') or '')[:80]}")

if win:
    print(f"\n=== komentáře {fmt(win[0])}–{fmt(win[1])}")
    sel = [e for e in cm if win[0] <= e["t"] - t0 <= win[1]]
    print("počet:", len(sel))
    for e in sel:
        print(f"{fmt(e['t'] - t0)} {e.get('nick')}: {(e.get('text') or '')[:70]}")
