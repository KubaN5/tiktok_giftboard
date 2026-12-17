"""Kandidáti na miniaturu YouTube (3. 12. 2026).

Z hotového videa s overlayem vytáhne snímky z nejlepších momentů vysílání a do každého vepíše velkou zlatou
částku vysílání v Kč (dole uprostřed, jako miniatura, kterou Jakub vybral) a kolem rámeček se štítkem ● LIVE
(varianta D). Snímek se jinak nemění – žádný ořez,
přiblížení ani ztmavení.

Momenty zapisuje overlay.py do <video>.thumbs.json (čas ve videu s overlayem):
  gift   – velký dar (snímek ve chvíli, kdy je oznámení uprostřed celé vidět), score = coinů
  record – nový rekord vysílání
  win    – výhra duelu (nápis WIN)
Výběr (nejvýš COUNT, výchozí 4): 3 největší dary (od sebe aspoň 20 s), pak rekord / výhra duelu, zbytek
doplní další dary a nakonec rovnoměrně rozložené snímky (vysílání bez velkých darů má kandidáty taky).

Ručně (třeba na starší video):  python thumbs.py video_overlay.mp4 --kc 179 [--out složka]
"""
from __future__ import annotations

import argparse
import io
import json
import re
import os
import subprocess
import sys
import unicodedata
from pathlib import Path

import xmas

from PIL import Image, ImageDraw, ImageFilter, ImageFont

COUNT = 4
MIN_GAP = 20.0                     # s – dva kandidáti nesmí být skoro stejný záběr
MAX_BYTES = 1_900_000              # YouTube bere miniatury do 2 MB
FONT = Path(__file__).resolve().with_name("fonts") / "Anton-Regular.ttf"
BADGE_FONT = Path(__file__).resolve().with_name("fonts") / "ArchivoBlack-Regular.ttf"
NAME_FONT = Path(__file__).resolve().with_name("fonts") / "Poppins-Bold.ttf"
# karta TOP 3 (Jakubova volba 3. 12.: tmavě modrá, zlatý okraj, natočená, vlevo přes žebříček, částky jen v Kč)
CARD_BG, CARD_BORDER, CARD_HEAD, CARD_NAME = ((34, 38, 72), (14, 16, 34)), (255, 200, 40), (255, 214, 64), (255, 255, 255)
MEDALS = [((255, 214, 64), (196, 140, 0)), ((226, 231, 240), (150, 160, 175)), ((240, 170, 110), (170, 95, 40))]
AVATAR_COLORS = [(66, 133, 244), (219, 68, 55), (15, 157, 88), (171, 71, 188), (230, 160, 0), (236, 64, 122)]  # 3. 12.: tyrkysová → růžová (s modrou splývala), oranžová → jantarová (s červenou splývala)
CARD_W, CARD_X, CARD_Y, CARD_ANGLE = 0.28, 272, 340, 6     # šířka (podíl šířky snímku), střed (měřítko výšky 991), °
FRAME_BG, FRAME_RED = (18, 18, 24), (254, 44, 85)
GOLD_TOP, GOLD_BOTTOM = (255, 241, 150), (255, 170, 20)
# rozměry odladěné na snímku 1792×991 (Jakubova volba 3. 12.), pro jiné rozlišení se škálují podle výšky
REF_H, FONT_PX, STROKE, CENTER_Y = 991, 215, 12, 838


def kc_text(coins: int, czk_per_coin: float) -> str:
    return f"{round(coins * czk_per_coin):,} Kč".replace(",", " ")


def pick(moments: list[dict], duration: float | None, count: int = COUNT,
         span: tuple[float, float] | None = None) -> list[dict]:
    """Vybere nejvýš `count` momentů (viz popis modulu); vrací je v pořadí podle toho, jak jsou dobré.
    span = úsek se záznamem vysílání (bez úvodního titulku a závěrečné karty) – jen v něm se doplňuje rovnoměrně."""
    end = duration or max((float(m["t"]) for m in moments), default=0.0) + 5.0
    s0, s1 = span if span else (0.0, end)
    s0, s1 = max(float(s0), 0.0), min(float(s1), end)
    usable = [m for m in moments if 1.0 <= float(m["t"]) <= end - 1.0]
    chosen: list[dict] = []

    def take(m: dict) -> bool:
        if len(chosen) >= count or any(abs(float(m["t"]) - float(c["t"])) < MIN_GAP for c in chosen):
            return False
        chosen.append(m)
        return True

    # 16. 12.: efekty na obličeji jsou v obraze jen krátce (a při sekání streamu někdy vůbec) → mají menší váhu než
    # animace darů, které kreslí overlay sám (ty jsou na snímku vždycky)
    gifts = sorted((m for m in usable if m["kind"] == "gift"),
                   key=lambda m: -int(m.get("score") or 0) * (0.6 if m.get("face") else 1.0))
    taken = 0
    for m in gifts:                                    # 3 největší dary
        if taken >= max(count - 1, 1):
            break
        taken += take(m)
    for kind in ("record", "win"):                     # rekord, výhra duelu
        for m in sorted((m for m in usable if m["kind"] == kind), key=lambda m: -int(m.get("score") or 0)):
            if take(m):
                break
    for m in gifts:                                    # další dary
        take(m)
    for frac in (0.5, 0.25, 0.75, 0.9, 0.1, 0.375, 0.625):   # rovnoměrně (když dárků není dost)
        if len(chosen) >= count or s1 - s0 < 10:
            break
        take({"t": round(s0 + (s1 - s0) * frac, 2), "kind": "even", "score": 0})
    return chosen


def _adela_box(frame: Image.Image) -> tuple[int, int, int, int]:
    """Oblast obrazu Adél: nalezené video, u duelu (okno širší než vysoké) jeho levá polovina."""
    found = find_video(frame)
    if not found:
        return (0, 0, frame.width, frame.height)
    x, y, w, h = found
    if w > h:
        w //= 2
    return (x, y, x + w, y + h)


