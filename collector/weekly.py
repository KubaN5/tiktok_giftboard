#!/usr/bin/env python3
"""
Týdenní kompilace „TOP 10 dárků týdne“ (od 14. 12. 2026, workflow .github/workflows/weekly.yml)
----------------------------------------------------------------------------------------------
Každé pondělí ráno vezme Shorts z uplynulého týdne (po–ne, podle data vysílání) z <cíl>/YouTube na Drivu, vybere
N největších darů (výchozí 10) a slepí z nich jedno video na šířku 1920×1080 s odpočtem od 10. místa k 1.:
uprostřed klip na výšku, pod ním rozmazaný stejný klip, vlevo pořadí + dárce + dar + částka, vpravo nadpis týdne.
Úvodní a závěrečná karta, kapitoly v popisu, vlastní miniatura. Nahraje na YouTube (výchozí neveřejně) a pošle
na Telegram s tlačítkem „Zveřejnit“ (obslouží malina). Hotový týden se zapíše do <cíl>/_kompilace/<pondělí>.json
→ další běh ho znovu nenahraje (--force ano).

Údaje o daru bere ze souboru <short>.json vedle klipu (sběrač ho ukládá od 14. 12.); u starších Shorts je dopočítá
z událostí vysílání (úloha v _fronta/hotovo → events.jsonl na Drivu, drží se 14 dní).

Použití:  python weekly.py --remote gdrive:Shopadel [--week 2026-12-07] [--top 10] [--force] [--dry]
Prostředí: YOUTUBE_CLIENT_ID / _SECRET / _REFRESH_TOKEN, TELEGRAM_BOT_TOKEN / _CHAT_ID, SUPABASE_URL (obrázky),
           WEEKLY_PRIVACY (unlisted), WEEKLY_PLAYLIST (volitelně), WEEKLY_CHANNEL (Shopaholic Adel)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import tracker
import youtube_api

log = logging.getLogger("weekly")
W, H = 1920, 1080
CLIP_W = 608                                   # klip 9:16 na výšku 1080
CLIP_X = (W - CLIP_W) // 2
INTRO, OUTRO = 3.5, 5.0                        # s
FONTS = Path(__file__).with_name("fonts")
SHORT_RE = re.compile(r"^(?P<streamer>.+?)_(?P<stem>(?P<d>\d{4}-\d{2}-\d{2})_(?P<h>\d{2})-(?P<m>\d{2})[^/]*?)"
                      r"_short(?P<n>\d*)\.mp4$")
MONTHS = ("ledna", "února", "března", "dubna", "května", "června", "července", "srpna", "září", "října",
          "listopadu", "prosince")
PINK, TEAL, GOLD = (254, 44, 85), (37, 244, 238), (255, 200, 61)
GLOW_A, GLOW_B = (150, 20, 60), (10, 110, 112)          # záře úvodní / závěrečné karty (vlevo nahoře, vpravo dole)
if (os.getenv("WEEKLY_STYLE") or "").strip().lower() == "zlatomodra":   # 15. 12. návrh: barvy nového overlaye
    PINK, TEAL = (236, 184, 64), (104, 156, 244)         # akcent zlatá (místo růžové), modrá (místo tyrkysové)
    GLOW_A, GLOW_B = (150, 108, 22), (22, 62, 150)


def rclone(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    cmd = [os.getenv("RCLONE_PATH") or "rclone", *args, "--retries", "5", "--low-level-retries", "20"]
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)


def rclone_json(path: str) -> list[dict]:
    r = rclone("lsjson", path, "--files-only", capture=True)
    if r.returncode != 0:
        if "directory not found" in (r.stderr or ""):
            return []
        raise SystemExit(f"{path} se nepodařilo načíst: {(r.stderr or '').strip()[-400:]}")
    return json.loads(r.stdout or "[]")


def rclone_cat(path: str) -> str | None:
    r = rclone("cat", path, capture=True)
    return r.stdout if r.returncode == 0 else None


# ---------------------------------------------------------------- výběr darů týdne
def week_range(arg: str | None, today: date | None = None) -> tuple[date, date]:
    """Pondělí a neděle týdne: --week = libovolný den v týdnu, jinak minulý týden."""
    d = date.fromisoformat(arg) if arg else (today or date.today()) - timedelta(days=7)
    mon = d - timedelta(days=d.weekday())
    return mon, mon + timedelta(days=6)


def fmt_range(mon: date, sun: date) -> str:
    if mon.month == sun.month:
        return f"{mon.day}.–{sun.day}. {sun.month}. {sun.year}"
    if mon.year == sun.year:
        return f"{mon.day}. {mon.month}. – {sun.day}. {sun.month}. {sun.year}"
    return f"{mon.day}. {mon.month}. {mon.year} – {sun.day}. {sun.month}. {sun.year}"


def week_shorts(files: list[dict], mon: date, sun: date) -> list[dict]:
    out = []
    names = {f["Name"] for f in files}
    for f in files:
        m = SHORT_RE.match(f["Name"])
        if not m:
            continue
        d = date.fromisoformat(m["d"])
        if mon <= d <= sun:
            out.append({"name": f["Name"], "streamer": m["streamer"], "stem": m["stem"],
                        "n": int(m["n"] or 1), "start": datetime.fromisoformat(f"{m['d']} {m['h']}:{m['m']}"),
                        "meta_file": f["Name"][:-4] + ".json" if f["Name"][:-4] + ".json" in names else None,
                        "size": f.get("Size") or 0})
    return out


class Jobs:
    """Hotové úlohy z _fronta/hotovo – ID videí na YouTube a cesty k událostem (pro starší Shorts bez .json)."""

    def __init__(self, remote: str):
        self.remote, self.items = remote, None

    def load(self) -> list[dict]:
        if self.items is None:
            self.items = []
            for f in rclone_json(f"{self.remote}/_fronta/hotovo"):
                if f["Name"].endswith(".json"):
                    txt = rclone_cat(f"{self.remote}/_fronta/hotovo/{f['Name']}")
                    try:
                        self.items.append(json.loads(txt or ""))
                    except ValueError:
                        pass
        return self.items

    def for_stem(self, stem: str) -> dict | None:
        for j in self.load():
            stems = {Path(v).stem for v in j.get("videos") or []} | ({j["combine"]} if j.get("combine") else set())
            if stem in stems:
                return j
        return None

    def main_video(self, stem: str) -> str | None:
        j = self.for_stem(stem)
        for name, vid in ((j or {}).get("youtube_ids") or {}).items():
            if "_short" not in name:
                return vid
        return None


def meta_from_events(remote: str, jobs: Jobs, s: dict, work: Path, cache: dict) -> dict | None:
    """Starší Short bez .json: dar dopočítá z událostí vysílání stejným výběrem jako při výrobě Shorts."""
    import overlay
    job = jobs.for_stem(s["stem"])
    if not job or not job.get("events"):
        return None
    key = job["events"]
    if key not in cache:
        dest = work / "events" / Path(key).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = rclone("copyto", f"{remote}/{key}", str(dest))
        cache[key] = overlay.load_events(dest) if r.returncode == 0 and dest.exists() else None
    evs = cache[key]
    if not evs:
        return None
    gifts = tracker.best_gifts(evs, s["streamer"])
    if not 1 <= s["n"] <= len(gifts):
        return None
    overlay.load_rate(s["start"].date())
    return tracker.short_meta(gifts[s["n"] - 1], overlay.USD_PER_COIN * overlay.CZK_PER_USD)


def pick(remote: str, shorts: list[dict], jobs: Jobs, work: Path, top: int) -> list[dict]:
    cache: dict = {}
    for s in shorts:
        meta = None
        if s["meta_file"]:
            try:
                meta = json.loads(rclone_cat(f"{remote}/YouTube/{s['meta_file']}") or "")
            except ValueError:
                meta = None
        if meta is None:
            try:
                meta = meta_from_events(remote, jobs, s, work, cache)
            except Exception as ex:
                log.warning("%s: údaje o daru se nepodařilo dopočítat: %s", s["name"], ex)
        if meta is None:
            log.warning("%s: bez údajů o daru – vynechávám", s["name"])
        s["meta"] = meta
    ok = [s for s in shorts if s.get("meta") and int(s["meta"].get("coins") or 0) > 0]
    ok.sort(key=lambda s: (-int(s["meta"]["coins"]), s["start"], s["n"]))
    return ok[:top]


# ---------------------------------------------------------------- grafika (Pillow)
def font(name: str, size: int):
    from PIL import ImageFont
    files = {"anton": "Anton-Regular.ttf", "black": "ArchivoBlack-Regular.ttf", "bold": "Inter-Bold.otf",
             "xbold": "Inter-ExtraBold.otf", "semi": "Inter-SemiBold.otf", "reg": "Inter-Regular.otf"}
    p = FONTS / files[name]
    return ImageFont.truetype(str(p), size) if p.exists() else ImageFont.load_default(size)


def fit(draw, text: str, name: str, size: int, width: int, low: int = 18):
    while size > low and draw.textlength(text, font=font(name, size)) > width:
        size -= 2
    return font(name, size)


def shadow_text(img, xy, text, fnt, fill, anchor="la", blur=6, offset=(0, 3), alpha=150):
    from PIL import Image, ImageDraw, ImageFilter
    sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).text((xy[0] + offset[0], xy[1] + offset[1]), text, font=fnt, fill=(0, 0, 0, alpha), anchor=anchor)
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(blur)))
    ImageDraw.Draw(img).text(xy, text, font=fnt, fill=fill, anchor=anchor)


def circle(im, size: int):
    from PIL import Image, ImageDraw
    im = im.convert("RGBA").resize((size, size))
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(im, (0, 0), mask.resize((size, size)))
    return out


def top_donor(streamer: str, mon, sun) -> dict | None:
    """26. 12. (Jakub): největší dárce týdne (součet všech darů po–ne) pro závěrečnou kartu – veřejná funkce webu."""
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY") or ""
    if not url or not key or not streamer:
        return None
    try:
        import httpx
        import overlay
        r = httpx.post(f"{url}/rest/v1/rpc/leaderboard", timeout=30, headers={"apikey": key},
                       json={"p_streamer": streamer, "p_period": "range", "p_from": mon.isoformat(),
                             "p_to": sun.isoformat(), "p_limit": 1})
        r.raise_for_status()
        rows = r.json() or []
        if not rows:
            return None
        row = rows[0]
        overlay.load_rate(sun)
        coins = int(row.get("diamonds") or 0)
        who = overlay.clean(row.get("nickname"), 26) or overlay.clean(row.get("unique_id"), 26)
        return {"who": who, "uid": str(row.get("user_id") or ""), "coins": coins,
                "kc": round(coins * overlay.USD_PER_COIN * overlay.CZK_PER_USD)} if who and coins else None
    except Exception as ex:
        log.warning("Největšího dárce týdne se nepodařilo načíst: %s", ex)
        return None


def czk(n) -> str:
    return f"{tracker.fmt_int(n)} Kč"


def clip_panel(rank: int, total: int, meta: dict, week: str, channel: str, gift_img, avatar) -> "Image":
    """Průhledná vrstva 1920×1080 přes klip: vlevo pořadí a dar, vpravo nadpis týdne, rámeček kolem klipu."""
    from PIL import Image, ImageDraw, ImageFilter
    import overlay
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # ztmavení stran (klip uprostřed zůstává jasný)
    side = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(side)
    sd.rectangle((0, 0, CLIP_X, H), fill=(8, 8, 14, 120))
    sd.rectangle((CLIP_X + CLIP_W, 0, W, H), fill=(8, 8, 14, 120))
    img.alpha_composite(side)
    # stín a rámeček kolem klipu
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rectangle((CLIP_X - 6, -10, CLIP_X + CLIP_W + 6, H + 10), fill=(0, 0, 0, 170))
    glow = glow.filter(ImageFilter.GaussianBlur(18))
    hole = Image.new("L", (W, H), 255)
    ImageDraw.Draw(hole).rectangle((CLIP_X, 0, CLIP_X + CLIP_W - 1, H), fill=0)
    glow.putalpha(Image.composite(glow.getchannel("A"), Image.new("L", (W, H), 0), hole))
    img.alpha_composite(glow)
    d.rectangle((CLIP_X - 4, 0, CLIP_X - 1, H), fill=PINK + (255,))
    d.rectangle((CLIP_X + CLIP_W, 0, CLIP_X + CLIP_W + 3, H), fill=TEAL + (255,))

    # ---- vlevo: pořadí, dárce, dar, částka
    L, LW = 60, CLIP_X - 120
    cx = L + LW // 2
    medal = {1: GOLD, 2: (214, 220, 228), 3: (226, 150, 90)}.get(rank, (255, 255, 255))
    shadow_text(img, (cx, 90), f"{rank}.", font("anton", 230), medal + (255,), anchor="ma", blur=10)
    shadow_text(img, (cx, 378), "MÍSTO", font("xbold", 34), (255, 255, 255, 220), anchor="ma")
    y = 440
    if avatar is not None:
        img.alpha_composite(circle(avatar, 116), (cx - 58, y))
        ImageDraw.Draw(img).ellipse((cx - 61, y - 3, cx + 61, y + 119), outline=medal + (255,), width=4)
        y += 136
    who = overlay.clean(meta.get("who"), 26) or "?"
    shadow_text(img, (cx, y), who, fit(d, who, "xbold", 46, LW), (255, 255, 255, 255), anchor="ma")
    y += 60
    if meta.get("user") and meta["user"] != meta.get("who"):
        handle = "@" + overlay.clean(meta["user"], 30)
        shadow_text(img, (cx, y), handle, fit(d, handle, "semi", 26, LW), (200, 205, 215, 255), anchor="ma")
        y += 40
    y += 16
    gift = (meta.get("gift") or "dar") + (f" ×{meta['count']}" if int(meta.get("count") or 1) > 1 else "")
    if gift_img is not None:
        g = gift_img.convert("RGBA")
        g.thumbnail((130, 130))
        img.alpha_composite(g, (cx - g.width // 2, y))
        y += g.height + 8
    shadow_text(img, (cx, y), gift, fit(d, gift, "bold", 40, LW), (255, 255, 255, 255), anchor="ma")
    y += 62
    amount = czk(meta.get("kc")) if meta.get("kc") else f"{tracker.fmt_int(meta.get('coins'))} coinů"
    shadow_text(img, (cx, y), amount, fit(d, amount, "anton", 92, LW), GOLD + (255,), anchor="ma", blur=8)
    y += 112
    sub = f"{tracker.fmt_int(meta.get('coins'))} coinů"
    if meta.get("stream_day"):
        sub += f" · {meta['stream_day']}"
    shadow_text(img, (cx, y), sub, fit(d, sub, "semi", 26, LW), (200, 205, 215, 255), anchor="ma")

    # ---- vpravo: nadpis týdne, odpočet, web
    R = CLIP_X + CLIP_W + 60
    RW = W - R - 60
    rx = R + RW // 2
    shadow_text(img, (rx, 110), "TOP DÁRKY", fit(d, "TOP DÁRKY", "anton", 120, RW), (255, 255, 255, 255), anchor="ma")
    shadow_text(img, (rx, 255), "TÝDNE", font("anton", 120), PINK + (255,), anchor="ma")
    shadow_text(img, (rx, 405), week, fit(d, week, "xbold", 40, RW), (255, 255, 255, 235), anchor="ma")
    shadow_text(img, (rx, 460), channel, fit(d, channel, "semi", 30, RW), (200, 205, 215, 255), anchor="ma")
    # odpočet: tečky N … 1, aktuální zvýrazněná
    n = total
    dot, gap = 34, 12
    row_w = n * dot + (n - 1) * gap
    x0, yy = rx - row_w // 2, 560
    for i in range(n):
        place = n - i
        x = x0 + i * (dot + gap)
        on = place == rank
        done = place > rank
        fill = (PINK + (255,)) if on else ((255, 255, 255, 200) if done else (255, 255, 255, 50))
        d.ellipse((x, yy, x + dot, yy + dot), fill=fill)
        f = font("xbold", 17)
        d.text((x + dot / 2, yy + dot / 2), str(place), font=f, anchor="mm",
               fill=(255, 255, 255, 255) if on else ((20, 20, 28, 255) if done else (255, 255, 255, 160)))
    shadow_text(img, (rx, H - 150), "Celý žebříček dárců", font("semi", 28), (200, 205, 215, 255), anchor="ma")
    shadow_text(img, (rx, H - 108), overlay.WATERMARK or "galeriehanby.netlify.app",
                fit(d, overlay.WATERMARK or "galeriehanby.netlify.app", "xbold", 38, RW), TEAL + (255,), anchor="ma")
    return img


def card(kind: str, week: str, channel: str, total: int, n1: dict | None = None, donor: dict | None = None) -> "Image":
    """Úvodní / závěrečná karta 1920×1080 (neprůhledná)."""
    from PIL import Image, ImageDraw, ImageFilter
    import overlay
    img = Image.new("RGBA", (W, H), (14, 14, 20, 255))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-400, -420, 900, 640), fill=GLOW_A + (255,))
    gd.ellipse((1100, 420, 2400, 1500), fill=GLOW_B + (255,))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(170)))
    d = ImageDraw.Draw(img)
    if kind == "intro":
        shadow_text(img, (W // 2, 150), channel.upper(), fit(d, channel.upper(), "xbold", 54, 1500),
                    (255, 255, 255, 230), anchor="ma")
        shadow_text(img, (W // 2, 250), f"TOP {total} DÁRKŮ", font("anton", 230), (255, 255, 255, 255), anchor="ma", blur=12)
        shadow_text(img, (W // 2, 530), "TÝDNE", font("anton", 170), PINK + (255,), anchor="ma", blur=12)
        shadow_text(img, (W // 2, 770), week, font("xbold", 64), GOLD + (255,), anchor="ma")
        shadow_text(img, (W // 2, 880), f"odpočet od {total}. místa · TikTok LIVE", font("semi", 36),
                    (210, 214, 224, 255), anchor="ma")
    else:
        shadow_text(img, (W // 2, 170), "HANBA VŠEM DÁRCŮM!", font("anton", 150),
                    (255, 255, 255, 255), anchor="ma", blur=12)
        if n1:
            line = f"Největší dar týdne: {overlay.clean(n1.get('who'), 26)} · {czk(n1.get('kc'))}"
            shadow_text(img, (W // 2, 400 if not donor else 405), line, fit(d, line, "xbold", 56, 1700), GOLD + (255,), anchor="ma")
        if donor:                                        # 26. 12.: největší dárce týdne (součet všech darů)
            line = f"Největší dárce týdne: {donor['who']} · {czk(donor['kc'])}"
            shadow_text(img, (W // 2, 485), line, fit(d, line, "xbold", 56, 1700), GOLD + (255,), anchor="ma")
        shadow_text(img, (W // 2, 560 if not donor else 600), "Celý žebříček dárců ze všech vysílání", font("semi", 40),
                    (210, 214, 224, 255), anchor="ma")
        web = overlay.WATERMARK or "galeriehanby.netlify.app"
        shadow_text(img, (W // 2, 620 if not donor else 655), web, font("anton", 110), TEAL + (255,), anchor="ma", blur=10)
        yt = overlay.YT_NAME or "@Galeriehanby"
        shadow_text(img, (W // 2, 840 if not donor else 875), f"Všechna vysílání na YouTube: {yt}", font("xbold", 46),
                    (255, 255, 255, 240), anchor="ma")
    return img


def thumbnail(frame: Path, week: str, total: int, n1: dict, out: Path) -> Path:
    """Miniatura 1280×720: vlevo TOP N DÁRKŮ TÝDNE + částka za 1. místo, vpravo snímek z klipu na 1. místě."""
    from PIL import Image, ImageDraw, ImageFilter, ImageOps
    TW, TH = 1280, 720
    src = Image.open(frame).convert("RGB")
    bg = ImageOps.fit(src, (TW, TH)).filter(ImageFilter.GaussianBlur(28))
    bg = Image.blend(bg, Image.new("RGB", (TW, TH), (14, 14, 20)), 0.45).convert("RGBA")
    ph = ImageOps.expand(ImageOps.fit(src, (330, 586)), border=8, fill=(255, 255, 255)).convert("RGBA")
    ph = ph.rotate(-4, expand=True, resample=Image.BICUBIC, fillcolor=(0, 0, 0, 0))
    px, py = TW - ph.width - 40, (TH - ph.height) // 2
    sh = Image.new("RGBA", (TW, TH), (0, 0, 0, 0))
    sh.paste((0, 0, 0, 190), (px - 10, py + 20, px + ph.width - 10, py + ph.height + 20), ph.getchannel("A"))
    bg.alpha_composite(sh.filter(ImageFilter.GaussianBlur(20)))
    bg.alpha_composite(ph, (px, py))
    d = ImageDraw.Draw(bg)
    shadow_text(bg, (60, 40), f"TOP {total}", font("anton", 210), (255, 255, 255, 255), blur=10, offset=(0, 6), alpha=220)
    shadow_text(bg, (60, 270), "DÁRKŮ TÝDNE", fit(d, "DÁRKŮ TÝDNE", "anton", 120, 780), PINK + (255,), blur=10,
                offset=(0, 6), alpha=220)
    shadow_text(bg, (64, 420), week, fit(d, week, "xbold", 48, 760), (255, 255, 255, 240), alpha=220)
    amount = f"až {czk(n1.get('kc'))}" if n1.get("kc") else ""
    if amount:
        shadow_text(bg, (60, 500), amount, fit(d, amount, "anton", 140, 790), GOLD + (255,), blur=10, offset=(0, 6),
                    alpha=230)
    bg.convert("RGB").save(out, quality=90)
    return out


# ---------------------------------------------------------------- video (ffmpeg)
def ffprobe_info(ffmpeg: str, video: Path) -> tuple[float, bool]:
    probe = shutil.which("ffprobe") or str(Path(ffmpeg).with_name("ffprobe"))
    r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json",
                        str(video)], capture_output=True, text=True)
    info = json.loads(r.stdout or "{}")
    dur = float((info.get("format") or {}).get("duration") or 0)
    audio = any(s.get("codec_type") == "audio" for s in info.get("streams") or [])
    return dur, audio


ENC = ["-c:v", "libx264", "-preset", os.getenv("WEEKLY_PRESET", "veryfast"), "-crf", "20", "-pix_fmt", "yuv420p",
       "-r", "30", "-bf", "0", "-g", "60",
       "-colorspace", "smpte170m", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
       "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]


def run(cmd: list[str]) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg: {(r.stderr or '')[-1200:]}")


def render_clip(ffmpeg: str, clip: Path, panel: Path, out: Path) -> float:
    dur, audio = ffprobe_info(ffmpeg, clip)
    fo = max(dur - 0.35, 0)
    vf = (f"[0:v]split[a][b];[a]scale=480:854,crop=480:270,boxblur=14:2,eq=brightness=-0.12:saturation=1.25,"
          f"scale={W}:{H},setsar=1[bg];[b]scale={CLIP_W}:{H},setsar=1[fg];[bg][fg]overlay={CLIP_X}:0[v1];"
          f"[v1][1:v]overlay=0:0:format=auto,fps=30,format=yuv420p,fade=t=in:st=0:d=0.3,fade=t=out:st={fo:.2f}:d=0.35[v]")
    af = f"aresample=48000,afade=t=in:st=0:d=0.25,afade=t=out:st={fo:.2f}:d=0.35"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(clip), "-loop", "1", "-i", str(panel)]
    if audio:
        cmd += ["-filter_complex", vf + f";[0:a]{af}[au]", "-map", "[v]", "-map", "[au]"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-filter_complex", vf, "-map", "[v]", "-map", "2:a"]
    run(cmd + ["-t", f"{dur:.3f}", *ENC, str(out)])
    return dur


def render_still(ffmpeg: str, png: Path, length: float, out: Path) -> None:
    vf = (f"scale={W}:{H},setsar=1,fps=30,format=yuv420p,fade=t=in:st=0:d=0.4,"
          f"fade=t=out:st={length - 0.45:.2f}:d=0.45")
    run([ffmpeg, "-v", "error", "-y", "-loop", "1", "-i", str(png), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
         "-vf", vf, "-map", "0:v", "-map", "1:a", "-t", f"{length:.2f}", *ENC, str(out)])


def concat(ffmpeg: str, parts: list[Path], out: Path) -> None:
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
         "-movflags", "+faststart", str(out)])


def anim_moment(ffmpeg: str, clip: Path, meta: dict) -> float:
    """Kdy je v klipu animace daru (starší Shorts nemají thumb_t): od chvíle daru se hledá snímek, který se nejvíc
    liší od obrazu těsně před darem (animace přes celé video) – ve středu klipu, mimo popisek nahoře a vodoznak dole."""
    lead = float(meta.get("clip_lead") or 12)
    a0, a1 = max(lead - 1.5, 0), lead + 9
    w, h, fps = 54, 64, 4
    r = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{a0:.2f}", "-t", f"{a1 - a0:.2f}", "-i", str(clip),
                        "-vf", f"fps={fps},crop=iw:ih*0.6:0:ih*0.2,scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                       capture_output=True)
    frames = [r.stdout[i:i + w * h] for i in range(0, len(r.stdout) - w * h + 1, w * h)]
    if len(frames) < 3:
        return lead + 1.5
    base = frames[0]
    best_i, best_d = 0, -1.0
    for i, f in enumerate(frames):
        t = a0 + i / fps
        if t < lead:
            continue
        d = sum(abs(x - y) for x, y in zip(f, base)) / len(f)
        if d > best_d:
            best_i, best_d = i, d
    return a0 + best_i / fps + 0.25


# ---------------------------------------------------------------- texty pro YouTube
def gift_line(meta: dict) -> str:
    import overlay
    g = (meta.get("gift") or "dar") + (f" ×{meta['count']}" if int(meta.get("count") or 1) > 1 else "")
    amount = czk(meta.get("kc")) if meta.get("kc") else f"{tracker.fmt_int(meta.get('coins'))} coinů"
    return f"{overlay.clean(meta.get('who'), 30)} – {g} ({amount})"


def description(picked: list[dict], starts: list[float], week: str, channel: str, link: str,
                mains: dict[str, str]) -> str:
    n = len(picked)
    lines = [f"Největší dary z TikTok LIVE {channel} za týden {week} – odpočet od {n}. místa po 1.", ""]
    lines.append("Kapitoly:")
    for i, (s, t) in enumerate(zip(picked, starts)):
        rank = n - i
        lines.append(f"{tracker.fmt_ts(0 if i == 0 else t)} {rank}. místo: {gift_line(s['meta'])}")
    full = [(s["meta"].get("stream_day"), mains.get(s["stem"])) for s in reversed(picked)]
    seen, refs = set(), []
    for day, vid in full:
        if vid and vid not in seen:
            seen.add(vid)
            refs.append(f"{day}: {youtube_api.watch_url(vid)}")
    if refs:
        lines += ["", "Celá vysílání:", *refs]
    if link:
        lines += ["", f"Celý žebříček dárců: {link}"]
    if tracker.yt_hashtags():
        lines += ["", tracker.yt_hashtags()]
    return tracker.yt_clean("\n".join(lines))[:4900]


# ---------------------------------------------------------------- hlavní běh
async def main() -> int:
    p = argparse.ArgumentParser(description="Týdenní kompilace TOP dárků z Shorts")
    p.add_argument("--remote", default=os.getenv("DRIVE_REMOTE") or "gdrive:Shopadel")
    p.add_argument("--week", default=os.getenv("WEEK") or "", help="libovolný den týdne (RRRR-MM-DD); výchozí minulý týden")
    p.add_argument("--top", type=int, default=int(os.getenv("WEEKLY_TOP") or 10))
    p.add_argument("--force", action="store_true", help="vyrobit i týden, který už nahraný je")
    p.add_argument("--dry", action="store_true", help="jen vyrobit (bez YouTube), video na Drive do _kompilace")
    p.add_argument("--work", type=Path, default=Path(os.getenv("RUNNER_TEMP") or "/tmp") / "weekly")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tracker.log = logging.getLogger("collector")
    tracker.TELEGRAM = tracker.Telegram.from_env()
    tg = tracker.TELEGRAM
    esc = tracker.tg_escape
    import overlay
    ffmpeg = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg nebyl nalezen")
    remote = a.remote.rstrip("/")
    mon, sun = week_range(a.week or None)
    week = fmt_range(mon, sun)
    channel = (os.getenv("WEEKLY_CHANNEL") or "Shopaholic Adel").strip()
    state = f"{remote}/_kompilace/{mon.isoformat()}.json"
    if not a.force and not a.dry and rclone_cat(state):
        log.info("Týden %s už je hotový (%s) – nic nedělám (--force vyrobí znovu)", week, state)
        return 0
    log.info("Týden %s (%s – %s)", week, mon, sun)

    shutil.rmtree(a.work, ignore_errors=True)
    a.work.mkdir(parents=True)
    jobs = Jobs(remote)
    shorts = week_shorts(rclone_json(f"{remote}/YouTube"), mon, sun)
    log.info("Shorts v týdnu: %s", len(shorts))
    picked = pick(remote, shorts, jobs, a.work, max(a.top, 1))
    if len(picked) < 3:
        log.info("Málo darů na kompilaci (%s) – nic se nedělá", len(picked))
        if tg:
            await tg.send(f"ℹ️ <b>Kompilace týdne {esc(week)}</b> se nevyrábí – Shorts s dary jsou jen {len(picked)} "
                          "(potřeba aspoň 3).")
        return 0
    for s in picked:
        s["meta"]["stream_day"] = f"{s['start'].day}. {s['start'].month}."
    n = len(picked)
    order = list(reversed(picked))                                 # odpočet: N. místo první, 1. místo poslední
    log.info("Vybráno: %s", "; ".join(f"{n - i}. {gift_line(s['meta'])}" for i, s in enumerate(order)))

    gifts = overlay.fetch_images("gifts", [s["meta"].get("gift_id") for s in picked])
    avatars = overlay.fetch_avatars([s["meta"].get("uid") for s in picked])
    clean = {f["Name"] for f in rclone_json(f"{remote}/_kompilace/klipy")}   # 14. 12.: Shorts bez našeho popisku
    log.info("Klipů bez popisku: %s z %s", sum(s["name"] in clean for s in picked), n)
    parts: list[Path] = []
    starts: list[float] = []
    clock = 0.0
    card("intro", week, channel, n).save(a.work / "intro.png")
    render_still(ffmpeg, a.work / "intro.png", INTRO, a.work / "p000.mp4")
    parts.append(a.work / "p000.mp4")
    clock += INTRO
    frame_n1 = None
    for i, s in enumerate(order, 1):
        rank = n - i + 1
        clip = a.work / "clips" / s["name"]
        clip.parent.mkdir(exist_ok=True)
        src = f"_kompilace/klipy/{s['name']}" if s["name"] in clean else f"YouTube/{s['name']}"   # bez popisku, je-li
        if rclone("copyto", f"{remote}/{src}", str(clip)).returncode != 0 or not clip.exists():
            raise SystemExit(f"{s['name']}: klip se nepodařilo stáhnout z Drivu")
        meta = s["meta"]
        panel = a.work / f"panel{i:02d}.png"
        clip_panel(rank, n, meta, week, channel, gifts.get(str(meta.get("gift_id") or "")),
                   avatars.get(str(meta.get("uid") or ""))).save(panel)
        out = a.work / f"p{i:03d}.mp4"
        log.info("%s. místo: %s", rank, gift_line(meta))
        starts.append(clock)
        clock += render_clip(ffmpeg, clip, panel, out)
        parts.append(out)
        if rank == 1:                                              # snímek pro miniaturu: animace daru
            frame_n1 = a.work / "frame1.png"
            t = float(meta["thumb_t"]) if meta.get("thumb_t") else anim_moment(ffmpeg, clip, meta)
            for tt in (t, ffprobe_info(ffmpeg, clip)[0] / 2):
                subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{tt:.2f}", "-i", str(clip), "-frames:v", "1",
                                str(frame_n1)], capture_output=True)
                if frame_n1.exists():
                    break
        clip.unlink(missing_ok=True)
    if len(parts) < 4:
        raise SystemExit("Klipy se nepodařilo stáhnout / vyrobit")
    donor = top_donor(str(picked[0]["meta"].get("streamer") or os.getenv("WEEKLY_STREAMER") or "a_d_e_ll_o_ff_i_c_i_a_l_"), mon, sun)
    log.info("Největší dárce týdne: %s", f"{donor['who']} – {donor['coins']} coinů ({donor['kc']} Kč)" if donor else "–")
    card("outro", week, channel, n, picked[0]["meta"], donor).save(a.work / "outro.png")
    render_still(ffmpeg, a.work / "outro.png", OUTRO, a.work / "p999.mp4")
    parts.append(a.work / "p999.mp4")
    final = a.work / f"top_darky_tydne_{mon.isoformat()}.mp4"
    concat(ffmpeg, parts, final)
    log.info("Kompilace hotová: %s (%.1f min, %.0f MB)", final.name, (clock + OUTRO) / 60, final.stat().st_size / 1e6)

    thumb = None
    if frame_n1 and frame_n1.exists():
        thumb = thumbnail(frame_n1, week, n, picked[0]["meta"], a.work / "miniatura.jpg")
    title = tracker.yt_clean(f"TOP {n} dárků týdne {week} 🎁 {channel} – TikTok LIVE")[:100]
    mains = {s["stem"]: jobs.main_video(s["stem"]) for s in picked}
    desc = description(order, starts, week, channel, os.getenv("YOUTUBE_LINK") or "https://galeriehanby.netlify.app",
                       {k: v for k, v in mains.items() if v})

    if a.dry:
        dest = f"{remote}/_kompilace/{final.name}"
        rclone("copyto", str(final), dest)
        if thumb:
            rclone("copyto", str(thumb), f"{remote}/_kompilace/{final.stem}.jpg")
        log.info("--dry: video na Drivu %s\nNÁZEV: %s\n%s", dest, title, desc)
        if tg:
            if thumb:
                await tg.send_photos([(thumb.name, thumb.read_bytes())], f"🎬 <b>Kompilace týdne (zkouška)</b> · {esc(week)}")
            await tg.send(f"🎬 <b>Kompilace týdne {esc(week)} – zkouška</b>, nenahráno na YouTube\n"
                          f"📁 <code>{esc(dest)}</code>\n\nNázev:\n<code>{esc(title)}</code>")
        return 0

    privacy = youtube_api.privacy_from_env(os.getenv("WEEKLY_PRIVACY") or "unlisted") or "unlisted"
    yt = youtube_api.YouTube.from_env()
    if yt is None:
        raise SystemExit("Chybí YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN")
    res = await yt.upload(final, title, desc, privacy)
    vid = res["id"]
    log.info("Nahráno: %s (%s)", vid, res.get("privacy"))
    notes = []
    if thumb:
        try:
            await yt.set_thumbnail(vid, thumb.read_bytes())
        except Exception as ex:
            notes.append(f"⚠️ Miniatura se nenastavila: {esc(str(ex)[:300])}")
    playlist = (os.getenv("WEEKLY_PLAYLIST") or "").strip()
    if playlist:
        try:
            await yt.add_to_playlist(vid, playlist)
            notes.append(f"📂 Zařazeno do playlistu „{esc(playlist)}“.")
        except Exception as ex:
            notes.append(f"⚠️ Do playlistu se nezařadilo: {esc(str(ex)[:300])}")
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "state.json"
        f.write_text(json.dumps({"video": vid, "title": title, "week": week,
                                 "clips": [s["name"] for s in order]}, ensure_ascii=False, indent=1), encoding="utf-8")
        rclone("copyto", str(f), state)
    if tg:
        got = res.get("privacy") or privacy
        if thumb:
            await tg.send_photos([(thumb.name, thumb.read_bytes())], f"🖼 Miniatura kompilace · {esc(week)}")
        text = (f"🎬 <b>Kompilace týdne nahrána</b> ({youtube_api.PRIVACY_CZ.get(got, got)})\n"
                f"<a href=\"{youtube_api.watch_url(vid)}\">{esc(title)}</a>\n"
                f"Zkontroluj v <a href=\"{youtube_api.studio_url(vid)}\">YouTube Studiu</a>."
                + ("\n" + "\n".join(notes) if notes else ""))
        await tg.send(text, markup=youtube_api.publish_buttons(vid, short=True) if got != "public" else None)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
