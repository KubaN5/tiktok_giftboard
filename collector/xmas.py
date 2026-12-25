"""Vánoční vzhled overlaye a miniatur (9. 12. 2026, Jakub): věnce z chvojí se světýlky, mašle, baňky, sněhové
čepice, čepice Santy, vločky. Zapíná se samo podle dne vysílání nebo dne renderu (výchozí 19.–24. 12. 2026), ručně OVERLAY_XMAS=1/0.
Všechno se kreslí v Pillow (supersampling 2×) do průhledných obrázků – overlay.py je skládá jako obrázkové vrstvy,
thumbs.py rovnou do miniatury. Po svátcích stačí soubor nechat (mimo období se nic nekreslí) nebo ho smazat i s voláními."""
from __future__ import annotations

import math
import os
import random
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

XMAS_FROM = os.getenv("OVERLAY_XMAS_FROM", "2026-12-19")   # 19. 12. (Jakub): už od dneška
XMAS_TO = os.getenv("OVERLAY_XMAS_TO", "2026-12-24")   # 26. 12. (Jakub): vánoční vzhled končí, vysílání od 25. 12. už bez Vánoc

GREENS = [(22, 92, 52), (30, 112, 62), (16, 74, 42), (40, 130, 72), (26, 100, 58)]
BAUBLES = [(214, 40, 48), (232, 178, 40), (196, 30, 60), (240, 200, 70)]
LIGHTS = [(255, 214, 120), (255, 160, 90), (255, 236, 170)]
RED, RED_DARK, FUR = (210, 30, 40), (150, 16, 30), (250, 250, 250)


def active(day: date | None) -> bool:
    """Má se kreslit vánoční vzhled pro vysílání v daný den?"""
    force = (os.getenv("OVERLAY_XMAS") or "").strip().lower()
    if force in ("1", "on", "ano", "yes", "true"):
        return True
    if force in ("0", "off", "ne", "no", "false"):
        return False
    try:
        d0, d1 = date.fromisoformat(XMAS_FROM), date.fromisoformat(XMAS_TO)
    except ValueError:
        return False
    # 19. 12. (Jakub): vánočně i render staršího vysílání, když běží v tomto období (čas Prahy)
    if d0 <= datetime.now(ZoneInfo("Europe/Prague")).date() <= d1:
        return True
    return day is not None and d0 <= day <= d1


def day_from_name(name: str) -> date | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", name or "")
    try:
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


