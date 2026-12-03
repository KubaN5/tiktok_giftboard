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
import os
import subprocess
import sys
from pathlib import Path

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
AVATAR_COLORS = [(66, 133, 244), (219, 68, 55), (15, 157, 88), (171, 71, 188), (255, 112, 67), (0, 172, 193)]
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

    gifts = sorted((m for m in usable if m["kind"] == "gift"), key=lambda m: -int(m.get("score") or 0))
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
    layer.paste(fill.convert("RGBA"), (0, 0), fm)
    return layer


def draw_amount(frame: Image.Image, text: str) -> Image.Image:
    """Velká zlatá částka dole uprostřed; zbytek snímku beze změny."""
    w, h = frame.size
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


def top3_card(top: list[dict], width: int) -> Image.Image:
    """Karta „TOP 3 DÁRCI“: medaile, profilovka (nebo kolečko s iniciálou), jméno a částka v Kč.
    top = [{"who", "czk", "img" (PIL | None)}] – nejvýš 3."""
    top = top[:3]
    pad, head_h, row_h = round(width * 0.05), round(width * 0.17), round(width * 0.2)
    h = pad + head_h + len(top) * row_h + pad // 2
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
    for i, row in enumerate(top):
        cy = pad + head_h + row_h * i + row_h // 2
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
        if row.get("img") is not None:
            card.alpha_composite(_circle(row["img"], av), (x, cy - av // 2))
        else:                                            # bez fotky: barevné kolečko s iniciálou (jako v overlayi)
            col = AVATAR_COLORS[sum(map(ord, str(row.get("who") or "?"))) % len(AVATAR_COLORS)]
            d.ellipse([x, cy - av // 2, x + av - 1, cy + av // 2], fill=col)
            d.text((x + av // 2, cy), (str(row.get("who") or "?").strip()[:1] or "?").upper(),
                   font=ImageFont.truetype(str(NAME_FONT), round(av * 0.45)), fill="white", anchor="mm")
        x += av + round(width * 0.03)
        czk = f"{int(row.get('czk') or 0):,} Kč".replace(",", " ")
        right = width - pad
        d.text((right, cy), czk, font=f_czk, fill=CARD_HEAD, anchor="rm")
        name = str(row.get("who") or "")
        fn = _fit(d, name, NAME_FONT, round(row_h * 0.3), right - d.textlength(czk, font=f_czk) - x - round(width * 0.06))
        d.text((x, cy), name, font=fn, fill=CARD_NAME, anchor="lm")
    return card


def place_card(img: Image.Image, card: Image.Image) -> Image.Image:
    """Kartu natočí a se stínem položí vlevo přes panel žebříčku."""
    out = img.convert("RGBA")
    w, h = out.size
    k = h / REF_H
    rot = card.rotate(CARD_ANGLE, resample=Image.BICUBIC, expand=True)
    sh = Image.new("RGBA", rot.size, (0, 0, 0, 0))
    sh.putalpha(rot.split()[3].point(lambda v: round(v * 0.6)))
    sh = sh.filter(ImageFilter.GaussianBlur(max(round(w * 0.008), 1)))
    off = max(round(w * 0.006), 1)
    x, y = round(CARD_X * k - rot.width / 2), round(CARD_Y * k - rot.height / 2)
    out.alpha_composite(sh, (x + off, y + off * 2))
    out.alpha_composite(rot, (x, y))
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
    d.rectangle([t, t, w - 1 - t, h - 1 - t], outline=FRAME_RED, width=max(3, round(h * 0.006)))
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
         top: list[dict] | None = None) -> list[Path]:
    """Vyrobí kandidáty <video>_miniatura_N.jpg do out_dir; vrací seznam souborů (prázdný = nic).
    top = top dárci vysílání [{"who", "czk", "img"}] → karta TOP 3 vlevo (bez dárců se karta nedělá)."""
    card = top3_card(top, 100) if top else None             # jen kontrola, že jde nakreslit (velikost až podle snímku)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = video.stem
    done: list[Path] = []
    for m in pick(moments, duration, count, span):
        frame = grab(ffmpeg, video, float(m["t"]))
        if frame is None:
            continue
        img = draw_amount(frame, amount)
        if card is not None:
            img = place_card(img, top3_card(top, round(CARD_W * frame.width)))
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
    files = make(a.ffmpeg, a.video, info.get("moments") or [], amount, a.out or a.video.parent / "_miniatury",
                 _duration(a.ffmpeg, a.video), a.count, info.get("span"), top)
    if not files:
        sys.exit("Žádný snímek se nepodařilo vytáhnout.")
    for f in files:
        print(f)


if __name__ == "__main__":
    main()
