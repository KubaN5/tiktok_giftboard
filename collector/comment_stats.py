"""Statistika komentářů v .events.jsonl: kolik jich je, jak rychle chodí, jak dlouho jsou vidět v panelu overlaye."""
import collections, json, sys

ev = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
cm = [e for e in ev if e.get("type") == "comment"]
types = collections.Counter(e.get("type") for e in ev)
print("typy událostí:", dict(types))
if not cm:
    sys.exit("žádné komentáře")
t0 = cm[0]["t"]
print(f"komentářů {len(cm)}, za {(cm[-1]['t'] - t0) / 60:.1f} min")
per = collections.Counter(int((e["t"] - t0) // 60) for e in cm)
print("nejvíc za minutu:", max(per.values()), "| minut bez komentáře:", sum(1 for m in range(int((cm[-1]['t'] - t0) // 60)) if m not in per))
# panel unese ~8 řádků (komentář ≈ 3 řádky výšky podle délky) → jak dlouho je komentář vidět, než ho vytlačí další
vis = []
for i, e in enumerate(cm):
    j = i + 1
    while j < len(cm) and j - i < 8:
        j += 1
    vis.append((cm[j]["t"] if j < len(cm) else e["t"] + 60) - e["t"])
vis.sort()
print(f"jak dlouho je komentář vidět: medián {vis[len(vis)//2]:.0f} s, nejkratší 10 % pod {vis[len(vis)//10]:.0f} s")
long = [e for e in cm if len(e.get("text") or "") > 90]
print("dlouhých komentářů (>90 znaků):", len(long))
empty = [e for e in cm if not (e.get("text") or "").strip()]
print("prázdných textů:", len(empty))
ids = collections.Counter((e.get("user"), e.get("text"), int(e["t"])) for e in cm)
print("duplicit (stejný autor+text ve stejné sekundě):", sum(v - 1 for v in ids.values() if v > 1))
gaps = [b["t"] - a["t"] for a, b in zip(cm, cm[1:])]
print("největší mezery mezi komentáři (s):", [round(g) for g in sorted(gaps)[-6:]])
