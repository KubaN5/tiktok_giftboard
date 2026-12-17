#!/usr/bin/env python3
"""
Zkušební render CELÉHO vysílání v jiném vzhledu (14. 12. 2026) – workflow .github/workflows/nahled-cele.yml
--------------------------------------------------------------------------------------------------------
Stejně jako ostrá výroba (render_job.py): všechny díly vysílání s úvodem a závěrem, celkový žebříček a statistiky
z databáze (jen čtení), profilovky, obrázky z _assety. Výsledek jen na Drive do <cíl>/_nahledy/cele_<vysílání>/
a zpráva na Telegram. Na YouTube nic, do databáze nic, fronta _fronta se nemění.

Konfigurace .github/nahled-cele.txt: „uloha: 2026-12-09“ (část názvu úlohy v _fronta/hotovo, např. datum; víc vysílání
ten den → to s nejvíc dary) a řádky „název: PROMĚNNÉ“ jako u nahled.txt. --only N = jen N-tá varianta
(každá varianta běží ve workflow jako samostatná úloha, všechny současně).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import render_job
import tracker
from preview_render import read_config

log = logging.getLogger("nahled-cele")


def probe(video: Path, entries: str) -> str:
    probe_ = shutil.which("ffprobe") or "ffprobe"
    return subprocess.run([probe_, "-v", "error", "-select_streams", "v:0", "-show_entries", entries, "-of",
                           "csv=p=0:s=x", str(video)], capture_output=True, text=True).stdout.strip()


def collect_thumbs(out: Path, th: dict, offset: float) -> None:
    """Přečte <díl>.thumbs.json od overlaye (momenty, Kč za coin, top dárci, ztlumení, kde je obraz) a přičte posun
    dílu – stejně jako tracker.py v ostré výrobě."""
    from PIL import Image
    side = out.with_suffix(".thumbs.json")
    if not side.exists():
        return

    def img(name):
        if not name:
            return None
        try:
            with Image.open(out.with_name(name)) as im:
                return im.convert("RGBA")
        except Exception:
            return None
    try:
        info = json.loads(side.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    th["moments"].extend({**m, "t": float(m["t"]) + offset} for m in info.get("moments") or [])
    th["rate"] = float(info.get("czk_per_coin") or th["rate"])
    th["coins"] = max(th["coins"], int(info.get("coins") or 0))
    if info.get("span"):
        s0, s1 = (float(x) + offset for x in info["span"])
        th["span"] = (th["span"][0] if th["span"] else s0, s1)
    if info.get("top"):
        th["top"] = [{"who": r.get("who"), "coins": int(r.get("coins") or 0), "img": img(r.get("av"))}
                     for r in info["top"]]
    th["muted"].extend({"who": r.get("who"), "text": r.get("text") or "", "t": float(r.get("t") or 0),
                        "img": img(r.get("av"))} for r in info.get("muted") or [])
    th["views"].extend([float(v[0]) + offset, float(v[1]) + offset, v[2]] for v in info.get("views") or [])
    th["canvas"] = info.get("canvas") or th["canvas"]


async def send_thumbs(ffmpeg: str, final: Path, th: dict, env: dict, vname: str, stem: str, folder: str) -> None:
    """17. 12.: kandidáti na miniaturu z hotového náhledu (vzhled varianty, např. vánoční) → Drive + Telegram."""
    import thumbs
    if th["coins"] <= 0 or not th["moments"]:
        log.warning("Miniatury: chybí momenty nebo částka")
        return
    for k in ("OVERLAY_XMAS",):                       # vánoční miniatury podle varianty, ne podle data vysílání
        if k in env:
            os.environ[k] = env[k]
    out_dir = final.parent / "miniatury"
    out_dir.mkdir(exist_ok=True)
    named = final.with_name(f"{stem}.mp4")           # datum v názvu (miniatury podle něj poznají den)
    final.rename(named)
    try:
        dur = float(probe(named, "format=duration").split("x")[0] or 0)
        cards = [{"who": r["who"], "czk": round(r["coins"] * th["rate"]), "img": r.get("img")}
                 for r in th["top"] if r.get("coins")][:3]
        files = thumbs.make(ffmpeg, named, th["moments"], thumbs.kc_text(th["coins"], th["rate"]), out_dir, dur,
                            span=th["span"], top=cards, muted=th["muted"], views=th["views"], canvas=th["canvas"])
    except Exception as ex:
        log.warning("Miniatury se nepovedly: %s", ex)
        files = []
    finally:
        named.rename(final)
    if not files:
        return
    for f in files:
        render_job.rclone_ok("copyto", str(f), f"{folder}/miniatury_{vname}/{f.name}")
    log.info("Miniatury: %s", ", ".join(f.name for f in files))
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send_photos([(f.name, f.read_bytes()) for f in files],
                                           f"🖼 <b>Kandidáti na miniaturu</b> · {tracker.tg_escape(vname)} · "
                                           f"{tracker.tg_escape(stem)}\nDrive: <code>{tracker.tg_escape(folder)}/miniatury_"
                                           f"{tracker.tg_escape(vname)}</code>")


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser()
    ap.add_argument("config", type=Path)
    ap.add_argument("--only", type=int, default=0, help="jen N-tá varianta (1…)")
    ap.add_argument("--count", action="store_true", help="vypsat počet variant (pro matici workflow) a skončit")
    ap.add_argument("--diag", action="store_true", help="jen vypsat, kdy se ve videu ukáže přehled ztlumených / "
                                                        "smazaných komentářů (bez renderu)")
    a = ap.parse_args()
    opts, variants = read_config(a.config)
    if a.count:
        print(json.dumps(list(range(1, len(variants) + 1))))
        return 0
    if a.only:
        variants = [variants[a.only - 1]]
    tracker.TELEGRAM = tracker.Telegram.from_env()
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "nahled-cele"
    shutil.rmtree(work, ignore_errors=True)
    (work / "src").mkdir(parents=True)

    # --- úloha (vysílání) -----------------------------------------------------------------------------------
    prefix = (opts.get("uloha") or "").strip()
    names = sorted((f["Name"] for f in json.loads(render_job.rclone(
        "lsjson", f"{remote}/_fronta/hotovo", "--files-only", capture=True).stdout or "[]")
        if f["Name"].endswith(".json") and prefix in f["Name"]), reverse=True)   # <účet>_<datum>_<čas>.json
    if not names:
        raise SystemExit(f"V _fronta/hotovo není úloha s „{prefix}“ v názvu")
    best = None
    for name in names:
        job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
        ev = work / "src" / f"{Path(name).stem}.events.jsonl"
        if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
            continue
        gifts = sum(1 for line in ev.open(encoding="utf-8") if '"gift"' in line)
        log.info("Kandidát %s: %d dílů, %d řádků s dary", name, len(job["videos"]), gifts)
        if best is None or gifts > best[0]:
            best = (gifts, name, job)
    if best is None:
        raise SystemExit("Události vysílání se nepodařilo stáhnout")
    _, name, job = best
    streamer = job["streamer"]
    log.info("=== Vysílání %s (@%s), díly: %s", name, streamer, ", ".join(Path(v).name for v in job["videos"]))
    await render_job.fill_from_db(job)

    src = work / "src" / streamer
    local: list[Path] = []
    for v in job["videos"]:
        dest = src / Path(v).name
        if not render_job.rclone_ok("copyto", f"{remote}/{v}", str(dest)):
            local = []
            break
        local.append(dest)
    if not local and job.get("combine"):           # díly z _prace/ už nejsou → spojené video
        dest = src / f"{job['combine']}.mp4"
        if render_job.rclone_ok("copyto", f"{remote}/{streamer}/{job['combine']}.mp4", str(dest)):
            local = [dest]
    if not local:
        raise SystemExit("Video vysílání se nepodařilo stáhnout")
    ev = src / Path(job["events"]).name
    if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
        raise SystemExit("Události vysílání se nepodařilo stáhnout")
    if job.get("avatars"):
        render_job.rclone_ok("copyto", f"{remote}/{job['avatars']}",
                             str(ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))))
    assets = work / "assets"
    if render_job.rclone("copy", f"{remote}/_assety", str(assets)).returncode == 0 and any(assets.glob("*")):
        os.environ["OVERLAY_ASSETS"] = str(assets)
    extra: list[str] = []
    for key, flag in (("alltime", "--alltime"), ("stats", "--stats")):
        if job.get(key):
            p = work / f"{key}.json"
            p.write_text(json.dumps(job[key], ensure_ascii=False), encoding="utf-8")
            extra += [flag, str(p)]
    big = max(local, key=lambda p: p.stat().st_size)
    size = probe(big, "stream=width,height")
    if size:
        extra += ["--size", size]

    if a.diag:                                     # 14. 12.: kde je ve videu přehled ztlumených komentářů (každý vzhled)
        for vname, env in variants:
            off = 0.0
            for idx, video in enumerate(local):
                flags = [*(["--intro"] if idx == 0 else []), *(["--outro"] if idx == len(local) - 1 else [])]
                r = subprocess.run([sys.executable, "overlay.py", str(video), "--events", str(ev), "--out",
                                    str(work / "diag.mp4"), "--ffmpeg", ffmpeg, "--frame", "0", *extra, *flags],
                                   env={**os.environ, **env, "OVERLAY_DEBUG": "1"}, capture_output=True, text=True)
                dur = float(probe(video, "format=duration").split("x")[0] or 0)
                lines = [x for x in r.stdout.splitlines() if "Ztlumeno / smazáno" in x]
                ts = []
                for x in r.stdout.splitlines():
                    if "přepnutí (s výstupu)" in x:
                        ts = [float(v) for v in x.split(":", 1)[1].split(",") if v.strip()]
                log.info("%s | díl %d: %s | časy ve spojeném videu: %s", vname, idx + 1,
                         (lines[0].strip() if lines else "žádný přehled"), ", ".join(
                             f"{int((off + t) // 3600)}:{int((off + t) % 3600 // 60):02d}:{int((off + t) % 60):02d}"
                             for t in ts) or "–")
                if r.returncode != 0:
                    log.warning("overlay: %s", r.stderr[-800:])
                off += dur
        return 0

    # --- render -------------------------------------------------------------------------------------------
    folder = f"{remote}/_nahledy/cele_{Path(name).stem}"
    for vname, env in variants:
        started = time.monotonic()
        outs: list[Path] = []
        ok = True
        only_parts = {int(x) for x in (opts.get("dily") or "").replace(",", " ").split() if x.isdigit()}
        want_thumbs = (opts.get("miniatury") or "").strip().lower() in ("ano", "1", "yes")
        th = {"moments": [], "rate": 0.0, "coins": 0, "span": None, "top": [], "muted": [], "views": [], "canvas": None}
        th_off = 0.0
        for idx, video in enumerate(local):
            if only_parts and idx + 1 not in only_parts:  # 17. 12.: „dily: 1, 3“ = jen tyto díly (diagnostika)
                continue
            out = work / "out" / f"{vname}_dil{idx + 1}.mp4"
            out.parent.mkdir(exist_ok=True)
            flags = [*(["--intro"] if idx == 0 else []), *(["--outro"] if idx == len(local) - 1 else [])]
            log.info("=== %s – díl %d/%d (%s)", vname, idx + 1, len(local), " ".join(f"{k}={v}" for k, v in env.items()))
            t_part = time.monotonic()
            r = subprocess.run([sys.executable, "overlay.py", str(video), "--events", str(ev), "--out", str(out),
                                "--ffmpeg", ffmpeg, *extra, *flags], env={**os.environ, **env},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            # 17. 12.: délka dílu, doba renderu a časy kroků (render 6. 12. se skřítkem trval o 50 min déle)
            dur_ = float(probe(video, "format=duration").split("x")[0] or 0)
            log.info("díl %d: %.1f min videa, render %.1f min", idx + 1, dur_ / 60, (time.monotonic() - t_part) / 60)
            for x in (r.stdout or "").splitlines():
                if x.startswith("⏱") or x.startswith("Skřítek") or "SEI" in x or "kamery" in x:
                    log.info("   %s", x[:400])
            if r.returncode != 0 or not out.exists():
                log.warning("%s díl %d se nepovedl: %s", vname, idx + 1, (r.stderr or "")[-1500:])
                ok = False
                break
            outs.append(out)
            if want_thumbs:                              # 17. 12.: momenty pro miniatury (jako sběrač v ostré výrobě)
                collect_thumbs(out, th, th_off)
                th_off += float(probe(out, "format=duration").split("x")[0] or 0)
            if len(local) > 1:                       # průběžně na Drive – kdyby úloha nedoběhla, díly zůstanou
                render_job.rclone_ok("copyto", str(out), f"{folder}/{out.name}")
        final = work / "out" / f"{vname}.mp4"
        if ok and len(outs) == 1:
            outs[0].rename(final)
        elif ok:
            lst = work / "out" / "concat.txt"
            lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in outs), encoding="utf-8")
            r = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                                "-movflags", "+faststart", str(final)], capture_output=True, text=True)
            ok = r.returncode == 0 and final.exists()
            if not ok:
                log.warning("Spojení dílů se nepovedlo: %s", r.stderr[-800:])
        if ok and render_job.rclone_ok("copyto", str(final), f"{folder}/{final.name}"):
            if len(outs) > 1:                        # spojené video je nahrané → díly na Drivu už nejsou potřeba
                for p in outs:
                    render_job.rclone("deletefile", f"{folder}/{p.name}")
            mins = (time.monotonic() - started) / 60
            length = float(probe(final, "format=duration").split("x")[0] or 0) if final.exists() else 0
            msg = (f"🎬 <b>Celé vysílání ve vzhledu „{tracker.tg_escape(vname)}“ je hotové</b>\n"
                   f"{tracker.tg_escape(Path(name).stem)} · {int(length // 3600)} h {int(length % 3600 // 60)} min videa · "
                   f"render {mins:.0f} min\nDrive: <code>{tracker.tg_escape(folder + '/' + final.name)}</code>")
        else:
            msg = (f"⚠️ <b>Celé vysílání ve vzhledu „{tracker.tg_escape(vname)}“ se nepovedlo</b>"
                   + (f"\nHotové díly jsou na Drivu: <code>{tracker.tg_escape(folder)}</code>" if outs and len(local) > 1 else ""))
        log.info(msg)
        if tracker.TELEGRAM:
            await tracker.TELEGRAM.send(msg)
        if ok and want_thumbs and final.exists():
            await send_thumbs(ffmpeg, final, th, env, vname, Path(name).stem, folder)
        for p in outs + [final]:
            p.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
