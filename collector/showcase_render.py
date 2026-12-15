#!/usr/bin/env python3
"""
Spojená ukázka vzhledu (15. 12. 2026) – workflow .github/workflows/ukazka.yml
-----------------------------------------------------------------------------
Z několika skutečných vysílání vyrobí jedno video složené z úseků, ve kterých se ukáže všechno, co overlay umí
(výhra a prohra v duelu, velký dar, nový RICO / PONGO / CHARLEY, přehled ztlumených komentářů, vypnuté komentáře).
Každý úsek se renderuje jako u ostré výroby (profilovky, celkový žebříček z databáze), nahoře dostane popisek, pak
se úseky spojí. Výsledek: Drive <cíl>/_nahledy/ukazka_<čas>/ + menší verze na Telegram. Nic dalšího nemění.

.github/ukazka.txt:
  usek: <část názvu úlohy> od=H:MM:SS delka=<s> popis=„…“        (čas od začátku vysílání)
  usek: <část názvu úlohy> duel=vyhra|prohra popis=„…“           (konec první takové bitvy: 50 s před + 25 s po)
  <název varianty>: PROMĚNNÉ                                       (jako nahled.txt; --only N = jen N-tá)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import render_job
import tracker
from preview_render import read_config, send_video

log = logging.getLogger("ukazka")


def secs(v: str) -> float:
    s = 0.0
    for p in v.split(":"):
        s = s * 60 + float(p)
    return s


def read_segments(path: Path) -> list[dict]:
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.lower().startswith("usek:"):
            continue
        toks = shlex.split(line.split(":", 1)[1])
        seg = {"uloha": toks[0]}
        for t in toks[1:]:
            k, _, v = t.partition("=")
            seg[k] = v
        out.append(seg)
    return out


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser()
    ap.add_argument("config", type=Path)
    ap.add_argument("--only", type=int, default=0)
    ap.add_argument("--count", action="store_true")
    a = ap.parse_args()
    _, variants = read_config(a.config)
    variants = [(n, e) for n, e in variants if n.lower() != "usek"]
    if a.count:
        print(json.dumps(list(range(1, len(variants) + 1))))
        return 0
    if a.only:
        variants = [variants[a.only - 1]]
    segs = read_segments(a.config)
    tracker.TELEGRAM = tracker.Telegram.from_env()
    remote = (os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel").rstrip("/")
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    work = Path(os.getenv("RUNNER_TEMP") or "/tmp") / "ukazka"
    shutil.rmtree(work, ignore_errors=True)
    (work / "src").mkdir(parents=True)
    import overlay

    names = [f["Name"] for f in json.loads(render_job.rclone("lsjson", f"{remote}/_fronta/hotovo", "--files-only",
                                                             capture=True).stdout or "[]") if f["Name"].endswith(".json")]
    streams: dict[str, dict] = {}                     # uloha → úloha, události, soubory
    assets = work / "assets"
    if render_job.rclone("copy", f"{remote}/_assety", str(assets)).returncode == 0 and any(assets.glob("*")):
        os.environ["OVERLAY_ASSETS"] = str(assets)

    def stream(key: str) -> dict:
        if key in streams:
            return streams[key]
        cand = sorted(n for n in names if key in n)
        exact = [n for n in cand if Path(n).stem.endswith(key)]
        name = (exact or cand or [None])[0]
        if not name:
            raise SystemExit(f"Úloha „{key}“ v _fronta/hotovo není")
        job = json.loads(render_job.rclone("cat", f"{remote}/_fronta/hotovo/{name}", capture=True).stdout)
        d = work / "src" / Path(name).stem
        d.mkdir(parents=True, exist_ok=True)
        ev = d / Path(job["events"]).name
        if not render_job.rclone_ok("copyto", f"{remote}/{job['events']}", str(ev)):
            raise SystemExit(f"{name}: události se nepodařilo stáhnout")
        if job.get("avatars"):
            render_job.rclone_ok("copyto", f"{remote}/{job['avatars']}",
                                 str(ev.with_name(ev.name.replace(".events.jsonl", ".avatars.zip"))))
        streams[key] = {"name": name, "job": job, "dir": d, "ev": ev, "events": overlay.load_events(ev), "local": {}}
        return streams[key]

    for s in {seg["uloha"] for seg in segs}:
        st = stream(s)
        await render_job.fill_from_db(st["job"])
        ev = st["events"]
        ts = [e["t"] for e in ev if isinstance(e.get("t"), (int, float))]
        st["t0"] = min(ts)
        if any("duel" in seg for seg in segs if seg["uloha"] == s):       # výsledky bitev jako ve videu
            with contextlib.redirect_stdout(io.StringIO()):
                ass = overlay.build_ass(ev, st["t0"], 0.0, overlay.Geo(720, 1280), max(ts) - st["t0"],
                                        alltime=st["job"].get("alltime"), avatars=False)
            st["battles"] = ass.battle_results
        extra = []
        for key in ("alltime", "stats"):
            if st["job"].get(key):
                p = st["dir"] / f"{key}.json"
                p.write_text(json.dumps(st["job"][key], ensure_ascii=False), encoding="utf-8")
                extra += [f"--{key}", str(p)]
        st["extra"] = extra
        log.info("Vysílání %s: díly %s", st["name"], ", ".join(Path(v).name for v in st["job"]["videos"]))

    def video_at(st: dict, T: float) -> tuple[Path, float]:
        """Díl videa a sekunda v něm pro absolutní čas T."""
        job, ev = st["job"], st["events"]
        parts = sorted((float(e["t"]), e.get("file")) for e in ev if e.get("type") == "part")
        vid = job["videos"][0]
        for t, f in parts:
            if t <= T and f:
                vid = next((v for v in job["videos"] if Path(v).stem in (f, f + "_dil1")), vid)
        local = st["local"].get(vid)
        if local is None:
            local = st["dir"] / Path(vid).name
            if not render_job.rclone_ok("copyto", f"{remote}/{vid}", str(local)):
                if job.get("combine"):
                    vid = f"{job['streamer']}/{job['combine']}.mp4"
                    local = st["dir"] / Path(vid).name
                    if not local.exists() and not render_job.rclone_ok("copyto", f"{remote}/{vid}", str(local)):
                        raise SystemExit(f"{st['name']}: video se nepodařilo stáhnout")
                else:
                    raise SystemExit(f"{st['name']}: video se nepodařilo stáhnout")
            st["local"][vid] = local
        return local, T - overlay.part_start(ev, local)

    plan = []                                         # (popis, soubor, začátek, délka, vysílání)
    for seg in segs:
        st = stream(seg["uloha"])
        if "duel" in seg:
            want = {"vyhra": True, "prohra": False, "remiza": None}[seg["duel"]]
            b = next((b for b in st.get("battles") or [] if b.get("won") is want), None)
            if not b:
                log.warning("%s: duel %s není", seg["uloha"], seg["duel"])
                continue
            T, ln = b["finish"] - 50, 75.0
        else:
            T, ln = st["t0"] + secs(seg["od"]), float(seg.get("delka") or 40)
        vid, off = video_at(st, T)
        plan.append((seg.get("popis") or "", vid, max(0.0, off), ln, st))
        log.info("Úsek „%s“: %s od %d:%02d, %d s", seg.get("popis"), vid.name, off // 60, off % 60, ln)

    font = Path(__file__).with_name("fonts") / "Inter-ExtraBold.otf"
    stamp = time.strftime("%Y-%m-%d_%H-%M")
    dest = f"{remote}/_nahledy/ukazka_{stamp}"
    for vname, env in variants:
        started = time.monotonic()
        parts: list[Path] = []
        for i, (popis, vid, start, ln, st) in enumerate(plan, 1):
            out = work / f"seg{i:02d}.mp4"
            r = subprocess.run([sys.executable, "overlay.py", str(vid), "--events", str(st["ev"]), "--out", str(out),
                                "--start", f"{start:.1f}", "--duration", f"{ln:.1f}", "--crf", "20", *st["extra"]],
                               env={**os.environ, **env}, capture_output=True, text=True)
            if r.returncode != 0 or not out.exists():
                log.warning("Úsek %d se nepovedl: %s", i, (r.stderr or "")[-800:])
                continue
            parts.append((out, popis))
        if not parts:
            continue
        # popisek úseku nahoře uprostřed (prvních 5 s) + spojení do jednoho videa
        inputs, chains = [], []
        for k, (p, popis) in enumerate(parts):
            inputs += ["-i", str(p)]
            txt = popis.replace("\\", "\\\\").replace(":", r"\:").replace("'", "’")
            chains.append(f"[{k}:v]setsar=1,drawtext=fontfile='{font}':text='{txt}':fontsize=34:fontcolor=white:"
                          f"box=1:boxcolor=0x1E2430@0.78:boxborderw=16:x=(w-text_w)/2:y=6:enable='lt(t,5)'[v{k}];"
                          f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo[a{k}]")
        graph = ";".join(chains) + ";" + "".join(f"[v{k}][a{k}]" for k in range(len(parts))) + \
            f"concat=n={len(parts)}:v=1:a=1[v][a]"
        final = work / f"{vname}.mp4"
        r = subprocess.run([ffmpeg, "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "128k",
                            "-movflags", "+faststart", str(final)], capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("Spojení se nepovedlo: %s", r.stderr[-800:])
            continue
        render_job.rclone_ok("copyto", str(final), f"{dest}/{final.name}")
        small = final.with_name(final.stem + "_720p.mp4")
        total = sum(ln for _, _, _, ln, _ in plan)
        for scale, crf, ab in (("1280:720", 28, "96k"), ("960:540", 31, "64k"), ("854:480", 33, "64k")):
            subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(final), "-vf", f"scale={scale},setsar=1", "-c:v",
                            "libx264", "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", ab,
                            "-movflags", "+faststart", str(small)], capture_output=True)
            if small.exists() and small.stat().st_size <= 48 * 1024 * 1024:
                break
        if small.exists() and small.stat().st_size <= 49 * 1024 * 1024:
            await send_video(small, f"Ukázka – {vname}", total)
        log.info("%s hotovo za %d min", vname, (time.monotonic() - started) // 60)
        for p, _ in parts:
            p.unlink(missing_ok=True)
    if tracker.TELEGRAM:
        await tracker.TELEGRAM.send(f"🎬 <b>Spojená ukázka vzhledu hotová</b>\n"
                                    f"Plná kvalita na Drivu: <code>{tracker.tg_escape(dest)}</code>")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
