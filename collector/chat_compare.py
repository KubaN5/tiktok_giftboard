"""Porovná komentáře přihlášeného sběru (chat_probe) s běžným sběračem:
    python chat_compare.py probe.jsonl zaznam.events.jsonl
Vypíše, kolik komentářů má každý, a ty, které má jen jeden z nich (shoda = stejný uživatel + text)."""
import json
import sys
from collections import Counter

load = lambda p: [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
probe = load(sys.argv[1])
anon = [e for e in load(sys.argv[2]) if e.get("type") == "comment"]
key = lambda e: ((e.get("user") or "").lower(), (e.get("text") or "").strip())
a, b = Counter(map(key, probe)), Counter(map(key, anon))
print(f"přihlášeně {len(probe)}, anonymně {len(anon)}")
only_p, only_a = a - b, b - a
print(f"\njen přihlášeně: {sum(only_p.values())}  (uživatelé: {', '.join(sorted({u for u, _ in only_p})[:40])})")
for (u, t), n in list(only_p.items())[:60]:
    print(f"  @{u}: {t[:70]}" + (f"  ×{n}" if n > 1 else ""))
print(f"\njen anonymně: {sum(only_a.values())}")
for (u, t), n in list(only_a.items())[:30]:
    print(f"  @{u}: {t[:70]}" + (f"  ×{n}" if n > 1 else ""))
