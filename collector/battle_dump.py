"""Diagnostika (16. 12.): výpis zpráv o duelech ze souboru událostí (časy, akce, délka, konec, skóre).
python battle_dump.py events.jsonl"""
import json
import sys
from datetime import datetime

last_score = {}
for line in open(sys.argv[1], encoding="utf-8"):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    ty = e.get("type")
    if ty in ("battle", "battle_task", "battle_mission", "battle_punish", "battle_items", "mission"):
        d = {k: v for k, v in e.items() if k not in ("anchors",)}
        print(datetime.fromtimestamp(e["t"]).strftime("%H:%M:%S.%f")[:-3], json.dumps(d, ensure_ascii=False)[:400])
    elif ty == "score":
        bid = e.get("battle_id")
        sc = tuple(sorted((e.get("scores") or {}).values()))
        if last_score.get(bid) != sc and len(last_score) < 10**6:
            last_score[bid] = sc
    elif ty not in ("gift", "comment", "like", "member", "viewers", "gift_asset", "social", "part", "meta", "room"):
        pass
types = {}
for line in open(sys.argv[1], encoding="utf-8"):
    try:
        types[json.loads(line).get("type")] = types.get(json.loads(line).get("type"), 0) + 1
    except ValueError:
        pass
print("typy událostí:", types)