def grab_best(ffmpeg: str, video: Path, m: dict) -> Image.Image | None:
    """16. 12.: efekt na obličeji hraje v obraze jen krátce a naskočí s různým zpožděním → z okna m["win"] (vůči t)
    vybere snímek, kde se obraz Adél nejvíc liší od stavu před darem (m["ref"]) – barevný efekt přes obličej."""
    t = float(m["t"])
    ref = grab(ffmpeg, video, max(0.0, t + float(m.get("ref", -4.0))))
    if ref is None:
        return grab(ffmpeg, video, t)
    box = _adela_box(ref)
    small = (96, 128)
    base = ref.crop(box).convert("RGB").resize(small)
    best, best_d = None, -1.0
    a, b = (float(v) for v in m["win"])
    k = 0.0
    while a + k <= b + 1e-6:
        fr = grab(ffmpeg, video, max(0.0, t + a + k))
        k += 0.5
        if fr is None:
            continue
        cur = fr.crop(box).convert("RGB").resize(small)
        d = sum(abs(p - q) for p, q in zip(cur.tobytes(), base.tobytes())) / (small[0] * small[1] * 3)
        if d > best_d:
            best, best_d = fr, d
    return best or grab(ffmpeg, video, t)


def grab(ffmpeg: str, video: Path, t: float) -> Image.Image | None:
    """Jeden snímek videa v čase t (rychlé hledání před -i, pak přesně)."""
    pre = max(t - 5.0, 0.0)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{pre:.3f}", "-i", str(video),
           "-ss", f"{t - pre:.3f}", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    return Image.open(io.BytesIO(r.stdout)).convert("RGBA")


def _gradient(w: int, h: int, top: tuple, bottom: tuple) -> Image.Image:
    col = Image.new("RGB", (1, max(h, 1)))
    for y in range(h):
        k = y / max(h - 1, 1)
        col.putpixel((0, y), tuple(round(top[i] + (bottom[i] - top[i]) * k) for i in range(3)))
    return col.resize((w, max(h, 1)))


