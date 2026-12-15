#!/usr/bin/env python3
"""
Průzkum vysílání (15. 12. 2026) – workflow .github/workflows/pruzkum.yml
-------------------------------------------------------------------------
Projde všechny hotové úlohy v <cíl>/_fronta/hotovo a z jejich souborů událostí (bez stahování videa) zjistí, co
se ve vysílání ve videu ukáže: duely a výsledky (výhra / prohra / remíza), vypnuté komentáře, velké dary,
nový RICO / PONGO / CHARLEY, přehled ztlumených komentářů. Výpis do logu a souhrnu běhu – hledá se vysílání,
na kterém jde otestovat co nejvíc věcí najednou. Nic nikam nenahrává, databázi jen čte (celkový žebříček).

Konfigurace .github/pruzkum.txt: „uloha:“ = část názvu úlohy (prázdné = všechny).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import sys
from pathlib import Path

os.environ.setdefault("OVERLAY_DEBUG", "1")
import overlay  # noqa: E402
import render_job  # noqa: E402
from preview_render import read_config  # noqa: E402

log = logging.getLogger("pruzkum")


def hms(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def exists(remote: str, path: str) -> bool:
    r = render_job.rclone("lsjson", f"{remote}/{path}", capture=True)
    try:
        return r.returncode == 0 and bool(json.loads(r.stdout or "[]"))
    except ValueError:
        return False


def scan(events: list[dict], alltime: list[dict] | None) -> dict:
    ts = [e["t"] for e in events if isinstance(e.get("t"), (int, float))]
    t0 = min(ts)
    dur = max(ts) - t0
    geo = overlay.Geo(720, 1280)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ass = overlay.build_ass(events, t0, 0.0, geo, dur, alltime=alltime, avatars=False)
    out = buf.getvalue()
    duels = [{True: "výhra", False: "prohra", None: "remíza"}[b.get("won")] for b in ass.battle_results]
    duel_t = [b.get("start") for b in ass.battle_results]
    off = overlay.comments_off(events, t0 + dur)
    gifts = []
    for e in events:
        if e.get("type") == "gift" and not e.get("streak"):
            c = int(e.get("unit") or 0) * max(int(e.get("count") or 1), 1)
            gifts.append((c, e["t"] - t0, e.get("gift") or "?", overlay.name_of(e)))
    gifts.sort(reverse=True)
    titles = [(m["t"], overlay.TITLES.get(m["rank"], "?"), m["who"]) for m in ass.moments if m.get("kind") == "title"]
    muted = [float(v) for x in out.splitlines() if "přepnutí (s výstupu)" in x
             for v in x.split(":", 1)[1].split(",") if v.strip()]
    return {"t0": t0, "delka": dur, "duely": duels, "duel_t": duel_t, "off": [(a - t0, b - a) for a, b in off],
            "dary": gifts, "tituly": titles, "ztlumene": muted, "parts": sum(1 for e in events if e.get("type") == "part")}


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    opts, _ = read_config(Path(sys.argv[1])) if len(sys.argv) > 1 and Path(sys.argv[1]).exists() else ({}, [])
    prefix = (opts.get("uloha") or "").strip()
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "pruzkum"
    work.mkdir(parents=True, exist_ok=True)
    names = sorted((f["Name"] for f in json.loads(render_job.rclone(
        "lsjson", f"{remote}/_fronta/hotovo", "--files-only", capture=True).stdout or "[]")
        if f["Name"].endswith(".json") and prefix in f["Name"]))
    log.info("Úloh k průzkumu: %d", len(names))
    rows = []
    for name in names:
        try:
            job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
            ev = work / f"{Path(name).stem}.events.jsonl"
            if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
                log.warning("%s: události se nepodařilo stáhnout", name)
                continue
            try:
                await render_job.fill_from_db(job)
            except Exception as ex:                      # noqa: BLE001
                log.warning("%s: databáze: %s", name, ex)
            events = [json.loads(x) for x in ev.open(encoding="utf-8") if x.strip()]
            r = scan(events, job.get("alltime"))
            vids = all(exists(remote, v) for v in job["videos"]) or bool(
                job.get("combine") and exists(remote, f"{job['streamer']}/{job['combine']}.mp4"))
            r["video"] = vids
            r["name"] = Path(name).stem
            rows.append(r)
            big = [g for g in r["dary"] if g[0] >= overlay.BIG_GIFT]
            score = (("výhra" in r["duely"]) + ("prohra" in r["duely"]) + bool(r["off"]) + bool(big)
                     + bool(r["tituly"]) + bool(r["ztlumene"]))
            r["score"] = score
            log.info("=== %s | %s | video na Drivu: %s | skóre %d/6", r["name"], hms(r["delka"]),
                     "ano" if vids else "NE", score)
            log.info("  duely: %s", ", ".join(f"{d} ({hms(t - r['t0']) if t and t > 1e9 else hms(t or 0)})"
                                               for d, t in zip(r["duely"], r["duel_t"])) or "–")
            log.info("  vypnuté komentáře: %s", ", ".join(f"{hms(a)} na {int(d)} s" for a, d in r["off"]) or "–")
            log.info("  největší dary: %s", ", ".join(f"{g[2]} {g[0]} coinů od {g[3]} ({hms(g[1])})"
                                                      for g in r["dary"][:3]) or "–")
            log.info("  velkých darů (≥ %d): %d, z toho ≥ 1000: %d", overlay.BIG_GIFT, len(big),
                     sum(1 for g in big if g[0] >= 1000))
            log.info("  nový titul: %s", ", ".join(f"{w} → {t} ({hms(tt)})" for tt, t, w in r["tituly"]) or "–")
            log.info("  přehled ztlumených: %s", ", ".join(hms(t) for t in r["ztlumene"]) or "–")
            for e in events:                             # 15. 12.: dárky s efektem na obličeji – údaje o délce
                if e.get("type") == "gift_asset" and int((e.get("asset") or {}).get("resourceType") or 0) == 5:
                    def durs(d, path=""):
                        out = []
                        if isinstance(d, dict):
                            for k, v in d.items():
                                out += durs(v, f"{path}.{k}")
                        elif isinstance(d, list):
                            for i, v in enumerate(d[:5]):
                                out += durs(v, f"{path}[{i}]")
                        elif any(w in path.lower() for w in ("dur", "time", "len", "second")):
                            out.append(f"{path}={d}")
                        return out
                    log.info("  efekt na obličeji %s (%s): %s | klíče: %s", e.get("gift"), e.get("gift_id"),
                             ", ".join(durs(e))[:600] or "bez údaje o délce", ", ".join(sorted(e))[:300])
        except Exception as ex:                          # noqa: BLE001
            log.exception("%s: chyba průzkumu: %s", name, ex)
    rows.sort(key=lambda r: (-r["score"], not r["video"], -r["delka"]))
    lines = ["| vysílání | skóre | video | duely | vyp. koment. | max dar | titul | ztlumené |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['name']} | {r['score']}/6 | {'ano' if r['video'] else 'NE'} | {', '.join(r['duely']) or '–'} "
                     f"| {len(r['off'])}× | {r['dary'][0][0] if r['dary'] else 0} | "
                     f"{', '.join(t for _, t, _ in r['tituly']) or '–'} | {len(r['ztlumene'])}× |")
    print("\n".join(lines))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
