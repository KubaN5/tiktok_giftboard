"""Rozbor .events.jsonl: chatfail (nepřečtené zprávy), sys (systémové zprávy), statistika komentářů."""
import collections, json, sys

ev = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
print("typy událostí:", dict(collections.Counter(e.get("type") for e in ev)))
cf = [e for e in ev if e.get("type") == "chatfail"]
print(f"chatfail: {len(cf)}")
for e in cf[:15]:
    print("  chatfail t=%.0f err=%s text=%r" % (e.get("t", 0), e.get("err"), (e.get("text") or "")[:200]))
sy = [e for e in ev if e.get("type") == "sys"]
print(f"sys: {len(sy)}")
kinds = collections.Counter(e.get("method") or e.get("name") or e.get("kind") or str(sorted(e.keys())) for e in sy)
for k, n in kinds.most_common(40):
    print("  ", n, k)
t0 = ev[0].get("t", 0) if ev else 0
for e in sy:
    s = json.dumps(e, ensure_ascii=False)
    if any(w in s.lower() for w in ("comment", "chat", "komentar", "disable", "mute", "ban")):
        print("  [%.0f s od začátku] %s" % (e.get("t", 0) - t0, s[:400]))