def _amount_layer(text: str, size: int, stroke: int) -> Image.Image:
    """Zlatý text s přechodem, černým obrysem a měkkým stínem (RGBA)."""
    font = ImageFont.truetype(str(FONT), size)
    pad = round(size * 0.28)
    l, t, r, b = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), text, font=font, stroke_width=stroke)
    tw, th = r - l, b - t
    w, h = tw + 2 * pad, th + 2 * pad
    o = (pad - l, pad - t)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sh = Image.new("L", (w, h), 0)
    off = round(size * 0.05)
    ImageDraw.Draw(sh).text((o[0] + off, o[1] + off), text, font=font, fill=255, stroke_width=stroke, stroke_fill=255)
    layer.paste(Image.new("RGBA", (w, h), (0, 0, 0, 190)), (0, 0), sh.filter(ImageFilter.GaussianBlur(off)))
    ol = Image.new("L", (w, h), 0)
    ImageDraw.Draw(ol).text(o, text, font=font, fill=255, stroke_width=stroke, stroke_fill=255)
    layer.paste(Image.new("RGBA", (w, h), (0, 0, 0, 255)), (0, 0), ol)
    fm = Image.new("L", (w, h), 0)
    ImageDraw.Draw(fm).text(o, text, font=font, fill=255)
    fill = Image.new("RGB", (w, h), GOLD_BOTTOM)
    fill.paste(Image.new("RGB", (w, pad), GOLD_TOP), (0, 0))
    fill.paste(_gradient(w, th, GOLD_TOP, GOLD_BOTTOM), (0, pad))
    if XMAS and XMAS_AMOUNT == "candy":                  # lízátko: červeno-bílé šikmé pruhy
        fill = Image.new("RGB", (w, h), (214, 28, 44))
        dd = ImageDraw.Draw(fill)
        st = max(6, round(size * 0.09))
        for x in range(-h, w + h, st * 2):
            dd.polygon([(x, h), (x + st, h), (x + st + h, 0), (x + h, 0)], fill=(255, 250, 245))
    elif XMAS and XMAS_AMOUNT == "red":
        fill = _gradient(w, h, (255, 90, 90), (176, 12, 28))
    if HELL:                                             # žhavý kov: bílo-žlutá nahoře → oranžová → rudá dole
        fill = Image.new("RGB", (w, h), (170, 14, 6))
        fill.paste(_gradient(w, pad + th // 2, (255, 246, 170), (255, 150, 20)), (0, 0))
        fill.paste(_gradient(w, th - th // 2, (255, 150, 20), (190, 22, 8)), (0, pad + th // 2))
        glow = Image.new("L", (w, h), 0)               # oranžová zář kolem obrysu
        ImageDraw.Draw(glow).text(o, text, font=font, fill=255, stroke_width=stroke * 3, stroke_fill=255)
        glow = glow.filter(ImageFilter.GaussianBlur(stroke * 2.2))
        under = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        under.paste(Image.new("RGBA", (w, h), (255, 90, 0, 255)), (0, 0), glow.point(lambda v: min(255, v * 1.3)))
        layer = Image.alpha_composite(under, layer)
    layer.paste(fill.convert("RGBA"), (0, 0), fm)
    if XMAS:
        layer = _snow_on_text(layer, fm, size)
    return layer


XMAS_AMOUNT = os.getenv("THUMB_XMAS_AMOUNT", "gold")
HELL = os.getenv("THUMB_STYLE", "") == "peklo"     # 17. 12.: „Zpět v pekle!“ – ohnivý nápis, plameny dole, rudý rámeček   # vánoční částka: gold / candy / red (vždy se sněhem)


def _snow_on_text(layer: Image.Image, fm: Image.Image, size: int) -> Image.Image:
    """Sníh na horních hranách písmen: pro každý sloupec první pixel písma shora → bílá zvlněná čepice s kapkami."""
    import random
    try:
        w, h = fm.size
        px = fm.load()
        rnd = random.Random(3)
        th = max(4, round(size * 0.075))
        snow = Image.new("L", (w, h), 0)
        sd = ImageDraw.Draw(snow)
        tops = []
        for x in range(w):
            y = next((y for y in range(h) if px[x, y] > 128), None)
            tops.append(y)
        ys = [y for y in tops if y is not None]
        if ys:                                           # jen horní hrany (ne boky „4“, střed „K“, spodek „č“)
            lim = min(ys) + (max(ys) - min(ys)) * 0.25 + th
            tops = [y if y is not None and y <= lim else None for y in tops]
        wob = 0.0
        for x, y in enumerate(tops):
            if y is None:
                continue
            wob = max(-0.35, min(0.35, wob + rnd.uniform(-0.08, 0.08)))
            t = th * (1 + wob)
            sd.line([x, y - t * 0.55, x, y + t * 0.6], fill=255, width=1)
        for x in range(0, w, max(3, round(th * 1.6))):    # kapky/hroudy
            y = tops[x] if x < len(tops) else None
            if y is None:
                continue
            r = th * rnd.uniform(0.45, 0.8)
            sd.ellipse([x - r, y - r * 0.6, x + r, y + r * rnd.uniform(0.9, 1.6)], fill=255)
        snow = Image.composite(snow, Image.new("L", (w, h), 0), fm.filter(ImageFilter.MaxFilter(max(3, (th // 2) * 2 + 1))))
        snow = snow.filter(ImageFilter.GaussianBlur(0.6))
        out = layer.copy()
        shade = Image.new("RGBA", (w, h), (150, 175, 205, 255))   # jemný modrý stín pod sněhem
        out.paste(shade, (0, round(th * 0.18)), snow.point(lambda v: v * 0.7))
        out.paste(Image.new("RGBA", (w, h), (255, 255, 255, 255)), (0, 0), snow)
        return out
    except Exception as ex:
        print(f"Sníh na částce nejde ({type(ex).__name__}: {ex})")
        return layer


def hell_scene(img: Image.Image, seed: int = 7) -> Image.Image:
    """17. 12.: peklo – rudý nádech do krajů, žár a plameny podél spodního okraje, jiskry (obraz uprostřed zůstává)."""
    import math
    import random
    rnd = random.Random(seed)
    out = img.convert("RGBA")
    w, h = out.size
    vig = Image.new("L", (w, h), 0)                      # rudá vinětace – kraje a spodek do ruda
    ImageDraw.Draw(vig).ellipse([w * 0.12, -h * 0.25, w * 0.88, h * 0.95], fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(h * 0.16)).point(lambda v: round((255 - v) * 0.8))
    out.paste(Image.new("RGBA", (w, h), (110, 4, 0, 255)), (0, 0), vig)
    heat = Image.new("L", (w, h), 0)                     # žár u spodního okraje
    ImageDraw.Draw(heat).rectangle([0, h * 0.8, w, h], fill=200)
    out.paste(Image.new("RGBA", (w, h), (255, 70, 0, 255)), (0, 0), heat.filter(ImageFilter.GaussianBlur(h * 0.07)))
    fh = h * 0.36
    for col, hk, blur in (((170, 12, 0), 1.0, 0.010), ((255, 84, 0), 0.75, 0.008),
                          ((255, 175, 30), 0.5, 0.007), ((255, 240, 170), 0.25, 0.006)):
        m = Image.new("L", (w, h), 0)
        d = ImageDraw.Draw(m)
        x = -w * 0.02
        while x < w * 1.02:
            bw = w * rnd.uniform(0.035, 0.08)
            ht = fh * hk * rnd.uniform(0.5, 1.0)
            lean = rnd.uniform(-0.5, 0.5)
            pts = []                                     # jazyk plamene: zaoblený spodek, zvlněné boky, špička
            for i in range(25):
                u = i / 24
                yy = h - ht * u
                half = bw / 2 * math.sin(math.pi * (1 - u) ** 0.8 * 0.5 + 0.0) * (1 - u) ** 0.35
                cx = x + bw / 2 + lean * bw * u ** 1.6 + math.sin(u * 7 + x) * bw * 0.06
                pts.append((cx - half, yy))
            pts += [(2 * (x + bw / 2 + lean * bw * (i / 24) ** 1.6 + math.sin((i / 24) * 7 + x) * bw * 0.06) - px, py)
                    for i, (px, py) in reversed(list(enumerate(pts)))]
            d.polygon(pts, fill=255)
            x += bw * rnd.uniform(0.4, 0.75)
        m = m.filter(ImageFilter.GaussianBlur(h * blur))
        out.paste(Image.new("RGBA", (w, h), col + (255,)), (0, 0), m)
    d = ImageDraw.Draw(out)                              # jiskry
    for _ in range(90):
        x, y = rnd.uniform(0, w), h - rnd.uniform(fh * 0.5, h * 0.8)
        r = rnd.uniform(1.2, 3.5) * h / 1000
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, rnd.randint(150, 230), 60, rnd.randint(150, 255)))
    return out


def draw_amount(frame: Image.Image, text: str) -> Image.Image:
    """Velká zlatá částka dole uprostřed; zbytek snímku beze změny."""
    w, h = frame.size
    if HELL:
        frame = hell_scene(frame)
    k = h / REF_H
    layer = _amount_layer(text, max(round(FONT_PX * k), 20), max(round(STROKE * k), 2))
    if layer.width > w * 0.9:                          # dlouhá částka na úzkém snímku – zmenšit
        s = w * 0.9 / layer.width
        layer = layer.resize((round(layer.width * s), round(layer.height * s)), Image.LANCZOS)
    out = frame.copy()
    y = round(CENTER_Y * k - layer.height / 2)
    y = min(y, h - layer.height + round(layer.height * 0.12))   # spodek stínu smí přesahovat, text ne
    out.alpha_composite(layer, (round((w - layer.width) / 2), y))
    return out


def _circle(img: Image.Image, size: int) -> Image.Image:
    img = img.convert("RGBA").resize((size, size), Image.LANCZOS)
    m = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(m).ellipse([0, 0, size * 4 - 1, size * 4 - 1], fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), m.resize((size, size), Image.LANCZOS))
    return out


def _fit(d: ImageDraw.ImageDraw, text: str, path: Path, size: int, max_w: float) -> ImageFont.FreeTypeFont:
    while size > 10:
        f = ImageFont.truetype(str(path), size)
        if d.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return ImageFont.truetype(str(path), size)


def initial(name: str) -> str:
    """Písmeno do kolečka: první písmeno / číslice jména („_llu.cy_“ → L, ne „_“)."""
    m = re.search(r"[^\W_]", str(name or ""))
    return (m.group(0) if m else "?").upper()


def card_colors(names: list[str]) -> list[tuple]:
    """Barvy koleček v jedné kartě: podle jména (stejný divák = stejná barva), ale v kartě se neopakují
    (dvě modrá kolečka pod sebou nevypadají dobře – Jakub 3. 12.)."""
    used: list[int] = []
    for name in names:
        i = sum(map(ord, str(name or "?"))) % len(AVATAR_COLORS)
        while i in used and len(used) < len(AVATAR_COLORS):
            i = (i + 1) % len(AVATAR_COLORS)
        used.append(i)
    return [AVATAR_COLORS[i] for i in used]


XMAS = False                       # 9. 12.: vánoční miniatury (xmas.py) – nastaví make() podle dne vysílání


def top3_card(top: list[dict], width: int, height: int | None = None) -> Image.Image:
    """Karta „TOP 3 DÁRCI“: medaile, profilovka (nebo kolečko s iniciálou), jméno a částka v Kč.
    top = [{"who", "czk", "img" (PIL | None)}] – nejvýš 3. height = výška karty (řádky se rozprostřou)."""
    top = top[:3]
    pad, head_h, row_h = round(width * 0.05), round(width * 0.17), round(width * 0.2)
    h = pad + head_h + len(top) * row_h + pad // 2
    gap = 0
    if height and height > h and top:                    # vyšší karta → mezery mezi řádky, řádky stejné
        gap = (height - h) // (len(top) + 1)
        h = height
    card = Image.new("RGBA", (width, h), (0, 0, 0, 0))
    r = round(width * 0.06)
    m = Image.new("L", (width, h), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, width - 1, h - 1], radius=r, fill=255)
    card.paste(_gradient(width, h, *CARD_BG).convert("RGBA"), (0, 0), m)
    d = ImageDraw.Draw(card)
    bw = max(4, round(width * 0.014))
    d.rounded_rectangle([bw // 2, bw // 2, width - 1 - bw // 2, h - 1 - bw // 2], radius=r, outline=CARD_BORDER, width=bw)
    d.text((width // 2, pad + head_h // 2), f"TOP {len(top)} DÁRCI" if len(top) > 1 else "TOP DÁRCE",
           font=ImageFont.truetype(str(FONT), round(head_h * 0.78)), fill=CARD_HEAD, anchor="mm")
    av, medal = round(row_h * 0.72), round(row_h * 0.42)
    f_czk = ImageFont.truetype(str(FONT), round(row_h * 0.5))
    colors = card_colors([str(r.get("who") or "?") for r in top])
    hat_at = None
    for i, row in enumerate(top):
        cy = pad + head_h + gap + (row_h + gap) * i + row_h // 2
        x = pad
        mm = Image.new("L", (medal, medal), 0)
        ImageDraw.Draw(mm).ellipse([0, 0, medal - 1, medal - 1], fill=255)
        card.paste(_gradient(medal, medal, *MEDALS[i]).convert("RGBA"), (x, cy - medal // 2), mm)
        d.text((x + medal // 2, cy), str(i + 1), font=ImageFont.truetype(str(FONT), round(medal * 0.72)),
               fill=(40, 25, 0), anchor="mm")
        x += medal + round(width * 0.025)
        ring = Image.new("RGBA", (av + 6, av + 6), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse([0, 0, av + 5, av + 5], fill=MEDALS[i][0])
        card.alpha_composite(ring, (x - 3, cy - av // 2 - 3))
        if i == 0:
            hat_at = (x + av // 2, cy - av // 2, av)
        if row.get("img") is not None:
            card.alpha_composite(_circle(row["img"], av), (x, cy - av // 2))
        else:                                            # bez fotky: barevné kolečko s iniciálou (jako v overlayi)
            d.ellipse([x, cy - av // 2, x + av - 1, cy + av // 2], fill=colors[i])
            d.text((x + av // 2, cy), initial(row.get("who")),
                   font=ImageFont.truetype(str(NAME_FONT), round(av * 0.45)), fill="white", anchor="mm")
        x += av + round(width * 0.03)
        czk = f"{int(row.get('czk') or 0):,} Kč".replace(",", " ")
        right = width - pad
        d.text((right, cy), czk, font=f_czk, fill=CARD_HEAD, anchor="rm")
        name = str(row.get("who") or "")
        fn = _fit(d, name, NAME_FONT, round(row_h * 0.3), right - d.textlength(czk, font=f_czk) - x - round(width * 0.06))
        d.text((x, cy), name, font=fn, fill=CARD_NAME, anchor="lm")
    if XMAS:
        card = xmas_card(card, hat_at)
    return card


def xmas_card(card: Image.Image, hat_at: tuple | None) -> Image.Image:
    """Vánoční karta: sněhová čepice přes horní hranu a čepice Santy na 1. místě (okraj nahoře na přesah sněhu)."""
    try:
        w, h = card.size
        m = round(w * 0.05)
        out = Image.new("RGBA", (w, h + m), (0, 0, 0, 0))
        out.alpha_composite(card, (0, m))
        c = xmas.Canvas(w, m + round(w * 0.06), seed=4)
        c.snow_cap(round(w * 0.04), w - round(w * 0.04), m + 3, max(6, round(w * 0.035)))
        out.alpha_composite(c.image(shadow=0.25), (0, 0))
        if hat_at:
            cx, top, av = hat_at
            hat = xmas.santa_hat(av)
            out.alpha_composite(hat, (round(cx - xmas.HAT_DX * av), max(0, round(top + m - xmas.HAT_DY * av))))
        return out
    except Exception as ex:
        print(f"Vánoční karta nejde ({type(ex).__name__}: {ex})")
        return card


# karta „ZTLUMENO“ (3. 12.): zrcadlo karty TOP 3 – vpravo přes panel komentářů, natočená na druhou stranu
MUTE_BG, MUTE_BORDER, MUTE_HEAD = ((62, 20, 32), (24, 8, 14)), (224, 58, 74), (255, 255, 255)
MUTE_TEXT, MUTE_ROWS = (205, 190, 196), 5
BLUR_BG = True                     # 3. 12.: pozadí kolem videa (žebříček, komentáře) rozmazané
PHOTOS = False                     # 3. 12.: na miniatuře barevná kolečka s iniciálou místo profilovek (Jakubova volba –
                                   # v malé miniatuře čitelnější, jednotné, a ztlumení nejsou vidět s obličejem)


def _plain(text: str) -> str:
    """Bez emoji a ozdobných písem (Poppins je nemá): 𝓐𝓶𝓲𝓲 → Amii, 🙄 pryč."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = "".join(ch for ch in t if ord(ch) < 0x2000 or 0x2010 <= ord(ch) <= 0x2027)
    return " ".join(t.split())


def pick_muted(muted: list[dict], n: int = MUTE_ROWS) -> list[dict]:
    """Nejvýš n ztlumených s nejvýmluvnějším komentářem (delší text, ale ne román), v pořadí podle času."""
    rows = [{**m, "who": _plain(m.get("who")) or "?", "text": re.sub(r"\[[a-z_]+\]", "", _plain(m.get("text"))).strip()}
            for m in muted]                              # [rockyserious] = kód emoji TikToku pryč
    rows = [m for m in rows if re.search(r"\w", m["who"])] or rows   # bez jména (jen „?“) radši ne
    rows = [m for m in rows if len(m["text"]) >= 3] or rows

    def spam(text: str) -> bool:                         # „Hus Hus Hus Hus…“ – pořád stejné slovo není výmluvné
        words = text.lower().split()
        return len(words) >= 4 and len(set(words)) / len(words) < 0.5
    rows = [m for m in rows if not spam(m["text"])] or rows
    latest: dict[str, dict] = {}                         # jeden divák jen jednou (díly vysílání se můžou překrývat)
    for m in sorted(rows, key=lambda m: float(m.get("t") or 0)):
        latest[m["who"].lower()] = m
    # stejný text od více lidí jen jednou (kopírované komentáře: „…galaxy“, „…galaxy!“, „…galaxyl“)
    from difflib import SequenceMatcher
    norm = lambda t: re.sub(r"[\W_]+", "", t.lower())
    kept: list[dict] = []
    for m in latest.values():
        t = norm(m["text"])
        if not any(SequenceMatcher(None, t, norm(k["text"])).ratio() > 0.85 for k in kept):
            kept.append(m)
    rows = kept
    best = sorted(rows, key=lambda m: -min(len(m["text"]), 48))[:n]
    return sorted(best, key=lambda m: float(m.get("t") or 0))


def _wrap(d: ImageDraw.ImageDraw, text: str, font, max_w: float, lines: int = 2) -> list[str]:
    out, cur = [], ""
    for word in text.split():
        nxt = f"{cur} {word}".strip()
        if d.textlength(nxt, font=font) <= max_w or not cur:
            cur = nxt
            continue
        out.append(cur)
        cur = word
        if len(out) == lines:
            break
    if cur and len(out) < lines:
        out.append(cur)
    if out and (len(out) == lines and " ".join(out) != text):
        while out[-1] and d.textlength(out[-1] + "…", font=font) > max_w:
            out[-1] = out[-1][:-1]
        out[-1] = out[-1].rstrip() + "…"
    return out


def muted_card(muted: list[dict], width: int, height: int | None = None) -> Image.Image:
    """Karta „ZTLUMENO“: profilovka, jméno a přeškrtnutý poslední komentář ztlumeného diváka.
    height = výška karty: vejde se tolik řádků, kolik se vejde, zbylé místo se rozdělí mezi ně."""
    pad, head_h = round(width * 0.05), round(width * 0.17)
    av = round(width * 0.13)
    f_name = ImageFont.truetype(str(NAME_FONT), round(width * 0.052))
    f_text = ImageFont.truetype(str(NAME_FONT), round(width * 0.048))
    tx = pad + av + round(width * 0.035)
    max_w = width - pad - tx
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    blocks = []
    for m in muted:
        lines = _wrap(probe, f"„{m['text']}“" if m["text"] else "[nálepka]", f_text, max_w)
        nh, lh = round(width * 0.068), round(width * 0.062)
        blocks.append((m, lines, max(av, nh + lh * len(lines)) + round(width * 0.045), nh, lh))
    gap = 0
    if height:
        room = height - pad - head_h - pad // 2
        while len(blocks) > 1 and sum(b[2] for b in blocks) > room:      # nevejde se → pryč nejkratší komentář
            blocks.remove(min(blocks, key=lambda b: (len(b[0]["text"]), -float(b[0].get("t") or 0))))  # pryč nejkratší
        gap = max(0, room - sum(b[2] for b in blocks)) // (len(blocks) + 1)
    h = height or pad + head_h + sum(b[2] for b in blocks) + pad // 2
    card = Image.new("RGBA", (width, h), (0, 0, 0, 0))
    r = round(width * 0.06)
    mk = Image.new("L", (width, h), 0)
    ImageDraw.Draw(mk).rounded_rectangle([0, 0, width - 1, h - 1], radius=r, fill=255)
    card.paste(_gradient(width, h, *MUTE_BG).convert("RGBA"), (0, 0), mk)
    d = ImageDraw.Draw(card)
    bw = max(4, round(width * 0.014))
    d.rounded_rectangle([bw // 2, bw // 2, width - 1 - bw // 2, h - 1 - bw // 2], radius=r, outline=MUTE_BORDER, width=bw)
    # hlavička: přeškrtnutý reproduktor + ZTLUMENO · N
    f_head = ImageFont.truetype(str(FONT), round(head_h * 0.78))
    label = "ZTLUMENO"                                   # bez počtu – karta ukazuje jen výběr (Jakub 3. 12.)
    ic = round(head_h * 0.55)
    lw = d.textlength(label, font=f_head)
    x0 = round((width - lw - ic * 1.3) / 2)
    cy = pad + head_h // 2
    s = ic / 10
    d.polygon([(x0, cy - 2 * s), (x0 + 3 * s, cy - 2 * s), (x0 + 6.5 * s, cy - 5 * s), (x0 + 6.5 * s, cy + 5 * s),
               (x0 + 3 * s, cy + 2 * s), (x0, cy + 2 * s)], fill=MUTE_BORDER)
    lwid = max(2, round(s * 1.1))
    d.line([(x0 + 8 * s, cy - 2.5 * s), (x0 + 11 * s, cy + 2.5 * s)], fill=MUTE_BORDER, width=lwid)
    d.line([(x0 + 11 * s, cy - 2.5 * s), (x0 + 8 * s, cy + 2.5 * s)], fill=MUTE_BORDER, width=lwid)
    d.text((x0 + ic * 1.3, cy), label, font=f_head, fill=MUTE_HEAD, anchor="lm")
    y = pad + head_h + gap
    colors = card_colors([b[0]["who"] for b in blocks])
    for (m, lines, bh, nh, lh), col in zip(blocks, colors):
        top = y + round(width * 0.02)
        if m.get("img") is not None:
            card.alpha_composite(_circle(m["img"], av), (pad, top))
        else:
            d.ellipse([pad, top, pad + av - 1, top + av - 1], fill=col)
            d.text((pad + av // 2, top + av // 2), initial(m["who"]),
                   font=ImageFont.truetype(str(NAME_FONT), round(av * 0.45)), fill="white", anchor="mm")
        fn = _fit(d, m["who"], NAME_FONT, f_name.size, max_w)
        d.text((tx, top + nh // 2), m["who"], font=fn, fill=CARD_NAME, anchor="lm")
        for i, line in enumerate(lines):
            ly = top + nh + lh * i + lh // 2
            d.text((tx, ly), line, font=f_text, fill=MUTE_TEXT, anchor="lm")
            d.line([(tx, ly + 2), (tx + d.textlength(line, font=f_text), ly + 2)], fill=MUTE_BORDER,
                   width=max(2, round(width * 0.004)))
        y += bh + gap
    if XMAS:
        card = xmas_card(card, None)
    return card


def card_top(img: Image.Image, card: Image.Image) -> int:
    """Horní okraj (natočené) karty TOP 3 – karta ZTLUMENO vpravo začíná ve stejné výšce."""
    rot_h = card.rotate(CARD_ANGLE, resample=Image.BICUBIC, expand=True).height
    return round(CARD_Y * img.height / REF_H - rot_h / 2)


def place_card(img: Image.Image, card: Image.Image, right: bool = False, top: int | None = None) -> Image.Image:
    """Kartu natočí a se stínem položí vlevo přes panel žebříčku (right=True: zrcadlově vpravo přes komentáře).
    top = horní okraj natočené karty (jinak střed v CARD_Y)."""
    out = img.convert("RGBA")
    w, h = out.size
    k = h / REF_H
    rot = card.rotate(-CARD_ANGLE if right else CARD_ANGLE, resample=Image.BICUBIC, expand=True)
    br = max(round(w * 0.008), 1)
    pad = br * 3                                         # 3. 12.: stín s okrajem – dřív se rozmazal jen uvnitř
    sh = Image.new("RGBA", (rot.width + 2 * pad, rot.height + 2 * pad), (0, 0, 0, 0))   # obdélníku karty a končil
    a = Image.new("L", sh.size, 0)                       # ostrou čarou (šedý pás pod kartou)
    a.paste(rot.split()[3].point(lambda v: round(v * 0.6)), (pad, pad))
    sh.putalpha(a)
    sh = sh.filter(ImageFilter.GaussianBlur(br))
    off = max(round(w * 0.006), 1)
    cx = w - (CARD_X + 28) * k if right else CARD_X * k     # vpravo kousek dovnitř (text u okraje by uřízl rámeček)
    y = top if top is not None else round(CARD_Y * k - rot.height / 2)
    x, y = round(cx - rot.width / 2), max(y, round(h * 0.055))
    if right:                                            # vpravo nesmí přetéct rámeček (užší snímky)
        x = min(x, w - rot.width - round(h * 0.03))
    for im_, px_, py_ in ((sh, x + off - pad, y + off * 2 - pad), (rot, x, y)):   # i se zápornou polohou (přes okraj)
        layer = Image.new("RGBA", out.size, (0, 0, 0, 0))
        layer.paste(im_, (px_, py_))
        out = Image.alpha_composite(out, layer)
    return out


def frame_live(img: Image.Image) -> Image.Image:
    """Rámeček (Jakubova volba D, 3. 12.): tmavý okraj s červenou linkou a štítek ● LIVE nahoře uprostřed.
    Kreslí se jen na okraj snímku – obraz se nezmenšuje."""
    out = img.convert("RGBA")
    w, h = out.size
    t = round(h * 0.022)
    ring = Image.new("L", (w, h), 255)
    ImageDraw.Draw(ring).rectangle([t, t, w - 1 - t, h - 1 - t], fill=0)
    out.paste(Image.new("RGBA", (w, h), FRAME_BG + (255,)), (0, 0), ring)
    d = ImageDraw.Draw(out)
    d.rectangle([t, t, w - 1 - t, h - 1 - t], outline=(255, 110, 0) if HELL else FRAME_RED,
                width=max(3, round(h * 0.006)))
    if XMAS:                                             # věnec přes horní okraj, štítek LIVE nad ním
        out = frame_xmas(out)
        d = ImageDraw.Draw(out)
    if os.getenv("THUMB_LIVE", "1") == "0":               # 17. 12.: miniatura bez štítku LIVE (vlastní video)
        return out
    font = ImageFont.truetype(str(BADGE_FONT), max(round(h * 0.045), 10))
    l, tp, r, b = d.textbbox((0, 0), "LIVE", font=font)
    dot, px, py = round(h * 0.022), round(h * 0.03), round(h * 0.022)
    bw, bh = (r - l) + dot + px * 3, (b - tp) + py * 2
    x0, y0 = round((w - bw) / 2), round(h * 0.045)
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=round(bh * 0.25), fill=FRAME_RED)
    cy = y0 + bh // 2
    d.ellipse([x0 + px, cy - dot // 2, x0 + px + dot, cy + dot // 2], fill="white")
    d.text((x0 + px * 2 + dot - l, y0 + py - tp), "LIVE", font=font, fill="white")
    return out


def frame_xmas(img: Image.Image) -> Image.Image:
    """Vánoční rámeček: věnec kolem dokola celé miniatury (na tmavém okraji), baňky nahoře, mašle v rozích."""
    try:
        out = img.convert("RGBA")
        w, h = out.size
        t = round(h * 0.022)
        th = max(8, round(h * 0.02))
        c = xmas.Canvas(w, h, seed=41)
        c.garland_rect(t, t, w - 1 - t, h - 1 - t, thick=th, step=th * 0.7)
        for k in range(9):
            c.bauble(w * (k + 0.5) / 9, t + th * 1.1, th * 0.65, xmas.BAUBLES[k % len(xmas.BAUBLES)])
        for x, y in ((t, t), (w - 1 - t, t), (t, h - 1 - t), (w - 1 - t, h - 1 - t)):
            c.bow(x, y, th * 1.1)
        out.alpha_composite(c.image())
        return out
    except Exception as ex:
        print(f"Vánoční rámeček nejde ({type(ex).__name__}: {ex})")
        return img


# rozvržení overlaye (overlay.py: MARGIN, BOARD_W, PANEL_W, PANEL_GAP na plátně 1920 široké) → sloupec s videem
LAYOUT_W, COL_X0, COL_X1 = 1920, 40 + 420 + 28, 1920 - 40 - 540 - 28


def find_video(frame: Image.Image) -> tuple[int, int, int, int] | None:
    """Obdélník s obrazem (celé video nebo okna duelu) změřený přímo na snímku: ve sloupci mezi panely to, co se
    liší od pozadí. Spolehlivější než uložená poloha – ta na přechodu (konec duelu) nemusí sedět se snímkem.
    Jen Pillow (4. 12.: v GitHub Actions není numpy)."""
    from PIL import ImageChops
    w, h = frame.size
    k = w / LAYOUT_W
    x0, x1 = max(round((COL_X0 - 12) * k), 0), min(round((COL_X1 + 12) * k), w)
    col = frame.convert("RGB").crop((x0, 0, x1, h))
    cw = col.width
    # pozadí = nejčastější barva na okrajích sloupce (po 8 úrovních)
    edge = [col.getpixel((0, y)) for y in range(0, h, 2)] + [col.getpixel((cw - 1, y)) for y in range(0, h, 2)] \
        + [col.getpixel((x, 0)) for x in range(0, cw, 2)] + [col.getpixel((x, h - 1)) for x in range(0, cw, 2)]
    counts: dict = {}
    for p in edge:
        q = (p[0] // 8, p[1] // 8, p[2] // 8)
        counts[q] = counts.get(q, 0) + 1
    q = max(counts, key=counts.get)
    bg = tuple(v * 8 + 4 for v in q)
    diff = ImageChops.difference(col, Image.new("RGB", col.size, bg))
    r, g, b = diff.split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v > 22 else 0)
    colfrac = list(mask.resize((cw, 1), Image.BOX).getdata())     # podíl odlišných pixelů ve sloupci (0–255)
    rowfrac = list(mask.resize((1, h), Image.BOX).getdata())
    cols = [i for i, v in enumerate(colfrac) if v > 0.35 * 255]
    rows = [i for i, v in enumerate(rowfrac) if v > 0.35 * 255]
    if len(cols) < 20 or len(rows) < 20:
        return None
    left, right = x0 + cols[0], x0 + cols[-1] + 1
    top, bottom = rows[0], rows[-1] + 1
    if right - left < w * 0.15 or bottom - top < h * 0.3:
        return None
    return left, top, right - left, bottom - top


def blur_outside(img: Image.Image, rect: tuple[int, int, int, int] | None) -> Image.Image:
    """3. 12. (Jakub): žebříček a komentáře v pozadí rozmazat – v miniatuře stejně nejsou čitelné a karty pak
    víc vyniknou. Video zůstává ostré."""
    out = img.convert("RGBA")
    blurred = out.filter(ImageFilter.GaussianBlur(max(round(out.height * 0.012), 4)))   # žebříček ještě tušit, text nečitelný
    if rect:
        x, y, w, h = rect
        blurred.paste(out.crop((x, y, x + w, y + h)), (x, y))
    return blurred


def center_video(frame: Image.Image, rect=None, canvas=None, blur: bool = False) -> Image.Image:
    """3. 12.: obraz (celé video nebo okna duelu) je v overlayi o kus vlevo od středu (žebříček je užší než panel
    komentářů) – na miniatuře se posune na střed snímku. Uvolněný pruh vlevo dostane barvu pozadí.
    Poloha se měří na snímku (find_video); rect/canvas jsou jen záloha, kdyby se měření nepovedlo."""
    found = None if (rect and canvas) else find_video(frame)
    if rect and canvas:                                  # 17. 12.: přesná poloha z overlaye má přednost – měření
        k = frame.width / float(canvas[0])               # na pozadí „břidlice“ chytalo i kus pozadí (obraz mimo střed)
        x, y, w, h = (round(float(v) * k) for v in rect)
    elif found:
        x, y, w, h = found
    else:
        return blur_outside(frame, None) if blur else frame
    dx = round(frame.width / 2 - (x + w / 2))
    if abs(dx) < 4 or w <= 0 or h <= 0:
        return blur_outside(frame, (x, y, w, h)) if blur else frame
    out = frame.convert("RGBA").copy()
    part = out.crop((x, y, x + w, y + h))
    sx = x - 6 if dx > 0 else x + w + 5                     # pozadí hned vedle obrazu (ne z obrazu)
    bg = out.getpixel((min(max(sx, 0), out.width - 1), min(y + h // 2, out.height - 1)))
    ImageDraw.Draw(out).rectangle([x, y, x + w - 1, y + h - 1], fill=bg)
    out.alpha_composite(part, (x + dx, y))
    return blur_outside(out, (x + dx, y, w, h)) if blur else out


def view_at(views: list | None, t: float):
    for a, b, r in views or []:
        if float(a) <= t < float(b):
            return r
    return None


def save_jpg(img: Image.Image, dest: Path) -> Path:
    rgb = img.convert("RGB")
    for q in (92, 88, 82, 75, 65):
        buf = io.BytesIO()
        rgb.save(buf, "JPEG", quality=q, optimize=True)
        if buf.tell() <= MAX_BYTES or q == 65:
            dest.write_bytes(buf.getvalue())
            return dest
    return dest


def make(ffmpeg: str, video: Path, moments: list[dict], amount: str, out_dir: Path,
         duration: float | None = None, count: int = COUNT, span: tuple[float, float] | None = None,
         top: list[dict] | None = None, muted: list[dict] | None = None, views: list | None = None,
         canvas: list | tuple | None = None) -> list[Path]:
    """Vyrobí kandidáty <video>_miniatura_N.jpg do out_dir; vrací seznam souborů (prázdný = nic).
    top = top dárci vysílání [{"who", "czk", "img"}] → karta TOP 3 vlevo (bez dárců se karta nedělá).
    muted = ztlumení diváci [{"who", "text", "t", "img"}] → karta ZTLUMENO vpravo, nahoře zarovnaná s TOP 3.
    views = [[od, do, (x, y, w, h)]] kde je v overlayi obraz (na rozměru canvas) → na miniatuře se posune na střed."""
    global XMAS
    XMAS = xmas.active(xmas.day_from_name(video.name))
    if not PHOTOS:
        top = [{**r, "img": None} for r in top or []]
        muted = [{**r, "img": None} for r in muted or []]
    chosen = pick_muted(muted) if muted else []
    card = top3_card(top, 100) if top else None             # jen kontrola, že jde nakreslit (velikost až podle snímku)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = video.stem
    done: list[Path] = []
    for m in pick(moments, duration, count, span):
        frame = grab_best(ffmpeg, video, m) if m.get("win") else grab(ffmpeg, video, float(m["t"]))
        if frame is None:
            continue
        img = draw_amount(center_video(frame, view_at(views, float(m["t"])), canvas, blur=BLUR_BG), amount)
        cw = round(CARD_W * frame.width)
        y0 = None
        if card is not None:
            left = top3_card(top, cw)
            y0 = card_top(frame, left)
            img = place_card(img, left)
        if chosen:
            img = place_card(img, muted_card(chosen, cw), right=True, top=y0)
        done.append(save_jpg(frame_live(img), out_dir / f"{stem}_miniatura_{len(done) + 1}.jpg"))
    return done


def _duration(ffmpeg: str, video: Path) -> float | None:
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(video)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       text=True, errors="replace")
    for line in r.stderr.splitlines():
        line = line.strip()
        if line.startswith("Duration:"):
            h, m, s = line.split(",")[0].split()[1].split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Kandidáti na miniaturu YouTube z videa s overlayem")
    ap.add_argument("video", type=Path)
    ap.add_argument("--kc", required=True, help="částka v Kč, např. 179")
    ap.add_argument("--moments", type=Path, help="<video>.thumbs.json (výchozí: vedle videa)")
    ap.add_argument("--out", type=Path, help="složka (výchozí: _miniatury vedle videa)")
    ap.add_argument("--ffmpeg", default=os.getenv("FFMPEG") or "ffmpeg")
    ap.add_argument("--count", type=int, default=COUNT)
    a = ap.parse_args()
    side = a.moments or a.video.with_suffix(".thumbs.json")
    info = json.loads(side.read_text(encoding="utf-8")) if side.exists() else {}
    amount = a.kc if "kč" in a.kc.lower() else f"{a.kc} Kč"
    rate = float(info.get("czk_per_coin") or 0.005 * 22.35)
    top = []
    for row in (info.get("top") or [])[:3]:
        av = side.with_name(row["av"]) if row.get("av") else None
        top.append({"who": row.get("who"), "czk": round(int(row.get("coins") or 0) * rate),
                    "img": Image.open(av).convert("RGBA") if av and av.exists() else None})
    muted = []
    for row in info.get("muted") or []:
        av = side.with_name(row["av"]) if row.get("av") else None
        muted.append({**row, "img": Image.open(av).convert("RGBA") if av and av.exists() else None})
    files = make(a.ffmpeg, a.video, info.get("moments") or [], amount, a.out or a.video.parent / "_miniatury",
                 _duration(a.ffmpeg, a.video), a.count, info.get("span"), top, muted, info.get("views"),
                 info.get("canvas"))
    if not files:
        sys.exit("Žádný snímek se nepodařilo vytáhnout.")
    for f in files:
        print(f)


if __name__ == "__main__":
    main()