class Canvas:
    """Průhledné plátno w×h kreslené 2× větší (hladké hrany); .image() vrátí zmenšené RGBA se stínem."""

    def __init__(self, w: int, h: int, seed: int = 7, ss: int = 2):
        from PIL import Image, ImageDraw
        self.w, self.h, self.S = w, h, ss
        self.img = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.img)
        self.rnd = random.Random(seed)

    def s(self, v: float) -> float:
        return v * self.S

    # --- základní prvky
    def needles(self, x: float, y: float, r: float) -> None:
        for _ in range(16):
            a = self.rnd.uniform(0, 2 * math.pi)
            ln = self.rnd.uniform(0.5, 1.0) * r
            self.d.line([self.s(x), self.s(y), self.s(x + ln * math.cos(a)), self.s(y + ln * math.sin(a))],
                        fill=self.rnd.choice(GREENS) + (255,), width=max(1, round(self.s(r / 6.5))))

    def light(self, x: float, y: float, r: float, col: tuple) -> None:
        self.d.ellipse([self.s(x - r * 2.2), self.s(y - r * 2.2), self.s(x + r * 2.2), self.s(y + r * 2.2)], fill=col + (70,))
        self.d.ellipse([self.s(x - r), self.s(y - r), self.s(x + r), self.s(y + r)], fill=col + (255,))

    def garland(self, pts: list[tuple[float, float]], thick: float = 13) -> None:
        """Chvojí podél bodů + světýlka (každý 4. bod)."""
        for x, y in pts:
            self.needles(x + self.rnd.uniform(-3, 3), y + self.rnd.uniform(-3, 3), thick)
        for k, (x, y) in enumerate(pts[::4]):
            self.light(x + self.rnd.uniform(-5, 5), y + self.rnd.uniform(-5, 5), thick * 0.25, LIGHTS[k % 3])

    def garland_rect(self, x0: float, y0: float, x1: float, y1: float, thick: float = 13, step: float = 9) -> None:
        pts = []
        n = lambda a, b: max(1, int(abs(b - a) // step))
        pts += [(x0 + (x1 - x0) * k / n(x0, x1), y0) for k in range(n(x0, x1))]
        pts += [(x1, y0 + (y1 - y0) * k / n(y0, y1)) for k in range(n(y0, y1))]
        pts += [(x1 - (x1 - x0) * k / n(x0, x1), y1) for k in range(n(x0, x1))]
        pts += [(x0, y1 - (y1 - y0) * k / n(y0, y1)) for k in range(n(y0, y1))]
        self.garland(pts, thick)

    def garland_line(self, x0: float, x1: float, y: float, thick: float = 13, step: float = 9, sag: float = 0) -> None:
        """Vodorovný věnec; sag = prověšení ve středu (px)."""
        n = max(1, int((x1 - x0) // step))
        self.garland([(x0 + (x1 - x0) * k / n, y + sag * math.sin(math.pi * k / n)) for k in range(n + 1)], thick)

    def bauble(self, x: float, y: float, r: float, col: tuple) -> None:
        s = self.s
        self.d.rectangle([s(x - r * 0.35), s(y - r * 1.25), s(x + r * 0.35), s(y - r * 0.85)], fill=(200, 170, 90, 255))
        self.d.ellipse([s(x - r), s(y - r), s(x + r), s(y + r)], fill=col + (255,))
        self.d.ellipse([s(x - r * 0.55), s(y - r * 0.6), s(x - r * 0.1), s(y - r * 0.15)], fill=(255, 255, 255, 150))

    def bow(self, x: float, y: float, r: float) -> None:
        s, red, dark = self.s, RED + (255,), RED_DARK + (255,)
        self.d.polygon([(s(x), s(y)), (s(x - r * 1.5), s(y - r * 0.9)), (s(x - r * 1.5), s(y + r * 0.9))], fill=red)
        self.d.polygon([(s(x), s(y)), (s(x + r * 1.5), s(y - r * 0.9)), (s(x + r * 1.5), s(y + r * 0.9))], fill=red)
        self.d.polygon([(s(x), s(y)), (s(x - r * 0.9), s(y + r * 2.0)), (s(x - r * 0.3), s(y + r * 2.1))], fill=dark)
        self.d.polygon([(s(x), s(y)), (s(x + r * 0.9), s(y + r * 2.0)), (s(x + r * 0.3), s(y + r * 2.1))], fill=dark)
        self.d.ellipse([s(x - r * 0.45), s(y - r * 0.45), s(x + r * 0.45), s(y + r * 0.45)], fill=dark)

    def snow_cap(self, x0: float, x1: float, y: float, h: float = 9) -> None:
        """Zvlněný sněhový pruh na hraně y s kapkami dolů."""
        s, white = self.s, (255, 255, 255, 255)
        for k in range(int((x1 - x0) / 34)):
            cx = x0 + 12 + k * 34 + self.rnd.uniform(-6, 6)
            dl = self.rnd.uniform(h * 0.45, h * 1.2)
            self.d.ellipse([s(cx - h * 0.65), s(y - 2), s(cx + h * 0.65), s(y + dl)], fill=white)
        pts, x = [(s(x0), s(y + 2))], x0
        while x < x1:
            pts.append((s(x), s(y - h * self.rnd.uniform(0.55, 1.0))))
            x += self.rnd.uniform(14, 26)
        pts += [(s(x1), s(y - h * 0.5)), (s(x1), s(y + 3))]
        self.d.polygon(pts, fill=white)

    def flake(self, x: float, y: float, r: float, col: tuple) -> None:
        for k in range(3):
            a = k * math.pi / 3
            self.d.line([self.s(x - r * math.cos(a)), self.s(y - r * math.sin(a)),
                         self.s(x + r * math.cos(a)), self.s(y + r * math.sin(a))], fill=col, width=self.S)

    def image(self, shadow: float = 0.35):
        from PIL import Image, ImageFilter
        im = self.img.resize((self.w, self.h), Image.LANCZOS)
        if not shadow:
            return im
        a = im.split()[3].filter(ImageFilter.GaussianBlur(3)).point(lambda v: int(v * shadow))
        out = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        sh = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        sh.putalpha(a)
        out.alpha_composite(sh, (2, 3))
        out.alpha_composite(im)
        return out


def santa_hat(w: int):
    """Čepice Santy pro kolečko profilovky o šířce w – obrázek (w*1.45)×(w*0.85); spodní okraj kožešiny = 0.62*w
    nad horním okrajem kolečka + 0.12*w → položit tak, aby (x, y) obrázku = (cx - 0.6*w, top - 0.68*w)."""
    W, H = round(w * 1.45), round(w * 0.95)
    c = Canvas(W, H)
    cx, top = w * 0.6, w * 0.68                         # střed a horní okraj kolečka v souřadnicích obrázku
    band_y = top + w * 0.12
    tip = (cx + w * 0.62, top - w * 0.50)
    s = c.s
    c.d.polygon([(s(cx - w * 0.52), s(band_y)), (s(cx + w * 0.52), s(band_y)), (s(cx + w * 0.30), s(top - w * 0.30)),
                 (s(tip[0]), s(tip[1] + w * 0.15)), (s(cx - w * 0.05), s(top - w * 0.38))], fill=RED + (255,))
    c.d.rounded_rectangle([s(cx - w * 0.58), s(band_y - w * 0.12), s(cx + w * 0.58), s(band_y + w * 0.10)],
                          radius=s(w * 0.11), fill=FUR + (255,))
    c.d.ellipse([s(tip[0] - w * 0.13), s(tip[1] + w * 0.02), s(tip[0] + w * 0.13), s(tip[1] + w * 0.28)], fill=FUR + (255,))
    return c.image(shadow=0.3)


HAT_DX, HAT_DY = 0.6, 0.68                               # posun obrázku čepice vůči kolečku (násobky šířky)


def panel_frame(box: tuple[int, int, int, int], margin: int, caps: list[float] | None = None, seed: int = 7):
    """Věnec kolem panelu box=(x, y, š, v): obrázek o margin větší na každou stranu; mašle v horních rozích,
    baňky na horní hraně, sněhové čepice na vodorovných čarách caps (y v souřadnicích snímku)."""
    px, py, pw, ph = box
    W, H = pw + 2 * margin, ph + 2 * margin
    c = Canvas(W, H, seed=seed)
    x0, y0, x1, y1 = margin, margin, margin + pw, margin + ph
    for y in caps or []:
        c.snow_cap(x0 + 4, x1 - 4, y - py + margin, 8)
    c.garland_rect(x0, y0, x1, y1)
    for k in range(5):
        c.bauble(x0 + pw * (0.18 + 0.16 * k), y0 + 14 + (k % 2) * 6, 9, BAUBLES[k % len(BAUBLES)])
    c.bow(x0, y0, 14)
    c.bow(x1, y0, 14)
    return c.image()


def flakes_layer(w: int, h: int, avoid: list[tuple[int, int, int, int]], n: int = 90, seed: int = 3):
    """Jemné vločky v pozadí mimo obdélníky avoid (panely, video)."""
    c = Canvas(w, h, seed=seed, ss=1)
    k = 0
    while k < n * 6 and n > 0:
        k += 1
        x, y = c.rnd.uniform(0, w), c.rnd.uniform(0, h)
        if any(ax - 14 < x < ax + aw + 14 and ay - 14 < y < ay + ah + 14 for ax, ay, aw, ah in avoid):
            continue
        c.flake(x, y, c.rnd.uniform(2, 5), (170, 190, 215, c.rnd.randint(60, 140)))
        n -= 1
    return c.image(shadow=0)


def strip(w: int, thick: float = 16, sag: float = 0, baubles: int = 0, bows: bool = True, seed: int = 11):
    """Vodorovný věnec přes šířku w (úvodní pruh, závěrečná karta, miniatura); výška ≈ thick*3 + sag."""
    H = round(thick * 3.2 + sag + (thick * 1.6 if baubles else 0))
    c = Canvas(w, H, seed=seed)
    y = thick * 1.5
    c.garland_line(-thick, w + thick, y, thick=thick, step=thick * 0.7, sag=sag)
    for k in range(baubles):
        x = w * (k + 0.5) / baubles
        c.bauble(x, y + sag * math.sin(math.pi * x / w) + thick * 1.1, thick * 0.65, BAUBLES[k % len(BAUBLES)])
    if bows:
        c.bow(thick * 2, y, thick * 1.1)
        c.bow(w - thick * 2, y, thick * 1.1)
    return c.image()


def chain(w: int, h: int, x0: float, x1: float, y: float, sag: float, thick: float = 14, seed: int = 41):
    """16. 12. (Jakub): prověšený věnec se světýlky od rohu panelu dárců k rohu komentářů. Kreslí se do pozadí
    (pod video), takže uprostřed vede „za“ vysíláním a je vidět jen v mezerách vedle videa. Vrací RGBA w×h."""
    c = Canvas(w, h, seed=seed)
    n = max(2, int((x1 - x0) // (thick * 0.7)))
    pts = [(x0 + (x1 - x0) * k / n, y + sag * math.sin(math.pi * k / n)) for k in range(n + 1)]
    c.garland(pts, thick)
    for k, f in enumerate((0.09, 0.16, 0.84, 0.91)):     # baňky v mezerách mezi panely a videem
        x = x0 + (x1 - x0) * f
        c.bauble(x, y + sag * math.sin(math.pi * f) + thick * 1.2, thick * 0.6, BAUBLES[k % len(BAUBLES)])
    c.bow(x0 + thick * 0.6, y, thick * 1.0)
    c.bow(x1 - thick * 0.6, y, thick * 1.0)
    return c.image()
