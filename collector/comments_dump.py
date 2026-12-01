"""Vypíše komentáře z .events.jsonl jako řádky 'C|{json}' (pro stažení z logu Actions)."""
import json, sys
for l in open(sys.argv[1], encoding="utf-8"):
    if l.strip():
        e = json.loads(l)
        if e.get("type") == "comment":
            print("C|" + json.dumps({"t": e["t"], "user": e.get("user"), "text": e.get("text")}, ensure_ascii=False))
