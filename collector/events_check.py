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
print("--- vzorky zpráv možná související s komentáři ---")
shown = collections.Counter()
for e in sy:
    m = e.get("method")
    if m in ("WebcastAnchorToolModificationMessage", "WebcastImDeleteMessage", "WebcastRoomMessage", "WebcastBarrageMessage") and shown[m] < 8:
        shown[m] += 1
        print("  [%.0f s] %s" % (e.get("t", 0) - t0, json.dumps(e, ensure_ascii=False)[:500]))
print("--- mezery v komentářích > 60 s (čas od začátku souboru) ---")
cms = [e for e in ev if e.get("type") == "comment"]
gaps = []
for a, b in zip(cms, cms[1:]):
    if b["t"] - a["t"] > 60:
        gaps.append((a["t"], b["t"]))
        print("  %d:%02d:%02d – %d:%02d:%02d (%.0f s)" % ((a["t"]-t0)//3600, (a["t"]-t0)%3600//60, (a["t"]-t0)%60,
                                                          (b["t"]-t0)//3600, (b["t"]-t0)%3600//60, (b["t"]-t0)%60, b["t"]-a["t"]))
# sys zprávy v okolí mezer (±20 s), bez bannerů a gift panelu
noisy = ("WebcastInRoomBannerMessage", "WebcastGiftPanelUpdateMessage", "WebcastLinkMicFanTicketMethod",
         "WebcastLinkMicMethod", "WebcastLinkLayerMessage", "WebcastLinkmicBattleTaskMessage")
for g0, g1 in gaps:
    print("--- sys v okolí mezery %.0f–%.0f s od začátku ---" % (g0 - t0, g1 - t0))
    for e in sy:
        if g0 - 20 <= e["t"] <= g1 + 20 and e.get("method") not in noisy:
            print("  [%.0f s] %s" % (e["t"] - t0, json.dumps(e, ensure_ascii=False)[:400]))

# duely: každá událost battle zkráceně (kvůli remízám 0:0 apod.)
bt = [e for e in ev if e.get("type") in ("battle", "score")]
print("\n--- duely (battle; score jen první a poslední pro každý battle_id) ---")
seen = {}
for e in bt:
    if e["type"] == "score":
        seen.setdefault(e.get("battle_id"), []).append(e)
        continue
    print("  [%.0f s] %s" % (e["t"] - t0, json.dumps(e, ensure_ascii=False)[:500]))
for bid, sc in seen.items():
    print("  score %s: %d× , první [%.0f s] %s" % (bid, len(sc), sc[0]["t"] - t0, json.dumps(sc[0], ensure_ascii=False)[:250]))
    print("        poslední [%.0f s] %s" % (sc[-1]["t"] - t0, json.dumps(sc[-1], ensure_ascii=False)[:250]))

# python events_check.py soubor okno:OD-DO → zprávy sys v okně (s od začátku), bez bannerů
if len(sys.argv) > 2 and sys.argv[2].startswith("okno:"):
    a_, b_ = (float(x) for x in sys.argv[2][5:].split("-"))
    print(f"\n--- sys {a_:.0f}–{b_:.0f} s ---")
    cnt = {}
    for e in ev:
        if e.get("type") == "sys" and a_ <= e["t"] - t0 <= b_ and e.get("method") != "WebcastInRoomBannerMessage":
            m = e.get("method")
            cnt[m] = cnt.get(m, 0) + 1
            if cnt[m] <= 4:
                print("  [%.0f s] %s" % (e["t"] - t0, json.dumps(e, ensure_ascii=False)[:900]))
    print("počty:", cnt)
