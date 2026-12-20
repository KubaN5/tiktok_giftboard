"""Vánoční skřítek na věnci mezi panely (16. 12. 2026, Jakub).

Skřítek se kreslí v Pillow z jednoduchých tvarů (supersampling), pózu určují úhly končetin. Chodí po prověšeném
věnci (stejná křivka jako xmas.chain) a předvádí kousky: mává, balancuje, poskakuje, sedí a houpe nohama, zakopne,
dá si šlofíka, tancuje, žongluje se sněhovými koulemi, sjede po věnci, zhoupne se zavěšený pod věncem, rozhlíží se.
Zhruba každých 5 minut vyčaruje po písmenech nápis VESELÉ VÁNOCE (OVERLAY_XMAS_ELF_MAGIC, s).

Kvůli náhodnosti se vyrobí zásoba úseků (každý začíná i končí na stejném místě a ve stejné póze), overlay.py je
poskládá v náhodném pořadí (concat) přes celé vysílání a mezi ně vloží úseky s nápisem. Každý úsek je krátké
průhledné video (qtrle .mov) – žádné tisíce obrázkových stavů.
"""
from __future__ import annotations

import math
import os
import random
import subprocess
from dataclasses import dataclass, field
from pathlib import Path as FsPath

from PIL import Image, ImageDraw, ImageFont

SS = 3                                                   # supersampling
FPS = 15
SKIN = (255, 214, 186)
CHEEK = (246, 150, 150)
GREEN, GREEN_D, GREEN_L = (40, 150, 70), (24, 104, 48), (90, 190, 110)
RED, RED_D = (214, 40, 48), (160, 24, 34)
WHITE = (250, 250, 250)
BROWN, GOLD = (92, 58, 30), (240, 196, 70)
DARK = (40, 30, 30)
SNOW = (245, 250, 255)
FONTS = FsPath(__file__).with_name("fonts")
HOME = 0.3                                               # kde každý úsek začíná a končí (u na věnci)
WALK = 0.055                                             # rychlost chůze (u za s)


@dataclass
class Pose:
    facing: int = 1            # 1 = doprava, -1 = doleva
    tilt: float = 0.0          # náklon těla (stupně, + = doprava)
    leg_l: float = 0.0         # úhel nohou od svislice (stupně, + = dopředu)
    leg_r: float = 0.0
    arm_l: float = 10.0        # úhel paží od svislice dolů směrem ven od těla (90 = rozpažené, 180 = nahoru)
    arm_r: float = 10.0
    lift: float = 0.0          # výskok (px nahoru)
    squash: float = 1.0        # zmáčknutí při dopadu (výška)
    sit: float = 0.0           # 0 = stojí, 1 = sedí (nohy visí dolů)
    hat: float = 0.0           # vychýlení špičky čepice (−1 … 1)
    eyes: float = 1.0          # 1 = otevřené, 0 = zavřené
    zzz: float = -1.0          # fáze „Zzz“ (−1 = nic)
    mouth: str = "smile"       # smile / o
    props: tuple = ()          # ((x, y, r, (r, g, b, a)), …) v místních souřadnicích (sněhové koule, jiskry)


def _rot(px: float, py: float, cx: float, cy: float, deg: float) -> tuple[float, float]:
    a = math.radians(deg)
    dx, dy = px - cx, py - cy
    return cx + dx * math.cos(a) - dy * math.sin(a), cy + dx * math.sin(a) + dy * math.cos(a)


def draw_elf(p: Pose, scale: float = 1.0) -> tuple[Image.Image, tuple[int, int]]:
    """Vrátí (RGBA obrázek, bod nohou v obrázku). Skřítek je vysoký asi 60 px × scale."""
    k = scale * SS
    W, H = round(130 * k), round(150 * k)
    fx, fy = W / 2, H - 30 * k                           # bod mezi chodidly (stání na věnci)
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    f = p.facing
    hip = (0.0, -17.0 + 14 * p.sit)                     # vsedě sedí na věnci, nohy visí dolů

    def T(x: float, y: float) -> tuple[float, float]:   # místní souřadnice (px, nahoru záporně) → obrázek
        if p.sit and y < hip[1] - 0.01:
            y += 14 * p.sit
        x *= f
        y = hip[1] + (y - hip[1]) * p.squash if y < hip[1] else y
        x, y = _rot(x, y, 0, hip[1], p.tilt)
        return fx + x * k, fy + (y - p.lift) * k

    def line(a, b, col, w):
        d.line([T(*a), T(*b)], fill=col, width=max(1, round(w * k)))

    def circ(c, r, col):
        x, y = T(*c)
        d.ellipse([x - r * k, y - r * k, x + r * k, y + r * k], fill=col)

    def poly(pts, col):
        d.polygon([T(*q) for q in pts], fill=col)

    # nohy (pruhované punčochy) + boty se zatočenou špičkou
    for ang, near in ((p.leg_l, False), (p.leg_r, True)):
        a = math.radians(ang if not p.sit else 28 + ang * 0.9)
        foot = (hip[0] + 14 * math.sin(a), hip[1] + 14 * math.cos(a))
        line(hip, foot, RED if near else RED_D, 4.2)
        for q in (0.35, 0.7):                             # bílé proužky
            mx, my = hip[0] + (foot[0] - hip[0]) * q, hip[1] + (foot[1] - hip[1]) * q
            line((mx - 1.6, my), (mx + 1.6, my), WHITE, 1.6)
        sh = GREEN if near else GREEN_D
        poly([(foot[0] - 3, foot[1] - 2), (foot[0] + 6, foot[1] - 1), (foot[0] + 8, foot[1] - 4),
              (foot[0] + 6, foot[1] + 1.8), (foot[0] - 3, foot[1] + 1.8)], sh)
    # tělo (kabátek se zubatým lemem), pásek se zlatou přezkou
    poly([(-8, -17), (8, -17), (6, -33), (-6, -33)], GREEN)
    for i in range(4):
        x0 = -8 + i * 4
        poly([(x0, -17), (x0 + 4, -17), (x0 + 2, -13.5)], GREEN_L)
    poly([(-7.2, -22), (7.2, -22), (7.0, -24.5), (-7.0, -24.5)], BROWN)
    poly([(-1.8, -21.6), (1.8, -21.6), (1.8, -24.9), (-1.8, -24.9)], GOLD)
    # paže s rukama
    for ang, near in ((p.arm_l, False), (p.arm_r, True)):
        side = 1 if near else -1
        base = (5.2 * side, -31.0)
        a_ = math.radians(ang)
        hand = (base[0] + side * 13 * math.sin(a_), base[1] + 13 * math.cos(a_))
        line(base, hand, GREEN if near else GREEN_D, 3.6)
        circ(hand, 2.2, SKIN)
    # hlava: uši, obličej, tváře, oči, pusa
    hc = (0.5, -40.0)
    poly([(hc[0] - 6.5, hc[1] - 1), (hc[0] - 12, hc[1] - 5), (hc[0] - 6, hc[1] + 2)], SKIN)
    poly([(hc[0] + 6.5, hc[1] - 1), (hc[0] + 12, hc[1] - 5), (hc[0] + 6, hc[1] + 2)], SKIN)
    circ(hc, 7.2, SKIN)
    circ((hc[0] + 4.2, hc[1] + 2.6), 1.7, CHEEK)
    circ((hc[0] - 3.2, hc[1] + 2.6), 1.5, CHEEK)
    for ex in (hc[0] + 2.8, hc[0] - 1.6):
        if p.eyes > 0.5:
            circ((ex, hc[1] - 0.4), 1.1, DARK)
        else:
            line((ex - 1.2, hc[1] - 0.2), (ex + 1.2, hc[1] - 0.2), DARK, 0.7)
    if p.mouth == "o":
        circ((hc[0] + 1.6, hc[1] + 3.6), 1.1, DARK)
    else:
        x, y = T(hc[0] + 1.4, hc[1] + 3.0)
        d.arc([x - 2.2 * k, y - 1.6 * k, x + 2.2 * k, y + 1.6 * k], 10, 170, fill=DARK, width=max(1, round(0.7 * k)))
    # čepice: kužel dozadu, špička se houpe, bílý lem a bambule
    tip = (hc[0] - 9 - 4 * p.hat, hc[1] - 19 + 3 * abs(p.hat))
    poly([(hc[0] - 7.6, hc[1] - 3.5), (hc[0] + 7.6, hc[1] - 3.5), (hc[0] + 3, hc[1] - 12), tip], RED)
    poly([(hc[0] - 8.2, hc[1] - 2.4), (hc[0] + 8.2, hc[1] - 2.4), (hc[0] + 7.8, hc[1] - 6), (hc[0] - 7.8, hc[1] - 6)], WHITE)
    circ(tip, 2.6, WHITE)
    for (px, py, pr, col) in p.props:                     # sněhové koule, jiskry
        circ((px, py), pr, col)
    img = im.resize((round(W / SS), round(H / SS)), Image.LANCZOS)
    if p.zzz >= 0:                                        # „Zzz“ při spánku
        dz = ImageDraw.Draw(img)
        fnt = ImageFont.truetype(str(FONTS / "Inter-ExtraBold.otf"), round(10 * scale))
        for i in range(3):
            ph = (p.zzz + i / 3) % 1.0
            zx = W / SS / 2 + (8 + ph * 18) * scale * f
            zy = H / SS - 30 * scale - (52 + ph * 26) * scale
            a = int(255 * min(1.0, 4 * (1 - ph)) * min(1.0, ph * 6))
            dz.text((zx, zy), "z" if i else "Z", font=fnt, fill=(255, 255, 255, a), stroke_width=1,
                    stroke_fill=(40, 60, 110, a))
    return img, (round(fx / SS), round(fy / SS))


# ---------------------------------------------------------------- choreografie
@dataclass
class Path:
    x0: float
    x1: float
    y: float
    sag: float
    scale: float = 1.0         # velikost skřítka (posuny v px se násobí)

    def at(self, u: float) -> tuple[float, float, float]:
        """Bod na věnci (x, y) a sklon (stupně) v místě u ∈ 0…1."""
        x = self.x0 + (self.x1 - self.x0) * u
        y = self.y + self.sag * math.sin(math.pi * u) + 3   # nohy trochu v chvojí (jinak se vznáší)
        dy = self.sag * math.pi * math.cos(math.pi * u) / (self.x1 - self.x0)
        return x, y, math.degrees(math.atan(dy))


@dataclass
class Act:
    kind: str
    dur: float
    u0: float = 0.0
    u1: float = 0.0
    extra: dict = field(default_factory=dict)


def gen_segment(rng: random.Random, magic: bool = False) -> list[Act]:
    """Úsek ~40–90 s z náhodných kousků; začíná i končí stáním v u = HOME čelem doprava."""
    acts: list[Act] = [Act("stand", rng.uniform(0.6, 1.4), HOME, HOME)]
    st = {"u": HOME, "f": 1}

    def face(d_: int) -> None:
        if d_ != st["f"]:
            acts.append(Act("turn", 0.5, st["u"], st["u"]))
            st["f"] = d_

    def go(u_t: float) -> None:                           # dojít na místo (s otočkou, když je potřeba)
        u_t = min(0.78, max(0.22, u_t))
        if abs(u_t - st["u"]) < 0.01:
            return
        face(1 if u_t > st["u"] else -1)
        acts.append(Act("walk", abs(u_t - st["u"]) / WALK * rng.uniform(0.9, 1.15), st["u"], u_t))
        st["u"] = u_t

    def here(kind: str, dur: float, **ex) -> None:
        acts.append(Act(kind, dur, st["u"], st["u"], ex))

    if magic:                                             # 3× za vysílání: vlevo od středu vyčaruje nápis nad věncem
        go(0.23)
        face(1)
        here("magic", 10.0)
        here("wave", 2.2)
    else:
        menu = ["wave", "balance", "hop", "sit", "stumble", "dance", "juggle", "look", "slide", "swing", "nap"]
        weights = [3, 3, 2, 2, 2, 2, 2, 2, 2, 2, 1]
        napped = False                                # 17. 12. (Jakub): delší odpočinek uprostřed věnce zrušen
        for n_ in range(rng.randint(3, 5)):
            k = rng.choices(menu, weights)[0]
            if k == "nap" and napped:
                k = "wave"
            if k == "slide":                              # sjezd z kopce do prostředka (z vyšší strany)
                start = rng.choice((0.26, 0.74))
                go(start)
                to = 0.5 + (0.08 if start > 0.5 else -0.08) * rng.random()
                face(1 if to > st["u"] else -1)
                acts.append(Act("slide", 2.2, st["u"], to))
                st["u"] = to
                continue
            go(rng.uniform(0.4, 0.6) if k in ("swing", "balance") else rng.uniform(0.25, 0.75))
            if k == "wave":
                here("wave", rng.uniform(2.0, 3.0))
            elif k == "balance":
                here("balance", rng.uniform(3.2, 4.5))
            elif k == "hop":
                here("hop", rng.uniform(1.8, 2.6), n=rng.choice((2, 3)))
            elif k == "sit":
                here("sit", rng.uniform(5.0, 8.0), wave=rng.random() < 0.6)
            elif k == "stumble":
                here("stumble", 2.6)
            elif k == "dance":
                here("dance", rng.uniform(3.0, 4.5))
            elif k == "juggle":
                here("juggle", rng.uniform(3.6, 5.0))
            elif k == "look":
                here("look", rng.uniform(2.0, 3.0))
            elif k == "swing":
                here("swing", rng.uniform(5.0, 6.5))
            elif k == "nap":
                here("nap", rng.uniform(8.0, 12.0))
                here("stretch", 2.0)
                napped = True
    go(HOME)
    face(1)
    acts.append(Act("stand", rng.uniform(0.8, 1.6), HOME, HOME))
    return acts


def gen_timed(rng: random.Random, d: float) -> list[Act]:
    """Úsek přesně d sekund (výplň před naplánovanou scénou): náhodné kousky na věnci, končí v HOME čelem doprava."""
    acts: list[Act] = []
    st = {"u": HOME, "f": 1, "t": 0.0}

    def add(a: Act) -> None:
        acts.append(a)
        st["t"] += a.dur

    def back(u_: float) -> float:
        return abs(u_ - HOME) / WALK + 1.0
    # 17. 12. (Jakub): scény jsou po ~minutě, výplň je skoro všude – proto umí i sjezd z kopce a šlofík
    menu = [("wave", 2.4), ("balance", 3.8), ("hop", 2.2), ("sit", 6.0), ("stumble", 2.6), ("dance", 3.8),
            ("juggle", 4.2), ("look", 2.4), ("swing", 5.5), ("slide", 2.2), ("nap", 12.0)]
    weights = [3, 3, 2, 2, 2, 2, 2, 2, 2, 2, 1]
    napped = False
    for _ in range(40):
        kind, kd = rng.choices(menu, weights)[0]
        if kind == "nap" and napped:
            continue
        if kind == "slide":
            u_t = rng.choice((0.26, 0.74))
        else:
            u_t = rng.uniform(0.4, 0.6) if kind in ("swing", "balance") else rng.uniform(0.25, 0.75)
        to = 0.5 + (0.08 if u_t > 0.5 else -0.08) * rng.random() if kind == "slide" else u_t
        cost = abs(u_t - st["u"]) / WALK + 1.0 + kd + (1.0 if kind == "slide" else 0.0)
        if st["t"] + cost + back(to) > d - 0.8:
            if d - st["t"] - back(st["u"]) < 3:
                break
            continue
        if abs(u_t - st["u"]) > 0.01:
            f_ = 1 if u_t > st["u"] else -1
            if f_ != st["f"]:
                add(Act("turn", 0.5, st["u"], st["u"]))
                st["f"] = f_
            add(Act("walk", abs(u_t - st["u"]) / WALK, st["u"], u_t))
            st["u"] = u_t
        if kind == "slide":                               # sjezd z kopce do prostředka (z vyšší strany)
            f_ = 1 if to > st["u"] else -1
            if f_ != st["f"]:
                add(Act("turn", 0.5, st["u"], st["u"]))
                st["f"] = f_
            add(Act("slide", kd, st["u"], to))
            st["u"] = to
            continue
        if kind == "nap":
            add(Act("nap", kd - 2.0, st["u"], st["u"]))
            add(Act("stretch", 2.0, st["u"], st["u"]))
            napped = True
            continue
        ex = {"n": 2} if kind == "hop" else ({"wave": True} if kind == "sit" else {})
        add(Act(kind, kd, st["u"], st["u"], ex))
    if abs(st["u"] - HOME) > 0.01:
        if st["f"] != -1:
            add(Act("turn", 0.5, st["u"], st["u"]))
            st["f"] = -1
        add(Act("walk", abs(st["u"] - HOME) / WALK, st["u"], HOME))
    if st["f"] != 1:
        add(Act("turn", 0.5, HOME, HOME))
    add(Act("stand", max(0.3, d - st["t"]), HOME, HOME))
    return acts


def pose_at(t: float, acts: list[Act], path: Path) -> tuple[Pose, float, float, dict]:
    """Póza, bod nohou (x, y) a efekty (nápis, zavěšení) v čase t (s) od začátku úseku."""
    total = sum(a.dur for a in acts)
    t = min(max(t, 0.0), total - 1e-6)
    facing = 1
    for a in acts:
        if t < a.dur:
            break
        if a.kind == "turn":
            facing = -facing
        if a.kind in ("walk", "slide") and a.u1 != a.u0:
            facing = 1 if a.u1 > a.u0 else -1
        t -= a.dur
    q = t / a.dur
    p = Pose(facing=facing)
    fx: dict = {}
    u = a.u0
    if a.kind == "walk":
        p.facing = 1 if a.u1 >= a.u0 else -1
        u = a.u0 + (a.u1 - a.u0) * q
        ph = t * 2 * math.pi * 1.8                        # krok ~1,8 Hz
        p.leg_l, p.leg_r = 28 * math.sin(ph), -28 * math.sin(ph)
        p.arm_l, p.arm_r = 12 - 22 * math.sin(ph), 12 + 22 * math.sin(ph)
        p.lift = 1.6 * abs(math.sin(ph))
        p.hat = 0.6 * math.sin(ph - 0.8)
        p.tilt = 4 * p.facing
    elif a.kind == "stand":
        p.arm_l, p.arm_r = 12, 12
        p.lift = 0.6 * abs(math.sin(t * 2.2))
    elif a.kind == "wave":                               # mávání divákům
        p.arm_r = 140 + 22 * math.sin(t * 2 * math.pi * 2.4)
        p.arm_l = 12
        p.hat = 0.25 * math.sin(t * 6)
        p.mouth = "o" if int(t * 3) % 3 == 0 else "smile"
    elif a.kind == "balance":                            # balancování s rozpaženýma rukama
        w = math.sin(t * 2 * math.pi * 0.9) * (6 + 10 * math.sin(math.pi * q))
        p.tilt = w
        p.arm_l, p.arm_r = 92 + w * 1.5, 92 - w * 1.5
        p.leg_l, p.leg_r = 8, -8
        p.hat = -w / 14
        p.mouth = "o"
    elif a.kind == "hop":                                # poskoky
        n = a.extra.get("n", 2)
        ph = (q * n) % 1.0
        p.lift = 18 * math.sin(math.pi * ph)
        p.squash = 0.84 if ph < 0.08 or ph > 0.92 else 1.0
        p.arm_l, p.arm_r = 150, 150 if ph < 0.5 else 125
        p.leg_l, p.leg_r = -12 * math.sin(math.pi * ph), 18 * math.sin(math.pi * ph)
        p.hat = -0.8 * math.sin(2 * math.pi * ph)
    elif a.kind == "sit":                                # sedí a houpe nohama, občas zamává
        p.sit = 1.0
        sw = math.sin(t * 2 * math.pi * 1.1)
        p.leg_l, p.leg_r = 18 * sw, -18 * sw
        p.arm_l, p.arm_r = 25, 30
        if a.extra.get("wave") and 0.35 < q < 0.6:
            p.arm_r = 140 + 20 * math.sin(t * 15)
    elif a.kind == "rest":                               # delší posezení uprostřed věnce: pohupuje nohama,
        p.sit = 1.0                                      # mrká, rozhlédne se, občas zamává
        amp = 10 + 8 * math.sin(t * 0.35)
        sw = math.sin(t * 2 * math.pi * 0.7)
        p.leg_l, p.leg_r = amp * sw, -amp * sw
        p.arm_l, p.arm_r = 25, 30
        p.hat = 0.3 * math.sin(t * 1.3)
        p.tilt = 2 * math.sin(t * 0.8)
        if (t % 4.3) < 0.15:                              # mrknutí
            p.eyes = 0.0
        cyc = t % 16.0
        if 6.0 < cyc < 8.2:                              # zamává
            p.arm_r = 140 + 20 * math.sin(t * 15)
            p.mouth = "o" if int(t * 3) % 2 else "smile"
        elif 11.0 < cyc < 13.5:                          # rozhlédne se na druhou stranu
            p.facing = -facing
    elif a.kind == "turn":
        p.facing = facing if q > 0.5 else -facing
        p.lift = 4 * math.sin(math.pi * q)
    elif a.kind == "stumble":                            # zakopne, málem spadne, srovná se
        w = 28 * math.sin(math.pi * min(1.0, q * 1.6)) * math.exp(-2 * q) * math.sin(q * 18)
        p.tilt = w
        p.arm_l, p.arm_r = 115 + w, 125 - w
        p.leg_l, p.leg_r = 20 * math.sin(q * 12), -14
        p.mouth = "o"
        p.hat = -w / 12
    elif a.kind == "nap":                                # šlofík vsedě se „Zzz“
        p.sit = 1.0
        p.tilt = -8 + 2 * math.sin(t * 1.4)
        p.leg_l, p.leg_r = 6, -6
        p.arm_l, p.arm_r = 18, 22
        p.eyes = 0.0
        p.zzz = (t / 2.2) % 1.0
        p.hat = 0.5
    elif a.kind == "stretch":                            # protáhne se po spánku
        e = math.sin(math.pi * q)
        p.arm_l, p.arm_r = 15 + 145 * e, 15 + 145 * e
        p.lift = 2 * e
        p.mouth = "o"
    elif a.kind == "dance":                              # tanec: střídavé výkopy, ruce nahoru/dolů
        ph = t * 2 * math.pi * 2.0
        p.lift = 5 * abs(math.sin(ph))
        p.leg_l, p.leg_r = 35 * max(0.0, math.sin(ph)), -35 * max(0.0, -math.sin(ph))
        p.arm_l, p.arm_r = 90 + 60 * math.sin(ph), 90 - 60 * math.sin(ph)
        p.tilt = 6 * math.sin(ph / 2)
        p.hat = math.sin(ph)
        p.mouth = "o" if math.sin(ph) > 0.6 else "smile"
    elif a.kind == "juggle":                             # žonglování se třemi sněhovými koulemi
        p.arm_l = 60 + 25 * math.sin(t * 2 * math.pi * 1.6)
        p.arm_r = 60 - 25 * math.sin(t * 2 * math.pi * 1.6)
        balls = []
        for i in range(3):
            ph = (t * 0.8 + i / 3) % 1.0
            bx = -12 + 24 * ph * 2 if ph < 0.5 else 12 - 24 * (ph - 0.5) * 2
            by = -36 - 26 * math.sin(math.pi * ((ph * 2) % 1.0))
            balls.append((bx, by, 2.6, SNOW + (255,)))
        p.props = tuple(balls)
        p.mouth = "o"
    elif a.kind == "look":                               # rozhlíží se s rukou nad očima
        p.arm_r = 160
        p.facing = facing if int(t / 0.8) % 2 == 0 else -facing
        p.tilt = 3 * math.sin(t * 3)
    elif a.kind == "slide":                              # sjede po věnci (z kopce), ruce nahoru
        u = a.u0 + (a.u1 - a.u0) * q * q
        p.facing = 1 if a.u1 > a.u0 else -1
        p.leg_l, p.leg_r = 25, -10
        p.arm_l, p.arm_r = 150, 160
        p.squash = 0.9
        p.mouth = "o"
        p.hat = -min(1.0, q * 2)
    elif a.kind == "swing":                              # zavěsí se pod věnec a zhoupne se
        A = 26 * (1 - 0.5 * q) * min(1.0, q * 5) * min(1.0, (1 - q) * 5)
        th = A * math.sin(t * 2 * math.pi * 0.75)
        p.arm_l, p.arm_r = 172, 172
        p.leg_l, p.leg_r = 10 * math.sin(t * 5), -10 * math.sin(t * 5)
        p.tilt = th
        p.mouth = "o" if abs(th) > 16 else "smile"
        p.hat = -th / 20
        fx["hang"] = (q, th)
    elif a.kind == "magic":                              # vyčaruje VESELÉ VÁNOCE
        if q < 0.12:                                     # nápřah
            p.arm_r = 60 + 110 * (q / 0.12)
            p.arm_l = 20
        elif q < 0.62:                                   # kouzlí: točí rukou, jiskry nad hlavou
            ph = t * 2 * math.pi * 1.4
            p.arm_r, p.arm_l = 150 + 20 * math.sin(ph), 40 + 15 * math.cos(ph)
            p.lift = 2 * abs(math.sin(ph))
            p.mouth = "o"
            p.props = tuple((8 * math.cos(ph + i * 2.1), -52 + 6 * math.sin(ph * 1.3 + i), 1.4,
                             (255, 230, 120, 230)) for i in range(3))
        else:                                            # radost
            ph = t * 2 * math.pi * 2.0
            p.arm_l, p.arm_r = 150, 150
            p.lift = 6 * abs(math.sin(ph))
        fx["magic"] = t
    x, y, slope = path.at(u)
    if "hang" in fx:                                     # ruce na věnci, tělo visí pod ním (kyvadlo)
        q_, th = fx["hang"]
        hang = min(1.0, q_ * 6, (1 - q_) * 6)            # slézání dolů / vyskočení zpátky nahoru
        y += 45 * path.scale * hang * math.cos(math.radians(th))
        x -= 40 * path.scale * hang * math.sin(math.radians(th))
    elif a.kind not in ("balance", "stumble"):
        p.tilt += slope * 0.6
    return p, x, y, fx


TEXT = "VESELÉ VÁNOCE"


def draw_magic_text(fr: Image.Image, t: float, cx: float, cy: float, scale: float, seed: int = 5) -> None:
    """Nápis po písmenech (každé s jiskřičkami), pak drží a rozplyne se. t = čas od začátku kouzla (s)."""
    d = ImageDraw.Draw(fr)
    fnt = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), round(30 * scale))
    widths = [d.textlength(c, font=fnt) for c in TEXT]
    sp = 2 * scale
    total_w = sum(widths) + sp * (len(TEXT) - 1)
    x = cx - total_w / 2
    t0, step, hold_to, end = 1.3, 0.28, 8.6, 10.0
    rnd = random.Random(seed)
    for i, c in enumerate(TEXT):
        ti = t - (t0 + i * step)
        if ti < 0 or c == " " or t >= end:
            x += widths[i] + sp
            continue
        a = min(1.0, ti / 0.25)
        if t > hold_to:
            a *= max(0.0, 1 - (t - hold_to) / (end - hold_to))
        s_ = 1.0 + 0.6 * max(0.0, 1 - ti / 0.25)          # písmeno naskočí trochu větší
        f2 = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), max(6, round(30 * scale * s_)))
        wy = math.sin(t * 3 + i * 0.6) * 1.5 * scale     # jemné vlnění
        col = (214, 40, 48, round(255 * a)) if i % 2 == 0 else (230, 170, 40, round(255 * a))
        d.text((x + widths[i] / 2, cy + wy), c, font=f2, anchor="mm", fill=col,
               stroke_width=max(1, round(2 * scale)), stroke_fill=(255, 255, 255, round(235 * a)))
        if ti < 0.6:                                      # jiskřičky při objevení písmena
            for _ in range(6):
                ang = rnd.uniform(0, 2 * math.pi)
                r_ = (4 + 22 * ti) * scale
                px, py = x + widths[i] / 2 + r_ * math.cos(ang), cy + r_ * math.sin(ang)
                al = round(255 * (1 - ti / 0.6))
                d.ellipse([px - 1.6 * scale, py - 1.6 * scale, px + 1.6 * scale, py + 1.6 * scale],
                          fill=(255, 236, 150, al))
        x += widths[i] + sp
    if hold_to < t < end:                                 # rozplynutí: jiskry stoupají
        ph = (t - hold_to) / (end - hold_to)
        for _ in range(26):
            px = cx - total_w / 2 + rnd.uniform(0, total_w)
            py = cy - ph * rnd.uniform(10, 40) * scale
            al = round(200 * (1 - ph))
            d.ellipse([px - 1.4 * scale, py - 1.4 * scale, px + 1.4 * scale, py + 1.4 * scale], fill=(255, 236, 150, al))


def render_segment(out: str, acts: list[Act], path: Path, box: tuple[int, int, int, int], scale: float = 1.0,
                   fps: int = FPS, ffmpeg: str = "ffmpeg", cache: dict | None = None) -> float:
    """Jeden úsek jako průhledné video (qtrle .mov) pro oblast box = (x, y, w, h) výstupu. Vrátí délku (s)."""
    total = sum(a.dur for a in acts)
    bx, by, bw, bh = box
    n = max(1, round(total * fps))
    proc = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{bw}x{bh}",
                             "-r", str(fps), "-i", "-", "-c:v", "qtrle", out], stdin=subprocess.PIPE)
    cache = {} if cache is None else cache
    path.scale = scale
    mid = path.at(0.5)
    for i in range(n):
        p, x, y, fx = pose_at(i / fps, acts, path)
        key = tuple(round(v, 1) if isinstance(v, float) else v for v in p.__dict__.values())
        if key not in cache:
            if len(cache) > 4000:
                cache.clear()
            cache[key] = draw_elf(p, scale)
        im, (ax, ay) = cache[key]
        fr = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        if "magic" in fx:                                 # nápis nad věncem uprostřed (pod ním je video / pruh duelu)
            draw_magic_text(fr, fx["magic"], mid[0] - bx, mid[1] - by - 44 * scale, scale)   # střed věnce
        lay = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        lay.paste(im, (round(x - bx - ax), round(y - by - ay)))
        fr = Image.alpha_composite(fr, lay)
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    proc.wait()
    return n / fps


# ---------------------------------------------------------------- sněhulák (16. 12. 2026, Jakub)
# Jednou za čas skřítek postaví sněhuláka. Při duelu (okna jsou pod věncem a nahoře mají sněhovou čepici) seskočí
# z věnce na sníh, vyválí dvě koule, zvedne je na sebe, hlavu a doplňky vyčaruje, zamávají, skřítek vyskočí zpátky
# na věnec a sněhulák se po chvíli rozpadne – kusy padají dolů přes obraz. U jednoho vysílání (věnec visí přes
# obraz) sněhuláka vyčaruje přímo na věnci. Scéna je samostatné průhledné video přes celou výšku obrazu, v pásu se
# skřítkem mezitím běží prázdný úsek.
SNOW_SHADE = (206, 220, 240)
SNOW_EDGE = (160, 182, 210)
COAL = (34, 34, 40)
CARROT = (238, 128, 36)
STICK = (110, 70, 36)
HAT = (30, 30, 36)


def _pop(t: float, t0: float, d: float = 0.35) -> float:
    """Měřítko při objevení: 0 → 1,18 → 1 (t od začátku fáze)."""
    if t < t0:
        return 0.0
    q = (t - t0) / d
    if q >= 1:
        return 1.0
    return 1.18 * math.sin(q * math.pi / 2) if q < 0.7 else 1.18 - 0.18 * (q - 0.7) / 0.3


class Snowman:
    """Rozměry a kreslení sněhuláka. Souřadnice: střed spodní koule x = 0, spodek = 0, nahoru záporně (× scale)."""

    def __init__(self, scale: float):
        self.k = scale
        self.r = (14.5 * scale, 11.0 * scale, 8.2 * scale)
        r1, r2, r3 = self.r
        self.c = (-r1, -r1 - (r1 + r2) * 0.8, -r1 - (r1 + r2) * 0.8 - (r2 + r3) * 0.8)   # středy koulí (y)
        self._balls: dict = {}

    def ball(self, r: float) -> Image.Image:
        """Koule se stínem vpravo dole a jemným obrysem; obrázek (2r+4)², střed uprostřed."""
        r = max(1.0, round(r * 2) / 2)
        if r not in self._balls:
            S_ = SS
            n = int((2 * r + 4) * S_)
            im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            c = n / 2
            R = r * S_
            d.ellipse([c - R - 0.8 * S_, c - R - 0.8 * S_, c + R + 0.8 * S_, c + R + 0.8 * S_], fill=SNOW_EDGE + (200,))
            d.ellipse([c - R, c - R, c + R, c + R], fill=SNOW_SHADE + (255,))
            o, R2 = 0.12 * R, 0.9 * R
            d.ellipse([c - o - R2, c - o - R2, c - o + R2, c - o + R2], fill=SNOW + (255,))
            self._balls[r] = im.resize((n // S_, n // S_), Image.LANCZOS)
        return self._balls[r]

    def draw(self, parts: dict, wave: float = 0.0) -> tuple[Image.Image, tuple[int, int]]:
        """parts: název → měřítko (0 = není, 1 = celé). Vrací (obrázek, bod spodku uprostřed)."""
        k, S_ = self.k, SS
        W, H = round(90 * k), round(110 * k)
        im = Image.new("RGBA", (W * S_, H * S_), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        ox, oy = W / 2, H - 6 * k

        def P(x, y):
            return ((ox + x) * S_, (oy + y) * S_)

        def circ(x, y, r, col):
            (cx, cy), R = P(x, y), r * S_
            d.ellipse([cx - R, cy - R, cx + R, cy + R], fill=col)

        r1, r2, r3 = self.r
        c1, c2, c3 = self.c
        hx = 0.0
        # paže (za tělem), pravá může mávat
        a_ = parts.get("arms", 0)
        if a_:
            for side, ang in ((-1, 205.0), (1, -25.0 - wave)):
                L = 17 * k * a_
                b = (side * r2 * 0.8, c2 - r2 * 0.15)
                rad = math.radians(ang)
                e = (b[0] + L * math.cos(rad), b[1] + L * math.sin(rad))
                d.line([P(*b), P(*e)], fill=STICK, width=max(1, round(1.8 * k * S_)))
                m = (b[0] + (e[0] - b[0]) * 0.7, b[1] + (e[1] - b[1]) * 0.7)
                f_ = (m[0] + 5 * k * math.cos(rad - side * 0.9), m[1] + 5 * k * math.sin(rad - side * 0.9))
                d.line([P(*m), P(*f_)], fill=STICK, width=max(1, round(1.3 * k * S_)))
        for name, cy, r in (("base", c1, r1), ("mid", c2, r2), ("head", c3, r3)):
            sc = parts.get(name, 0)
            if sc:
                bi = self.ball(r * sc)
                bw = bi.width * S_
                big = bi.resize((bw, bw), Image.LANCZOS)
                x_, y_ = P(0, cy + (r - r * sc) if name == "base" else cy)
                im.alpha_composite(big, (round(x_ - bw / 2), round(y_ - bw / 2)))
        sc = parts.get("scarf", 0)
        if sc:                                            # červená šála s pruhy a visícím koncem
            y0 = c2 - r2 * 0.78
            w_ = r2 * 0.95 * sc
            d.rounded_rectangle([*P(-w_, y0 - 2.4 * k), *P(w_, y0 + 2.4 * k)], radius=2 * k * S_, fill=RED)
            d.polygon([P(r2 * 0.3, y0), P(r2 * 0.75, y0 + 1 * k), P(r2 * 0.85, y0 + 11 * k * sc),
                       P(r2 * 0.45, y0 + 10 * k * sc)], fill=RED_D)
            for q in (-0.45, 0.1):
                d.line([P(w_ * q, y0 - 2.2 * k), P(w_ * q, y0 + 2.2 * k)], fill=GREEN_L, width=max(1, round(1.2 * k * S_)))
        e_ = parts.get("eyes", 0)
        if e_:
            for ex in (-2.6, 2.6):
                circ(hx + ex * k, c3 - 1.6 * k, 1.15 * k * e_, COAL)
        n_ = parts.get("nose", 0)
        if n_:
            d.polygon([P(hx - 0.2 * k, c3 - 0.2 * k - 1.3 * k), P(hx + 9.5 * k * n_, c3 + 0.6 * k),
                       P(hx - 0.2 * k, c3 + 1.2 * k)], fill=CARROT)
        m_ = parts.get("mouth", 0)
        if m_:
            for i in range(5):
                a = math.radians(30 + i * 30)
                circ(hx + 3.6 * k * math.cos(a), c3 + 2.0 * k + 1.6 * k * math.sin(a), 0.65 * k * m_, COAL)
        b_ = parts.get("buttons", 0)
        if b_:
            for cy in (c2 + r2 * 0.05, c2 + r2 * 0.5, c1 - r1 * 0.35):
                circ(0, cy, 1.25 * k * b_, COAL)
        h_ = parts.get("hat", 0)
        if h_:                                            # cylindr s červenou stuhou, trochu nakřivo
            top = c3 - r3 * 0.75
            bw_, cw_, ch_ = 9.5 * k * h_, 6.2 * k * h_, 10 * k * h_
            pts = [(-bw_, top), (bw_, top), (bw_, top - 1.8 * k), (cw_, top - 1.8 * k), (cw_ - 0.6 * k, top - ch_),
                   (-cw_ + 0.6 * k, top - ch_), (-cw_, top - 1.8 * k), (-bw_, top - 1.8 * k)]
            rot = [_rot(x, y, 0, top, 8) for x, y in pts]
            d.polygon([P(x, y) for x, y in rot], fill=HAT)
            band = [_rot(x, y, 0, top, 8) for x, y in ((cw_, top - 1.8 * k), (-cw_, top - 1.8 * k),
                                                         (-cw_ + 0.1 * k, top - 4.2 * k), (cw_ - 0.1 * k, top - 4.2 * k))]
            d.polygon([P(x, y) for x, y in band], fill=RED)
        img = im.resize((W, H), Image.LANCZOS)
        return img, (round(ox), round(oy))

    def pieces(self, rng: random.Random, parts_img) -> list[dict]:
        """Kusy po rozpadu: úlomky koulí, uhlíky, mrkev, klobouk, větvičky, šála + sněhový prach. Pozice vůči
        spodku sněhuláka; v = počáteční rychlost (px/s), w = otáčení (°/s)."""
        k = self.k
        out = []
        for (cy, r) in zip(self.c, self.r):
            for j in range(5 if r > 10 * k else 4):
                a = j * 2 * math.pi / 5 + rng.uniform(-0.4, 0.4)
                rr = r * rng.uniform(0.5, 0.64)
                out.append({"img": self.ball(rr), "x": math.cos(a) * r * 0.5, "y": cy + math.sin(a) * r * 0.5,
                            "vx": math.cos(a) * rng.uniform(30, 90), "vy": rng.uniform(-160, -40),
                            "w": rng.uniform(-200, 200)})
        for name, x, y in parts_img:
            out.append({"img": name, "x": x, "y": y, "vx": rng.uniform(-70, 70), "vy": rng.uniform(-220, -80),
                        "w": rng.uniform(-420, 420)})
        for _ in range(40):                                # prach
            a = rng.uniform(0, 2 * math.pi)
            out.append({"dot": rng.uniform(0.8, 2.0) * k, "x": rng.uniform(-14, 14) * k,
                        "y": self.c[1] + rng.uniform(-30, 20) * k,
                        "vx": math.cos(a) * rng.uniform(20, 120), "vy": math.sin(a) * rng.uniform(20, 120) - 80,
                        "w": 0})
        return out

    def item(self, name: str) -> tuple[Image.Image, float, float]:
        """Doplněk jako samostatný obrázek pro rozpad: (obrázek, x, y středu vůči spodku sněhuláka)."""
        full, (ax, ay) = self.draw({name: 1.0})
        bb = full.getbbox() or (0, 0, 1, 1)
        im = full.crop(bb)
        return im, (bb[0] + bb[2]) / 2 - ax, (bb[1] + bb[3]) / 2 - ay


def _comp(fr: Image.Image, im: Image.Image, x: int, y: int) -> None:
    """alpha_composite s ořezem (kusy mohou vylétnout mimo oblast)."""
    x0, y0 = max(0, -x), max(0, -y)
    x1, y1 = min(im.width, fr.width - x), min(im.height, fr.height - y)
    if x1 <= x0 or y1 <= y0:
        return
    if (x0, y0, x1, y1) != (0, 0, im.width, im.height):
        im = im.crop((x0, y0, x1, y1))
    fr.alpha_composite(im, (x + x0, y + y0))


def _sparkles(fr: Image.Image, cx: float, cy: float, t: float, scale: float, seed: int, n: int = 8) -> None:
    """Zlaté jiskřičky rozlétající se od bodu (t = 0 … 0,6 s)."""
    if not 0 <= t < 0.6:
        return
    d = ImageDraw.Draw(fr)
    rnd = random.Random(seed)
    for _ in range(n):
        a = rnd.uniform(0, 2 * math.pi)
        r_ = (3 + 26 * t) * scale * rnd.uniform(0.7, 1.2)
        px, py = cx + r_ * math.cos(a), cy + r_ * math.sin(a)
        al = round(255 * (1 - t / 0.6))
        rr = 1.7 * scale
        d.ellipse([px - rr, py - rr, px + rr, py + rr], fill=(255, 232, 130, al))


def render_snowman(out: str, path: Path, box: tuple[int, int, int, int], mode: str, ledge_y: float,
                   fall_to: float, scale: float = 1.4, fps: int = FPS, ffmpeg: str = "ffmpeg", seed: int = 7,
                   x_lim: tuple[float, float] | None = None, cache: dict | None = None) -> float:
    """Scéna se sněhulákem jako průhledné video pro oblast box. mode = "ledge" (seskočí na sníh okna duelu,
    ledge_y = povrch sněhu) nebo "magic" (vyčaruje ho na věnci). Začíná i končí jako běžné úseky (stání v HOME
    čelem doprava). Vrátí délku (s)."""
    k = scale
    path.scale = scale
    rng = random.Random(seed)
    sm = Snowman(k)
    r1, r2, r3 = sm.r
    span = path.x1 - path.x0
    ph: list[tuple[str, float, dict]] = []              # (fáze, délka, data)

    def u_of(x):
        return (x - path.x0) / span

    # ---- rozvržení
    if mode == "ledge":
        uj = 0.44
        xc, yc, _ = path.at(uj)
        xl = xc + 22 * k
        xs = xl + 80 * k
        if x_lim:                                         # sněhulák i skřítek musí stát na okně
            shift = min(0.0, x_lim[1] - 20 * k - (xs + r1)) + max(0.0, x_lim[0] + 26 * k - xl)
            xl, xs = xl + shift, xs + shift
            uj = min(0.7, max(0.25, u_of(xl - 22 * k)))
            xc, yc, _ = path.at(uj)
        ys = ledge_y + 2
        ex_after = xs - r1 - 7 * k                        # skřítek za první koulí
        x2 = xs - r1 - 64 * k
        xb2 = xs - r1 - r2 - 1
        ex_roll2 = xb2 - r2 - 7 * k
        lift_x0, lift_x1 = ex_roll2, xs - r1 - 17 * k
        up_x = lift_x1 - 6 * k
        u_back = min(0.75, max(0.22, u_of(up_x)))
        ledge_speed = WALK * span
        ph += [("stand", 0.8, {}), ("walk", abs(uj - HOME) / WALK, {"u0": HOME, "u1": uj}),
               ("peek", 1.3, {"u": uj}), ("jump", 0.9, {"a": path.at(uj)[:2], "b": (xl, ys), "h": 22 * k}),
               ("land", 0.3, {"x": xl}),
               ("roll", 3.2, {"b0": xl + 10 * k, "b1": xs, "r": r1, "ball": 1}),
               ("lturn", 0.5, {"x": ex_after, "f": -1}),
               ("lwalk", abs(ex_after - x2) / ledge_speed, {"x0": ex_after, "x1": x2}),
               ("lturn", 0.5, {"x": x2, "f": 1}),
               ("roll", 2.2, {"b0": x2 + 10 * k, "b1": xb2, "r": r2, "ball": 2}),
               ("lift", 1.5, {}),
               ("make", 3.6, {}), ("happy", 1.6, {}), ("wave", 2.8, {}),
               ("jump", 1.0, {"a": None, "b": path.at(u_back)[:2], "h": 30 * k, "up": True}),
               ("land", 0.3, {"u": u_back}),
               ("sit", 5.0, {"u": u_back}), ("wobble", 0.9, {"u": u_back}), ("fall", 3.0, {"u": u_back}),
               ("shrug", 1.4, {"u": u_back}), ("turn", 0.5, {"u": u_back, "f": -1}),
               ("walk", abs(u_back - HOME) / WALK, {"u0": u_back, "u1": HOME}), ("turn", 0.5, {"u": HOME, "f": 1}),
               ("stand", 1.0, {})]
    else:
        us = 0.63
        xs, ys, _ = path.at(us)
        ys += 1
        um = 0.37
        ph += [("stand", 0.8, {}), ("walk", (um - HOME) / WALK, {"u0": HOME, "u1": um}),
               ("conjure", 4.8, {"u": um}), ("happyc", 1.6, {"u": um}),
               ("walk", (0.5 - um) / WALK, {"u0": um, "u1": 0.5}), ("wavec", 2.8, {"u": 0.5}),
               ("dance", 3.0, {"u": 0.5}), ("wobble", 0.9, {"u": 0.5}), ("fall", 3.0, {"u": 0.5}),
               ("shrug", 1.4, {"u": 0.5}), ("turn", 0.5, {"u": 0.5, "f": -1}),
               ("walk", (0.5 - HOME) / WALK, {"u0": 0.5, "u1": HOME}), ("turn", 0.5, {"u": HOME, "f": 1}),
               ("stand", 1.0, {})]
    total = sum(d_ for _, d_, _ in ph)
    # časy objevení dílů ve fázi make / conjure
    if mode == "ledge":
        pops = {"head": 0.9, "eyes": 1.4, "nose": 1.65, "mouth": 1.9, "buttons": 2.1, "arms": 2.35, "scarf": 2.7,
                "hat": 3.0}
    else:
        pops = {"base": 0.9, "mid": 1.4, "head": 1.9, "eyes": 2.4, "nose": 2.65, "mouth": 2.9, "buttons": 3.1,
                "arms": 3.35, "scarf": 3.7, "hat": 4.0}
    items = {n: sm.item(n) for n in ("hat", "nose", "scarf", "arms")}
    fall_pieces = sm.pieces(rng, [(n, it[1], it[2]) for n, it in items.items()])
    for pc in fall_pieces:
        if isinstance(pc.get("img"), str):
            pc["img"] = items[pc["img"]][0]
    G = 620.0

    bx, by, bw, bh = box
    n = max(1, round(total * fps))
    proc = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{bw}x{bh}",
                             "-r", str(fps), "-i", "-", "-c:v", "qtrle", out], stdin=subprocess.PIPE)
    cache = {} if cache is None else cache
    sm_cache: dict = {}
    facing = 1
    starts, acc = [], 0.0
    for name, d_, _ in ph:
        starts.append(acc)
        acc += d_
    full_parts = {n_: 1.0 for n_ in ("base", "mid", "head", "eyes", "nose", "mouth", "buttons", "arms", "scarf", "hat")}
    for fi in range(n):
        T = min(fi / fps, total - 1e-6)
        j = max(i for i, s0 in enumerate(starts) if s0 <= T)
        name, dur, dat = ph[j]
        t = T - starts[j]
        q = t / dur
        # stav sněhuláka
        parts: dict = {}
        loose: list[tuple[float, float, float]] = []     # volné koule (x, y středu, r)
        spark: list[tuple[float, float, float, int]] = []
        wave_a, tilt_s, falling = 0.0, 0.0, None
        names = [p_[0] for p_ in ph]
        i_make = names.index("make" if mode == "ledge" else "conjure")
        i_fall = names.index("fall")
        if mode == "ledge" and j < i_fall:
            i_roll2 = [i for i, p_ in enumerate(ph) if p_[0] == "roll"][1]
            i_lift = names.index("lift")
            if j > [i for i, p_ in enumerate(ph) if p_[0] == "roll"][0]:
                parts["base"] = 1.0
            if j > i_lift:
                parts["mid"] = 1.0
        if j == i_make:
            for nm, t0 in pops.items():
                if (v := _pop(t, t0)) > 0:
                    parts[nm] = v
                if 0 <= t - t0 < 0.6:
                    cy_ = {"base": sm.c[0], "mid": sm.c[1]}.get(nm, sm.c[2])
                    spark.append((xs, ys + cy_, t - t0, sum(map(ord, nm))))
        elif i_make < j < i_fall:
            parts = dict(full_parts)
        if j > i_make and j < i_fall:
            if name in ("wave", "wavec"):
                wave_a = 55 * math.sin(math.pi * min(1.0, q * 1.2)) * (0.6 + 0.4 * math.sin(t * 9))
            if name == "wobble":
                parts = dict(full_parts)
                tilt_s = 7 * math.sin(t * 22) * q
        if j == i_fall:
            falling = t
        # póza skřítka
        p = Pose(facing=facing)
        ex = ey = None
        u = None
        if name == "stand":
            u = HOME
            p.arm_l, p.arm_r = 12, 12
            p.lift = 0.6 * abs(math.sin(t * 2.2))
        elif name == "walk":
            u0, u1 = dat["u0"], dat["u1"]
            u = u0 + (u1 - u0) * q
            p.facing = facing = 1 if u1 >= u0 else -1
            ph_ = t * 2 * math.pi * 1.8
            p.leg_l, p.leg_r = 28 * math.sin(ph_), -28 * math.sin(ph_)
            p.arm_l, p.arm_r = 12 - 22 * math.sin(ph_), 12 + 22 * math.sin(ph_)
            p.lift, p.hat, p.tilt = 1.6 * abs(math.sin(ph_)), 0.6 * math.sin(ph_ - 0.8), 4 * p.facing
        elif name == "peek":                              # nakloní se a kouká dolů na sníh
            u = dat["u"]
            e = math.sin(math.pi * min(1.0, q * 1.5)) if q < 0.66 else 1.0
            p.tilt = 16 * e
            p.arm_r, p.arm_l = 160, 30
            p.mouth = "o" if q > 0.4 else "smile"
            p.hat = -0.5 * e
        elif name in ("turn", "lturn"):
            f_new = dat["f"]
            p.facing = f_new if q > 0.5 else -f_new
            if q > 0.5:
                facing = f_new
            p.lift = 4 * math.sin(math.pi * q)
            if name == "turn":
                u = dat["u"]
            else:
                ex, ey = dat["x"], ys
        elif name == "jump":
            a_ = dat["a"] or (lift_x1, ys)
            b_ = dat["b"]
            e = q * q * (3 - 2 * q)
            ex = a_[0] + (b_[0] - a_[0]) * e
            base_y = a_[1] + (b_[1] - a_[1]) * q
            top = min(a_[1], b_[1]) - dat["h"]
            ey = base_y - 4 * q * (1 - q) * (max(a_[1], b_[1]) - top) * (0.55 if not dat.get("up") else 1.0)
            p.arm_l, p.arm_r = 150, 160
            p.leg_l, p.leg_r = 30, -18
            p.hat = -1.0 if dat.get("up") else 1.0
            p.mouth = "o"
        elif name == "land":
            if "u" in dat:
                u = dat["u"]
            else:
                ex, ey = dat["x"], ys
            p.squash = 0.82 + 0.18 * q
            p.arm_l, p.arm_r = 90 - 70 * q, 90 - 70 * q
        elif name == "roll":                              # tlačí kouli, která roste
            r_ = 3 * k + (dat["r"] - 3 * k) * q
            bxp = dat["b0"] + (dat["b1"] - dat["b0"]) * q
            loose.append((bxp, ys - r_, r_))
            ex, ey = bxp - r_ - 7 * k, ys
            ph_ = t * 2 * math.pi * 1.6
            p.leg_l, p.leg_r = 24 * math.sin(ph_), -24 * math.sin(ph_)
            p.arm_l, p.arm_r = 72 + 6 * math.sin(ph_), 78 - 6 * math.sin(ph_)
            p.tilt = 12
            p.lift = 1.2 * abs(math.sin(ph_))
            if dat["ball"] == 2:
                parts["base"] = 1.0
        elif name == "lwalk":
            ex, ey = dat["x0"] + (dat["x1"] - dat["x0"]) * q, ys
            p.facing = facing = 1 if dat["x1"] >= dat["x0"] else -1
            ph_ = t * 2 * math.pi * 1.8
            p.leg_l, p.leg_r = 28 * math.sin(ph_), -28 * math.sin(ph_)
            p.arm_l, p.arm_r = 12 - 22 * math.sin(ph_), 12 + 22 * math.sin(ph_)
            p.lift = 1.6 * abs(math.sin(ph_))
        elif name == "lift":                              # zvedne druhou kouli nad hlavu a posadí ji nahoru
            parts["base"] = 1.0
            ex = lift_x0 + (lift_x1 - lift_x0) * min(1.0, max(0.0, (q - 0.35) / 0.4))
            hop = math.sin(math.pi * min(1.0, max(0.0, (q - 0.35) / 0.4)))
            ey = ys - 16 * k * hop
            p.leg_l, p.leg_r = 18 * hop, -14 * hop
            hold = ys - 66 * k
            if q < 0.3:                                   # zvedá
                e = q / 0.3
                bxp, byp = xb2 + (ex + 2 * k - xb2) * e, (ys - r2) + (hold - (ys - r2)) * e
                p.arm_l = p.arm_r = 75 + 95 * e
                p.mouth = "o"
            elif q < 0.8:                                 # nese nad hlavou
                e = (q - 0.3) / 0.5
                bxp = ex + 2 * k + (xs - ex - 2 * k) * e * e
                byp = hold - 14 * k * math.sin(math.pi * e) + (ys + sm.c[1] - hold) * e * e
                p.arm_l = p.arm_r = 170 - 25 * e * e
            else:
                bxp, byp = xs, ys + sm.c[1]
                p.arm_l = p.arm_r = 145 - 120 * (q - 0.8) / 0.2
            if q < 0.8:
                loose.append((bxp, byp, r2))
            else:
                parts["mid"] = 1.0
        elif name in ("make", "conjure"):                 # kouzlí
            if name == "make":
                ex, ey = lift_x1, ys
            else:
                u = dat["u"]
            if q < 0.12:
                p.arm_r, p.arm_l = 60 + 110 * (q / 0.12), 20
            else:
                ph_ = t * 2 * math.pi * 1.4
                p.arm_r, p.arm_l = 150 + 20 * math.sin(ph_), 40 + 15 * math.cos(ph_)
                p.lift = 2 * abs(math.sin(ph_))
                p.mouth = "o"
                p.props = tuple((8 * math.cos(ph_ + i * 2.1), -52 + 6 * math.sin(ph_ * 1.3 + i), 1.4,
                                 (255, 230, 120, 230)) for i in range(3))
        elif name in ("happy", "happyc"):
            if name == "happy":
                ex, ey = lift_x1, ys
            else:
                u = dat["u"]
            ph_ = (q * 2) % 1.0
            p.lift = 14 * math.sin(math.pi * ph_)
            p.squash = 0.86 if ph_ < 0.08 or ph_ > 0.92 else 1.0
            p.arm_l, p.arm_r = 150, 150
            p.hat = -0.8 * math.sin(2 * math.pi * ph_)
        elif name in ("wave", "wavec"):
            if name == "wave":
                ex, ey = lift_x1, ys
            else:
                u = dat["u"]
            p.arm_r = 140 + 22 * math.sin(t * 2 * math.pi * 2.4)
            p.arm_l = 12
            p.mouth = "o" if int(t * 3) % 3 == 0 else "smile"
        elif name == "sit":
            u = dat["u"]
            p.sit = 1.0
            sw = math.sin(t * 2 * math.pi * 1.1)
            p.leg_l, p.leg_r = 18 * sw, -18 * sw
            p.arm_l, p.arm_r = 25, 30
            if 0.3 < q < 0.65:
                p.arm_r = 140 + 20 * math.sin(t * 15)
        elif name == "dance":
            u = dat["u"]
            ph_ = t * 2 * math.pi * 2.0
            p.lift = 5 * abs(math.sin(ph_))
            p.leg_l, p.leg_r = 35 * max(0.0, math.sin(ph_)), -35 * max(0.0, -math.sin(ph_))
            p.arm_l, p.arm_r = 90 + 60 * math.sin(ph_), 90 - 60 * math.sin(ph_)
            p.tilt = 6 * math.sin(ph_ / 2)
        elif name == "wobble":
            u = dat["u"]
            p.sit = 1.0 if mode == "ledge" else 0.0
            p.mouth = "o"
            p.arm_l, p.arm_r = 25, 30
        elif name == "fall":                              # ruce v hlavě
            u = dat["u"]
            p.arm_l = p.arm_r = 165 + 6 * math.sin(t * 10)
            p.mouth = "o"
            p.lift = 3 * abs(math.sin(t * 7)) if q < 0.3 else 0
            p.tilt = 5 * math.sin(t * 4)
        elif name == "shrug":
            u = dat["u"]
            e = math.sin(math.pi * q)
            p.arm_l = p.arm_r = 20 + 55 * e
            p.lift = 3 * e
            p.tilt = -4 * e
        if u is not None:
            ex, ey, slope = path.at(u)
            if not p.sit:
                p.tilt += slope * 0.6
        # kreslení
        fr = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        if parts and falling is None:
            key = tuple(sorted((a, round(b, 2)) for a, b in parts.items())) + (round(wave_a),)
            if key not in sm_cache:
                if len(sm_cache) > 600:
                    sm_cache.clear()
                sm_cache[key] = sm.draw(parts, wave_a)
            im_s, (ax, ay) = sm_cache[key]
            if tilt_s:
                im_s = im_s.rotate(-tilt_s, resample=Image.BICUBIC, center=(ax, ay))
            _comp(fr, im_s, round(xs - bx - ax), round(ys - by - ay))
        for (lx, ly, lr) in loose:
            bi = sm.ball(lr)
            _comp(fr, bi, round(lx - bx - bi.width / 2), round(ly - by - bi.height / 2))
            dd = ImageDraw.Draw(fr)                        # stopy na kouli, ať je vidět, že se valí
            ang = (lx - xl if mode == "ledge" else 0) / max(lr, 1)
            for o in (0.0, 2.3):
                px_, py_ = lx - bx + 0.55 * lr * math.cos(ang + o), ly - by + 0.55 * lr * math.sin(ang + o)
                dd.ellipse([px_ - 1.1, py_ - 1.1, px_ + 1.1, py_ + 1.1], fill=SNOW_SHADE + (255,))
        if falling is not None:
            dd = ImageDraw.Draw(fr)
            for pc in fall_pieces:
                px_ = xs + pc["x"] + pc["vx"] * falling
                py_ = ys + pc["y"] + pc["vy"] * falling + 0.5 * G * falling * falling
                fade = max(0.0, min(1.0, (fall_to - py_) / 90.0))
                if fade <= 0:
                    continue
                if "dot" in pc:
                    rr = pc["dot"]
                    al = round(230 * fade * max(0.0, 1 - falling / 1.6))
                    dd.ellipse([px_ - bx - rr, py_ - by - rr, px_ - bx + rr, py_ - by + rr], fill=SNOW + (al,))
                    continue
                im_p = pc["img"].rotate(pc["w"] * falling, resample=Image.BICUBIC, expand=True)
                if fade < 1:
                    a_ = im_p.split()[3].point(lambda v, f=fade: int(v * f))
                    im_p.putalpha(a_)
                _comp(fr, im_p, round(px_ - bx - im_p.width / 2), round(py_ - by - im_p.height / 2))
        for (sx, sy, st, sd) in spark:
            _sparkles(fr, sx - bx, sy - by, st, k, sd)
        key = tuple(round(v, 1) if isinstance(v, float) else v for v in p.__dict__.values())
        if key not in cache:
            if len(cache) > 4000:
                cache.clear()
            cache[key] = draw_elf(p, scale)
        im, (ax, ay) = cache[key]
        _comp(fr, im, round(ex - bx - ax), round(ey - by - ay))
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    proc.wait()
    return n / fps


# ---------------------------------------------------------------- kousky na sněhu okna (16. 12. 2026, Jakub)
# koule:      koulovačka na Adélu – při duelu seskočí na sníh nad soupeřkou a hází koule na Adélinu půlku,
#             u jednoho vysílání hází z věnce dolů do obrazu; koule se o obraz rozpleskne a sklouzne.
# klouzacka:  při duelu seskočí vlevo, rozběhne se a klouže po sněhu přes celé okno, na kraji se málem nezastaví,
#             klouže zpátky a plácne sebou do sněhu.
# lopata:     při duelu nad Adélinou půlkou odhazuje lopatou sníh, který se sype dolů na Adélu; poslední lopata
#             skončí jemu na hlavě.
SPLAT_EDGE = (190, 208, 232)
G_FUN = 900.0


def _hand(ex: float, ey: float, p: Pose, k: float, near: bool = True) -> tuple[float, float]:
    """Poloha ruky skřítka na snímku (stejně jako v draw_elf, bez sedu)."""
    side = 1 if near else -1
    a = math.radians(p.arm_r if near else p.arm_l)
    x, y = 5.2 * side + side * 13 * math.sin(a), -31.0 + 13 * math.cos(a)
    y = -17.0 + (y + 17.0) * p.squash
    x, y = _rot(x * p.facing, y, 0, -17.0, p.tilt)
    return ex + x * k, ey + (y - p.lift) * k


def _head(ex: float, ey: float, p: Pose, k: float) -> tuple[float, float]:
    x, y = 0.5, -40.0
    y = -17.0 + (y + 17.0) * p.squash
    x, y = _rot(x * p.facing, y, 0, -17.0, p.tilt)
    return ex + x * k, ey + (y - p.lift) * k


_SPLATS: dict = {}


def _splat(r: float, seed: int) -> Image.Image:
    """Rozpleskaná koule: nepravidelná bílá skvrna s výběžky a stékajícími kapkami (supersampling)."""
    key = (round(r), seed)
    if key not in _SPLATS:
        rnd = random.Random(seed)
        n = int(r * 3.2) * SS
        im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        c, R = n / 2, r * SS
        blobs = [(0.0, 0.0, R * 0.62)]
        for i in range(9):
            a = i * 2 * math.pi / 9 + rnd.uniform(-0.3, 0.3)
            dd = R * rnd.uniform(0.45, 0.85)
            blobs.append((dd * math.cos(a), dd * math.sin(a), R * rnd.uniform(0.16, 0.3)))
        for i in range(3):                               # kapky dolů
            x_ = rnd.uniform(-0.45, 0.45) * R
            blobs.append((x_, R * rnd.uniform(0.55, 0.95), R * rnd.uniform(0.08, 0.13)))
        for i in range(8):                               # odlétlé kousky
            a = rnd.uniform(0, 2 * math.pi)
            dd = R * rnd.uniform(1.0, 1.35)
            blobs.append((dd * math.cos(a), dd * math.sin(a), R * rnd.uniform(0.04, 0.08)))
        for (x_, y_, rr) in blobs:
            e = rr + 1.2 * SS
            d.ellipse([c + x_ - e, c + y_ - e, c + x_ + e, c + y_ + e], fill=SPLAT_EDGE + (210,))
        for (x_, y_, rr) in blobs:
            d.ellipse([c + x_ - rr, c + y_ - rr, c + x_ + rr, c + y_ + rr], fill=SNOW + (255,))
        d.ellipse([c - R * 0.3, c - R * 0.34, c + R * 0.1, c - R * 0.02], fill=(255, 255, 255, 255))
        _SPLATS[key] = im.resize((n // SS, n // SS), Image.LANCZOS)
    return _SPLATS[key]


# 20. 12.: obří koule se rozpadne výš – spíš na hlavě než na obličeji (podíl výšky okna duelu, dřív 0.52)
BIGFALL = float(os.getenv("ELF_BIGFALL", "0.34"))


def render_fun(out: str, kind: str, path: Path, box: tuple[int, int, int, int], mode: str,
               rect: tuple[int, int, int, int], scale: float = 1.4, fps: int = FPS, ffmpeg: str = "ffmpeg",
               seed: int = 11, cache: dict | None = None) -> float:
    """Kousek skřítka jako průhledné video pro oblast box. kind = koule / klouzacka / lopata, mode = "ledge"
    (sníh na horní hraně oken duelu) nebo "magic" (jedno vysílání, skřítek zůstane na věnci – jen koule).
    Začíná i končí stáním v HOME čelem doprava. Vrátí délku (s)."""
    k = scale
    path.scale = scale
    rng = random.Random(seed)
    sm = Snowman(k)
    vx, vy, vw, vh = rect
    ys = vy - 4.0                                         # povrch sněhu na okně
    span = path.x1 - path.x0
    fall_to = vy + vh

    def u_of(x: float) -> float:
        return min(0.78, max(0.22, (x - path.x0) / span))

    ph: list[tuple[str, float, dict]] = [("stand", 0.6, {"u": HOME})]

    def walk(u0: float, u1: float) -> None:
        if abs(u1 - u0) > 0.005:
            ph.append(("walk", abs(u1 - u0) / WALK, {"u0": u0, "u1": u1}))

    def go_down(x_land: float, face_after: int) -> None:
        uj = u_of(x_land)
        if uj < HOME:
            ph.append(("turn", 0.5, {"u": HOME, "f": -1}))
        walk(HOME, uj)
        ph.append(("peek", 1.0, {"u": uj}))
        ph.append(("jump", 0.9, {"a": path.at(uj)[:2], "b": (x_land, ys), "h": 20 * k}))
        ph.append(("land", 0.3, {"x": x_land}))
        ph.append(("faceto", 0.5, {"x": x_land, "f": face_after}))

    def go_up(x_from: float) -> None:
        ub = u_of(x_from)
        ph.append(("jump", 1.0, {"a": (x_from, ys), "b": path.at(ub)[:2], "h": 30 * k, "up": True}))
        ph.append(("land", 0.3, {"u": ub}))
        ph.append(("faceto", 0.5, {"u": ub, "f": -1 if ub > HOME else 1}))
        walk(ub, HOME)
        ph.append(("faceto", 0.5, {"u": HOME, "f": 1}))
        ph.append(("stand", 0.8, {"u": HOME}))

    throws: list[dict] = []                               # koule: (fáze hodu, cíl)
    if kind == "koule":
        if mode == "ledge":                               # nad soupeřkou, hází doleva na Adélu
            xl = vx + vw * 0.66
            go_down(xl, -1)
            pos = {"x": xl}
            tgt = [(vx + vw * rng.uniform(0.16, 0.34), vy + vh * rng.uniform(0.22, 0.42)) for _ in range(3)]
        else:                                             # z věnce dolů do obrazu
            ul = 0.58
            walk(HOME, ul)
            pos = {"u": ul}
            tgt = [(vx + vw * rng.uniform(0.28, 0.72), vy + vh * rng.uniform(0.22, 0.4)) for _ in range(3)]
            ph.append(("faceto", 0.5, {"u": ul, "f": -1 if tgt[0][0] < path.at(ul)[0] else 1}))
        for i, tg in enumerate(tgt):
            ph.append(("scoop", 0.8, dict(pos)))
            ph.append(("throw", 0.7, dict(pos, i=i)))
            throws.append({"tg": tg, "i": i})
            ph.append(("laugh", 1.2 if i < 2 else 1.8, dict(pos)))
        ph.append(("wave", 1.8, dict(pos)))
        if mode == "ledge":
            go_up(xl)
        else:
            ph.append(("faceto", 0.5, {"u": ul, "f": -1}))
            walk(ul, HOME)
            ph.append(("faceto", 0.5, {"u": HOME, "f": 1}))
            ph.append(("stand", 0.8, {"u": HOME}))
    elif kind == "klouzacka":
        xa, xb, xm = vx + 36 * k, vx + vw - 30 * k, vx + vw * 0.42
        go_down(xa, 1)
        ph.append(("run", 1.0, {"x0": xa, "x1": xa + 42 * k}))
        ph.append(("slide", max(1.6, (xb - xa - 42 * k) / 230), {"x0": xa + 42 * k, "x1": xb}))
        ph.append(("edge", 1.7, {"x": xb}))
        ph.append(("phew", 0.9, {"x": xb}))
        ph.append(("faceto", 0.5, {"x": xb, "f": -1}))
        ph.append(("run", 0.8, {"x0": xb, "x1": xb - 36 * k}))
        ph.append(("slide", max(1.2, (xb - 36 * k - xm) / 230), {"x0": xb - 36 * k, "x1": xm}))
        ph.append(("plop", 1.4, {"x": xm}))
        ph.append(("getup", 0.5, {"x": xm}))
        ph.append(("laugh", 1.0, {"x": xm}))
        ph.append(("wave", 1.6, {"x": xm}))
        go_up(xm)
    elif kind == "valeni":                                # obří koule zprava doleva, nad Adélou spadne přes okraj
        xr, xf = vx + vw * 0.86, vx + vw * 0.3
        go_down(xr, -1)
        ph.append(("scoop", 0.8, {"x": xr}))
        ph.append(("bigroll", max(4.0, (xr - xf) / 78), {"x0": xr - 12 * k, "x1": xf}))
        xe = xf + 22 * k + 7 * k
        ph.append(("oops", 0.7, {"x": xe}))
        ph.append(("fall", 1.8, {"x": xe}))
        ph.append(("laugh", 1.2, {"x": xe}))
        ph.append(("shrug", 1.2, {"x": xe}))
        ph.append(("wave", 1.4, {"x": xe}))
        go_up(xe)
    else:                                                 # lopata nad Adélinou půlkou, sníh na Adélu
        xs_ = vx + vw * 0.1
        go_down(xs_, 1)
        ph.append(("tool", 0.6, {"x": xs_, "on": 1}))
        for i in range(4):
            ph.append(("shovel", 1.5, {"x": xs_, "i": i}))
        ph.append(("shovel", 1.5, {"x": xs_, "i": 4, "oops": True}))
        ph.append(("covered", 1.3, {"x": xs_}))
        ph.append(("shake", 1.1, {"x": xs_}))
        ph.append(("laugh", 1.0, {"x": xs_}))
        ph.append(("tool", 0.6, {"x": xs_, "on": 0}))
        ph.append(("wave", 1.4, {"x": xs_}))
        go_up(xs_)
    starts, acc = [], 0.0
    for _, d_, _ in ph:
        starts.append(acc)
        acc += d_
    total = acc

    bx, by, bw, bh = box
    n = max(1, round(total * fps))
    proc = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{bw}x{bh}",
                             "-r", str(fps), "-i", "-", "-c:v", "qtrle", out], stdin=subprocess.PIPE)
    cache = {} if cache is None else cache
    facing = 1
    balls: list[dict] = []                                # letící koule / hroudy sněhu
    flakes: list[dict] = []                               # vločky, prach
    splats: list[dict] = []
    pile = None                                           # sníh na hlavě: čas dopadu
    sparks: list[tuple] = []
    released: set = set()
    holding = False
    tool_on = 0.0
    turn_need: dict = {}
    for fi in range(n):
        T = min(fi / fps, total - 1e-6)
        j = max(i for i, s0 in enumerate(starts) if s0 <= T)
        name, dur, dat = ph[j]
        t = T - starts[j]
        q = t / dur
        p = Pose(facing=facing)
        ex = ey = None
        u = dat.get("u") if "u" in dat and name not in ("walk",) else None
        if "x" in dat:
            ex, ey = dat["x"], ys
        blade_snow = False
        tool_ang = None
        big = None
        if name == "stand":
            p.arm_l, p.arm_r = 12, 12
            p.lift = 0.6 * abs(math.sin(t * 2.2))
        elif name == "walk":
            u = dat["u0"] + (dat["u1"] - dat["u0"]) * q
            p.facing = facing = 1 if dat["u1"] >= dat["u0"] else -1
            w_ = t * 2 * math.pi * 1.8
            p.leg_l, p.leg_r = 28 * math.sin(w_), -28 * math.sin(w_)
            p.arm_l, p.arm_r = 12 - 22 * math.sin(w_), 12 + 22 * math.sin(w_)
            p.lift, p.hat, p.tilt = 1.6 * abs(math.sin(w_)), 0.6 * math.sin(w_ - 0.8), 4 * p.facing
        elif name in ("turn", "faceto"):
            f_new = dat["f"]
            if j not in turn_need:
                turn_need[j] = f_new != facing
            p.facing = f_new if q > 0.5 else facing
            if q > 0.5:
                facing = f_new
            p.lift = 4 * math.sin(math.pi * q) if turn_need[j] else 0.6 * abs(math.sin(t * 2.2))
        elif name == "peek":
            e = math.sin(math.pi * min(1.0, q * 1.5)) if q < 0.66 else 1.0
            p.tilt = 16 * e * facing
            p.arm_r, p.arm_l = 160, 30
            p.mouth = "o" if q > 0.4 else "smile"
        elif name == "jump":
            a_, b_ = dat["a"], dat["b"]
            e = q * q * (3 - 2 * q)
            ex = a_[0] + (b_[0] - a_[0]) * e
            top = min(a_[1], b_[1]) - dat["h"]
            ey = a_[1] + (b_[1] - a_[1]) * q - 4 * q * (1 - q) * (max(a_[1], b_[1]) - top) * \
                (1.0 if dat.get("up") else 0.55)
            p.facing = facing = (1 if b_[0] >= a_[0] else -1) if abs(b_[0] - a_[0]) > 4 else facing
            p.arm_l, p.arm_r = 150, 160
            p.leg_l, p.leg_r = 30, -18
            p.hat = -1.0 if dat.get("up") else 1.0
            p.mouth = "o"
            u = None
        elif name == "land":
            p.squash = 0.82 + 0.18 * q
            p.arm_l = p.arm_r = 90 - 70 * q
        elif name == "scoop":                             # nabere sníh – předkloní se, v ruce se objeví koule
            e = math.sin(math.pi * q)
            p.tilt = 22 * e * facing
            p.squash = 1 - 0.12 * e
            p.arm_r, p.arm_l = 20 + 15 * e, 25
            holding = q > 0.55
        elif name == "throw":                             # nápřah a hod
            if q < 0.45:
                p.arm_r = 30 + 185 * (q / 0.45)
                p.tilt = -8 * facing * (q / 0.45)
                p.leg_l, p.leg_r = -10, 14
            elif q < 0.6:
                e = (q - 0.45) / 0.15
                p.arm_r = 215 - 150 * e
                p.tilt = facing * (-8 + 20 * e)
                p.leg_l, p.leg_r = 16, -12
            else:
                p.arm_r, p.tilt = 65, 12 * facing
                p.leg_l, p.leg_r = 16, -12
            p.arm_l = 40
            p.mouth = "o"
            holding = q < 0.55
        elif name == "laugh":                             # chechtá se, drží se za břicho
            p.lift = 3.5 * abs(math.sin(t * 13))
            p.arm_l, p.arm_r = 35, 30
            p.tilt = 5 * math.sin(t * 9)
            p.mouth = "o" if int(t * 7) % 2 else "smile"
            p.eyes = 0.0 if int(t * 7) % 2 else 1.0
            p.hat = 0.4 * math.sin(t * 13)
        elif name == "wave":
            p.arm_r = 140 + 22 * math.sin(t * 2 * math.pi * 2.4)
            p.arm_l = 12
            p.mouth = "o" if int(t * 3) % 3 == 0 else "smile"
        elif name == "run":                               # rozběh
            ex, ey = dat["x0"] + (dat["x1"] - dat["x0"]) * q * q, ys
            p.facing = facing = 1 if dat["x1"] >= dat["x0"] else -1
            w_ = t * 2 * math.pi * 3.0
            p.leg_l, p.leg_r = 36 * math.sin(w_), -36 * math.sin(w_)
            p.arm_l, p.arm_r = 20 - 40 * math.sin(w_), 20 + 40 * math.sin(w_)
            p.lift, p.tilt = 3 * abs(math.sin(w_)), 12 * facing
            p.hat = -0.8
        elif name == "slide":                             # klouže, zpomaluje
            e = 1 - (1 - q) ** 2
            ex, ey = dat["x0"] + (dat["x1"] - dat["x0"]) * e, ys
            p.facing = facing = 1 if dat["x1"] >= dat["x0"] else -1
            p.leg_l, p.leg_r = 22, -14
            p.arm_l, p.arm_r = 95 + 8 * math.sin(t * 5), 85 - 8 * math.sin(t * 5)
            p.tilt = -6 * facing + 3 * math.sin(t * 4)
            p.squash = 0.9
            p.hat = -1.0 * (1 - q)
            p.mouth = "o" if q < 0.7 else "smile"
            if fi % 2 == 0 and q < 0.92:                  # sníh odletuje od bot
                for _ in range(2):
                    flakes.append({"x": ex - facing * 4 * k, "y": ys - 1, "vx": -facing * rng.uniform(30, 110) * (1 - q),
                                   "vy": -rng.uniform(40, 120) * (1 - q * 0.6), "r": rng.uniform(0.9, 1.8) * k,
                                   "g": 500.0, "born": T, "life": 0.6})
        elif name == "edge":                              # na kraji se málem nezastaví – mává rukama
            w_ = 26 * math.sin(math.pi * min(1.0, q * 1.4)) * math.sin(t * 16) * (1 - q * 0.5)
            p.tilt = facing * (14 * (1 - q)) + w_ * 0.5
            p.arm_l = 120 + 50 * math.sin(t * 14)
            p.arm_r = 120 - 50 * math.sin(t * 14)
            p.leg_l, p.leg_r = -8, 14
            p.mouth = "o"
            p.hat = 0.8 * math.sin(t * 14)
        elif name == "phew":                              # oddechne si, setře pot
            p.arm_r = 165 - 20 * math.sin(math.pi * q)
            p.arm_l = 15
            p.tilt = -4 * facing
        elif name == "plop":                              # plácne sebou do sněhu, sedí a směje se
            p.sit = 1.0
            p.leg_l, p.leg_r = 40, 25
            p.arm_l, p.arm_r = 60, 60 + 30 * math.sin(t * 6)
            p.squash = 0.88 if q < 0.1 else 1.0
            p.mouth = "o" if q < 0.4 else "smile"
            if fi % 3 == 0 and q < 0.25:
                for _ in range(4):
                    flakes.append({"x": ex + rng.uniform(-8, 8) * k, "y": ys - 2, "vx": rng.uniform(-60, 60),
                                   "vy": -rng.uniform(60, 140), "r": rng.uniform(0.9, 1.8) * k, "g": 500.0,
                                   "born": T, "life": 0.7})
        elif name == "getup":
            p.squash = 0.85 + 0.15 * q
            p.arm_l = p.arm_r = 60 - 40 * q
        elif name == "bigroll":                           # valí kouli doleva, koule roste
            e = q
            r_big = 3 * k + 19 * k * e
            bxx = dat["x0"] + (dat["x1"] - dat["x0"]) * e
            ex, ey = bxx + r_big + 7 * k, ys
            p.facing = facing = -1
            w_ = t * 2 * math.pi * 1.5
            p.leg_l, p.leg_r = 24 * math.sin(w_), -24 * math.sin(w_)
            p.arm_l, p.arm_r = 72 + 6 * math.sin(w_), 78 - 6 * math.sin(w_)
            p.tilt = -12 - 6 * e
            p.lift = 1.2 * abs(math.sin(w_))
            p.mouth = "o" if e > 0.75 else "smile"
            big = (bxx, ys - r_big + 2, r_big, (dat["x0"] - bxx) / max(r_big, 1))
        elif name == "oops":                              # koule mu ujede přes okraj – natahuje se za ní
            if (j, "drop") not in released:
                released.add((j, "drop"))
                r_big = 22 * k
                balls.append({"x0": dat["x"] - 29 * k, "y0": ys - r_big + 2, "vx": -40.0, "vy": -30.0, "t0": T,
                              "r": r_big, "g": 900.0, "bigfall": vy + vh * BIGFALL, "spin": 5.0})
            p.tilt = -16 * min(1.0, q * 3)
            p.arm_l, p.arm_r = 95, 100
            p.mouth = "o"
            p.leg_l, p.leg_r = 10, -18
        elif name == "fall":                              # ruce v hlavě
            p.arm_l = p.arm_r = 165 + 6 * math.sin(t * 10)
            p.mouth = "o"
            p.lift = 3 * abs(math.sin(t * 7)) if q < 0.3 else 0
            p.tilt = 5 * math.sin(t * 4)
        elif name == "shrug":
            e = math.sin(math.pi * q)
            p.arm_l = p.arm_r = 20 + 55 * e
            p.lift = 3 * e
            p.tilt = -4 * e
        elif name == "tool":                              # lopata se objeví / zmizí s jiskrami
            tool_on = q if dat["on"] else 1 - q
            p.arm_r = p.arm_l = 30 + 20 * tool_on
            if q < 0.05 and not sparks or (sparks and sparks[-1][3] != j):
                hx, hy = _hand(ex, ey, p, k)
                sparks.append((hx, hy, T, j))
            tool_ang = 35.0
        elif name == "shovel":                            # nabere – rozmáchne se dopředu nahoru – pustí sníh
            if q < 0.35:
                e = q / 0.35
                tool_ang = 35.0
                p.tilt = 16 * e * facing
                p.squash = 1 - 0.08 * e
                blade_snow = e > 0.6
            elif q < 0.6:
                e = (q - 0.35) / 0.25
                tool_ang = 35 + (150 if dat.get("oops") else 95) * e
                p.tilt = facing * (16 - 24 * e)
                blade_snow = e < 0.85
                key_r = (j, "rel")
                if e >= 0.85 and key_r not in released:
                    released.add(key_r)
                    hx, hy = _hand(ex, ey, Pose(facing=facing, arm_r=tool_ang * 0.92, tilt=p.tilt), k)
                    a_ = math.radians(tool_ang)
                    L = 30 * k
                    bxp, byp = hx + facing * L * math.sin(a_), hy + L * math.cos(a_)
                    if dat.get("oops"):                   # vyletí nahoru a spadne mu na hlavu
                        hxh, hyh = _head(ex, ey, Pose(facing=facing), k)
                        tf = 0.95
                        balls.append({"x0": bxp, "y0": byp, "vx": (hxh - bxp) / tf,
                                      "vy": (hyh - 9 * k - byp - 0.5 * G_FUN * tf * tf) / tf, "t0": T, "r": 4.2 * k,
                                      "head": T + tf, "g": G_FUN})
                    else:
                        balls.append({"x0": bxp, "y0": byp, "vx": facing * rng.uniform(70, 150),
                                      "vy": -rng.uniform(170, 250), "t0": T, "r": 4.5 * k, "burst": T + 0.32,
                                      "g": G_FUN})
            else:
                e = (q - 0.6) / 0.4
                tool_ang = (185 if dat.get("oops") else 130) - (150 if dat.get("oops") else 95) * e
                p.tilt = facing * (-8 + 8 * e)
            p.arm_r = tool_ang * 0.92
            p.arm_l = tool_ang * 0.8
            p.mouth = "o" if dat.get("oops") and q > 0.6 else "smile"
            tool_on = 1.0
        elif name == "covered":                           # zasypaný: zavřené oči, nehýbe se
            p.eyes = 0.0
            p.mouth = "o"
            p.arm_l = p.arm_r = 18
            p.squash = 0.94
        elif name == "shake":                             # otřepe se, sníh odlétá
            p.tilt = 14 * math.sin(t * 26) * (1 - q)
            p.arm_l, p.arm_r = 70, 70
            p.hat = math.sin(t * 26)
            if pile is not None:
                hx, hy = _head(ex, ey, p, k)
                for _ in range(10):
                    flakes.append({"x": hx + rng.uniform(-7, 7) * k, "y": hy - 12 * k, "vx": rng.uniform(-110, 110),
                                   "vy": -rng.uniform(60, 160), "r": rng.uniform(1.2, 2.6) * k, "g": 650.0,
                                   "born": T, "life": 1.2})
                pile = None
        if u is not None:
            ex, ey, slope = path.at(u)
            if not p.sit and name not in ("peek",):
                p.tilt += slope * 0.6
        if name not in ("shovel", "tool"):
            tool_on = 0.0 if name not in ("covered", "shake", "laugh") or kind != "lopata" else tool_on
        # ---- kreslení
        fr = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        d = ImageDraw.Draw(fr)
        for sp in list(splats):                           # rozpleskané koule na obraze (pod vším)
            age = T - sp["t"]
            if age > 3.0:
                splats.remove(sp)
                continue
            sc = min(1.0, age / 0.1)
            im_s = _splat(sp["r"] * (0.6 + 0.4 * sc), sp["seed"])
            if age > 2.0:
                a_ = 1 - (age - 2.0)
                im_s = im_s.copy()
                im_s.putalpha(im_s.split()[3].point(lambda v, f=a_: int(v * f)))
            _comp(fr, im_s, round(sp["x"] - bx - im_s.width / 2), round(sp["y"] + 10 * k * age / 3 - by - im_s.height / 2))
        if name == "throw" and q >= 0.55 and (j, "thr") not in released:
            released.add((j, "thr"))
            hx, hy = _hand(ex, ey, Pose(facing=facing, arm_r=150, tilt=p.tilt), k)
            tg = throws[dat["i"]]["tg"]
            balls.append({"x0": hx, "y0": hy, "tx": tg[0], "ty": tg[1], "t0": T, "fl": 0.55, "r": 2.6 * k,
                          "splat": True, "seed": seed * 7 + dat["i"]})
            holding = False
        for b_ in list(balls):
            age = T - b_["t0"]
            if b_.get("splat"):                           # koule letí „k nám“ – roste
                qq = age / b_["fl"]
                if qq >= 1:
                    balls.remove(b_)
                    splats.append({"x": b_["tx"], "y": b_["ty"], "t": T, "r": 30 * k, "seed": b_["seed"]})
                    for _ in range(14):
                        a_ = rng.uniform(0, 2 * math.pi)
                        flakes.append({"x": b_["tx"], "y": b_["ty"], "vx": math.cos(a_) * rng.uniform(60, 200),
                                       "vy": math.sin(a_) * rng.uniform(60, 200) - 40, "r": rng.uniform(1.0, 2.2) * k,
                                       "g": 400.0, "born": T, "life": 0.5})
                    continue
                x_ = b_["x0"] + (b_["tx"] - b_["x0"]) * qq
                y_ = b_["y0"] + (b_["ty"] - b_["y0"]) * qq - 40 * k * 4 * qq * (1 - qq)
                r_ = b_["r"] + 6 * k * qq * qq
            else:
                x_ = b_["x0"] + b_["vx"] * age
                y_ = b_["y0"] + b_["vy"] * age + 0.5 * b_["g"] * age * age
                r_ = b_["r"]
                if "bigfall" in b_:                       # padá „k nám“ – trochu roste, nad Adélou se rozpadne
                    r_ = b_["r"] * (1 + 0.3 * min(1.0, age / 0.8))
                    if y_ >= b_["bigfall"]:
                        balls.remove(b_)
                        for i_ in range(9):
                            a_ = i_ * 2 * math.pi / 9 + rng.uniform(-0.3, 0.3)
                            balls.append({"x0": x_ + math.cos(a_) * r_ * 0.45, "y0": y_ + math.sin(a_) * r_ * 0.45,
                                          "vx": math.cos(a_) * rng.uniform(60, 170), "vy": math.sin(a_) * rng.uniform(40, 150) - 120,
                                          "t0": T, "r": r_ * rng.uniform(0.3, 0.45), "g": 900.0, "chunk": True})
                        for _ in range(36):
                            a_ = rng.uniform(0, 2 * math.pi)
                            flakes.append({"x": x_, "y": y_, "vx": math.cos(a_) * rng.uniform(60, 260),
                                           "vy": math.sin(a_) * rng.uniform(60, 220) - 60, "r": rng.uniform(1.0, 2.6) * k,
                                           "g": 500.0, "born": T, "life": 1.0})
                        continue
                    big = (x_, y_, r_, age * b_["spin"])
                    continue
                if b_.get("chunk") and y_ > fall_to + 40:
                    balls.remove(b_)
                    continue
                if "head" in b_ and T >= b_["head"]:
                    balls.remove(b_)
                    pile = T
                    continue
                if "burst" in b_ and T >= b_["burst"]:    # hrouda se rozpadne na vločky, které se snáší na Adélu
                    balls.remove(b_)
                    vxx, vyy = b_["vx"], b_["vy"] + b_["g"] * age
                    for _ in range(28):
                        flakes.append({"x": x_ + rng.uniform(-8, 8) * k, "y": y_ + rng.uniform(-5, 5) * k,
                                       "vx": vxx * 0.35 + rng.uniform(-50, 50), "vy": max(-60.0, vyy * 0.3) + rng.uniform(-30, 40),
                                       "r": rng.uniform(1.4, 3.6) * k, "g": 140.0, "born": T, "life": 4.0,
                                       "sway": rng.uniform(0, 6.28)})
                    continue
            bi = sm.ball(r_)
            _comp(fr, bi, round(x_ - bx - bi.width / 2), round(y_ - by - bi.height / 2))
        for fl in list(flakes):
            age = T - fl["born"]
            x_ = fl["x"] + fl["vx"] * age + (8 * math.sin(age * 3 + fl["sway"]) if "sway" in fl else 0)
            y_ = fl["y"] + fl["vy"] * age + 0.5 * fl["g"] * age * age
            if age > fl["life"] or y_ > fall_to:
                flakes.remove(fl)
                continue
            a_ = max(0.0, min(1.0, (fl["life"] - age) / 0.3, (fall_to - y_) / 60))
            rr = fl["r"]
            d.ellipse([x_ - bx - rr, y_ - by - rr, x_ - bx + rr, y_ - by + rr], fill=SNOW + (round(235 * a_),))
        for (sx, sy, st, _) in sparks:
            _sparkles(fr, sx - bx, sy - by, T - st, k, int(st * 100))
        key = tuple(round(v, 1) if isinstance(v, float) else v for v in p.__dict__.values())
        if key not in cache:
            if len(cache) > 4000:
                cache.clear()
            cache[key] = draw_elf(p, scale)
        im, (ax, ay) = cache[key]
        if tool_on > 0 and tool_ang is not None:          # lopata (za skřítkem kreslená přes něj – drží ji v rukou)
            pass
        _comp(fr, im, round(ex - bx - ax), round(ey - by - ay))
        if tool_on > 0.02:
            ang = tool_ang if tool_ang is not None else 35.0
            hx, hy = _hand(ex, ey, p, k)
            a_ = math.radians(ang)
            L = 30 * k * tool_on
            tx_, ty_ = hx + facing * L * math.sin(a_), hy + L * math.cos(a_)
            hx0, hy0 = hx - facing * 6 * k * math.sin(a_), hy - 6 * k * math.cos(a_)
            d = ImageDraw.Draw(fr)
            d.line([hx0 - bx, hy0 - by, tx_ - bx, ty_ - by], fill=STICK, width=max(2, round(1.9 * k)))
            px_, py_ = math.cos(a_), -facing * math.sin(a_)     # kolmo k násadě
            bl = 9 * k * tool_on
            ux_, uy_ = facing * math.sin(a_), math.cos(a_)
            w2 = 4.5 * k * tool_on
            blade = [(tx_ + px_ * w2, ty_ + py_ * w2), (tx_ - px_ * w2, ty_ - py_ * w2),
                     (tx_ + ux_ * bl - px_ * w2 * 0.8, ty_ + uy_ * bl - py_ * w2 * 0.8),
                     (tx_ + ux_ * bl + px_ * w2 * 0.8, ty_ + uy_ * bl + py_ * w2 * 0.8)]
            d.polygon([(x_ - bx, y_ - by) for x_, y_ in blade], fill=(150, 160, 176), outline=(95, 105, 120))
            if blade_snow:
                cx_, cy_ = tx_ + ux_ * bl * 0.55, ty_ + uy_ * bl * 0.55
                bi = sm.ball(4.0 * k)
                _comp(fr, bi, round(cx_ - bx - bi.width / 2), round(cy_ - by - bi.height / 2 - 2 * k))
        if big is not None:                              # obří koule (valí se / padá) se stopami, ať je vidět otáčení
            gx, gy, gr, ga = big
            bi = sm.ball(gr)
            _comp(fr, bi, round(gx - bx - bi.width / 2), round(gy - by - bi.height / 2))
            d = ImageDraw.Draw(fr)
            for o in (0.0, 2.1, 4.2):
                px_, py_ = gx - bx + 0.6 * gr * math.cos(ga + o), gy - by + 0.6 * gr * math.sin(ga + o)
                rr = max(1.0, gr * 0.07)
                d.ellipse([px_ - rr, py_ - rr, px_ + rr, py_ + rr], fill=SNOW_SHADE + (255,))
        if holding:
            hx, hy = _hand(ex, ey, p, k)
            bi = sm.ball(2.6 * k)
            _comp(fr, bi, round(hx - bx - bi.width / 2), round(hy - by - bi.height / 2))
        if pile is not None:                              # čepice ze sněhu
            hx, hy = _head(ex, ey, p, k)
            for (ox_, oy_, rr) in ((0, -11, 6.5), (-4.5, -9, 4.2), (4.8, -8.5, 4.0), (-1, -15, 3.5)):
                bi = sm.ball(rr * k)
                _comp(fr, bi, round(hx + ox_ * k - bx - bi.width / 2), round(hy + oy_ * k - by - bi.height / 2))
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    proc.wait()
    return n / fps


def blank_clip(out: str, w: int, h: int, n: int, fps: int = FPS, ffmpeg: str = "ffmpeg") -> float:
    """Prázdný průhledný úsek (n snímků) – v pásu se skřítkem, zatímco staví sněhuláka ve vlastní vrstvě."""
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-r", str(fps),
                    "-i", "/dev/zero", "-frames:v", str(n), "-c:v", "qtrle", out], check=True)   # nuly = průhledné
    return n / fps


def build_show(folder: str, path: Path, box: tuple[int, int, int, int], length: float, seed: int,
               scale: float = 1.4, pool: int = 8, magic_every: float = 300.0, ffmpeg: str = "ffmpeg",
               rect_at=None, snowman_every: float = 0.0, scenes: list | None = None, scene_gap: float = 0.0,
               wake_at: float | None = None) -> str:
    """Vyrobí zásobu úseků + úsek s nápisem a seznam pro concat demuxer pokrývající `length` sekund.
    Nápis se ukáže zhruba každých magic_every s (16. 12. Jakub: každých 5 min, ± půl minuty). Vrátí cestu k seznamu.
    rect_at(t) → ((x, y, w, h) obrazu, výřez duelu?) a snowman_every > 0: zhruba tak často scéna se sněhulákem;
    do `scenes` se přidá (začátek, soubor, oblast, délka) – overlay.py ji dá jako samostatnou vrstvu.
    scene_gap > 0: místo toho všech pět scén (sněhulák, koulovačka, nápis, klouzačka, válení) pravidelně dokola,
    mezi koncem jedné a začátkem další zhruba scene_gap s.
    wake_at: konec úvodní obrazovky – do té doby skřítek spí, pak se protáhne a jako první vyčaruje nápis."""
    rng = random.Random(seed)
    out = FsPath(folder)
    out.mkdir(parents=True, exist_ok=True)
    cache: dict = {}
    segs = []
    for i in range(pool):
        f = out / f"elf_{i}.mov"
        segs.append((f, render_segment(str(f), gen_segment(rng), path, box, scale, ffmpeg=ffmpeg, cache=cache)))
    mf = out / "elf_magic.mov"
    mlen = render_segment(str(mf), gen_segment(rng, magic=True), path, box, scale, ffmpeg=ffmpeg, cache=cache)
    wake_f, wake_len = None, 0.0
    if wake_at is not None:                               # 17. 12. (Jakub): po úvodu spí, vstane, protáhne se
        wake_f = out / "elf_wake.mov"
        wake_len = render_segment(str(wake_f), [Act("nap", max(0.5, wake_at) + 2.5, HOME, HOME),
                                                Act("stretch", 2.0, HOME, HOME), Act("stand", 1.0, HOME, HOME)],
                                  path, box, scale, ffmpeg=ffmpeg, cache=cache)
    targets, k = [], 1
    while k * magic_every < length:
        targets.append(k * magic_every + rng.uniform(-30, 30))
        k += 1
    if not targets:
        targets = [length * 0.4]
    made: dict = {}                                       # (režim, obraz) → (soubor, délka, oblast)
    chain_low = path.y + path.sag + 20
    SCENE = 46.0                                          # odhad délky scény (kontrola, že se obraz nezmění)
    FUN = 34.0                                            # kousky na sněhu / koulovačka

    def scene_mode(t0: float, dur: float = SCENE):
        r0, crop0 = rect_at(t0)
        if os.getenv("ELF_DEBUG"):
            print("scene_mode", round(t0, 1), r0, crop0, round(chain_low, 1))
        for i in range(1, int(dur) + 2):
            if rect_at(t0 + i) != (r0, crop0):
                return None
        if crop0 and r0[1] > chain_low + 8:
            return "ledge", r0
        if r0[1] < path.y + path.sag:                    # věnec visí přes obraz
            return "magic", r0
        return None

    def scene_file(kind: str, mode: str, r0) -> tuple:
        key = (kind, mode, tuple(r0))
        if key not in made:
            vx, vy, vw, vh = r0
            sbox = (box[0], 0, box[2], int(min(vy + vh + 4, 4000)))
            f = out / f"{kind}_{len(made)}.mov"
            if kind == "snehulak":
                ln = render_snowman(str(f), path, sbox, mode, vy - 6, vy + vh, scale, ffmpeg=ffmpeg,
                                    seed=seed + len(made), x_lim=(vx, vx + vw), cache=cache)
            else:
                ln = render_fun(str(f), kind, path, sbox, mode, tuple(r0), scale, ffmpeg=ffmpeg,
                                seed=seed + len(made), cache=cache)
            b = out / f"prazdny_{len(made)}.mov"
            blank_clip(str(b), box[2], box[3], round(ln * FPS), ffmpeg=ffmpeg)
            made[key] = (f, ln, sbox, b)
        return made[key]

    # 16. 12. (Jakub): sněhulák hlavně při duelech – celé vysílání (okna duelů) je předem známé, takže se nejdřív
    # naplánují scény do duelů (rozestup aspoň 90 % intervalu) a vyčarování na věnci jen tam, kde duel dlouho není.
    plan: list[list] = []                                 # [čas, režim]
    if rect_at and snowman_every > 0 and scenes is not None:
        ok = [t_ for t_ in range(30, int(length - SCENE), 5) if (m_ := scene_mode(t_ + 2, SCENE + 3)) and m_[0] == "ledge"]
        last_t = -1e9
        okset = set(ok)
        for t_ in ok:
            if t_ - last_t >= snowman_every * 0.9:
                end_ = t_
                while end_ + 5 in okset:
                    end_ += 5
                plan.append([float(t_) + 2, "ledge", float(min(end_, t_ + 20)), "snehulak"])
                last_t = t_
        marks = [0.0] + [p_[0] for p_ in plan] + [length]
        extra = []
        for a_, b_ in zip(marks, marks[1:]):              # dlouhá mezera bez duelu → vyčarovat na věnci
            gap = b_ - a_
            n_ = int(gap // snowman_every) - (1 if 0 < a_ and b_ < length else 0) if gap > snowman_every * 1.6 else 0
            for i in range(1, n_ + 1):
                t_ = a_ + gap * i / (n_ + 1)
                if (m_ := scene_mode(t_)) and m_[0] == "magic":
                    extra.append([t_, "magic", t_ + 240, "snehulak"])
        plan = sorted(plan + extra)
        if plan:                                          # 16. 12. (Jakub): nápis VESELÉ VÁNOCE vždy mezi dvěma
            pts = [p_[0] for p_ in plan]                  # sněhuláky (sněhulák, za 2,5 min nápis, za 2,5 min sněhulák…)
            targets = [(a_ + b_) / 2 for a_, b_ in zip(pts, pts[1:])]
            if pts[0] > snowman_every * 0.8:
                targets.insert(0, pts[0] - snowman_every / 2)
            t_ = pts[-1] + snowman_every / 2
            while t_ < length:
                targets.append(t_)
                t_ += snowman_every
        # 16. 12. (Jakub): mezi sněhulákem a nápisem další kousky – při duelu na sněhu okna vždy (koulovačka na Adélu,
        # klouzačka, válení koule), u jednoho vysílání každá třetí mezera koulovačka z věnce
        evs = sorted([(p_[0], 42.0 if p_[1] == "ledge" else 28.0) for p_ in plan] + [(x, 14.0) for x in targets])
        fun, n_l, n_m = [], 0, 0
        for (a_, la), (b_, _) in zip(evs, evs[1:]):
            sl = max((a_ + b_) / 2, a_ + la + 18)
            if b_ - sl < FUN + 12:
                continue
            m_ = scene_mode(sl, FUN)
            if not m_:
                continue
            if m_[0] == "ledge":
                fun.append([sl, "ledge", sl, ("koule", "klouzacka", "valeni")[n_l % 3]])
                n_l += 1
            else:
                if n_m % 3 == 0:
                    fun.append([sl, "magic", sl, "koule"])
                n_m += 1
        plan = sorted(plan + fun)
        if scene_gap > 0:
            # 17. 12. (Jakub): všech pět scén na stejné úrovni – dokola sněhulák, koulovačka, nápis, klouzačka,
            # válení, mezi nimi zhruba minuta. Klouzačka a válení jen na sněhu duelu; mimo duel se přeskočí a přijdou
            # na řadu hned, jak duel začne (zůstávají na začátku fronty).
            NEED = {"snehulak": ("ledge", "magic"), "koule": ("ledge", "magic"), "text": None,
                    "klouzacka": ("ledge",), "valeni": ("ledge",)}
            queue = ["snehulak", "koule", "text", "klouzacka", "valeni"]
            plan, targets = [], []
            t_ = 40.0
            if wake_f:                                    # po probuzení nejdřív nápis, pak dál v pořadí
                targets.append(wake_len + 3.0)
                queue = ["klouzacka", "valeni", "snehulak", "koule", "text"]
                t_ = wake_len + 3.0 + mlen + scene_gap * rng.uniform(0.85, 1.15) - 2
            while t_ < length - 20:
                pick = None
                if queue[0] != "text" and not scene_mode(t_ + 2, FUN + 3):
                    t_ += 5                               # obraz se brzy mění (začátek/konec duelu) – počkat
                    continue
                for kd in queue:
                    if NEED[kd] is None:
                        pick, ln_ = (kd, None), mlen
                        break
                    m_ = scene_mode(t_ + 2, (SCENE if kd == "snehulak" else FUN) + 3)
                    if m_ and m_[0] in NEED[kd]:
                        pick = (kd, m_)
                        ln_ = scene_file(kd, *m_)[1]
                        break
                if not pick or t_ + 2 + ln_ > length:
                    t_ += 5
                    continue
                queue.remove(pick[0])
                queue.append(pick[0])
                if pick[1] is None:
                    targets.append(t_ + 2)
                else:
                    plan.append([t_ + 2, pick[1][0], t_ + 2, pick[0]])
                t_ += 2 + ln_ + scene_gap * rng.uniform(0.85, 1.15)
        if os.getenv("ELF_TEST_SCENES"):                 # zkouška: ELF_TEST_SCENES="koule@10,lopata@45"
            plan = []
            for it in os.getenv("ELF_TEST_SCENES").split(","):
                kd, at = it.split("@")
                m_ = scene_mode(float(at), FUN)
                plan.append([float(at), m_[0] if m_ else "ledge", float(at), kd])
            targets = []
        if os.getenv("ELF_DEBUG"):
            print("plán scén:", [(round(p_[0]), p_[1], p_[3]) for p_ in plan], "nápisy:", [round(x) for x in targets])

    # Všechno naplánované (scény i nápisy) přijde přesně v daný čas: mezera se vyplní běžnými úseky, které se do ní
    # vejdou, a zbytek úsekem na míru (gen_timed).
    items = sorted([(p_[0], "scene", p_) for p_ in plan] + [(x, "text", None) for x in targets], key=lambda x: x[0])
    lines, t, last = ["ffconcat version 1.0"], 0.0, []
    if wake_f:
        lines.append(f"file '{wake_f.name}'")
        t = wake_len
    fills: list = []

    def normal() -> float:
        nonlocal last
        choices = [i for i in range(pool) if i not in last] or list(range(pool))
        i = rng.choice(choices)
        last = (last + [i])[-3:]
        lines.append(f"file '{segs[i][0].name}'")
        return segs[i][1]

    for at, what, it in items:
        if at < t - 5:                                    # nestihne se (předchozí scéna byla delší) – vynechá se
            continue
        while t < at:
            fit = [i for i in range(pool) if t + segs[i][1] <= at and i not in last]
            if fit and at - t > 60:
                i = rng.choice(fit)
                last = (last + [i])[-3:]
                lines.append(f"file '{segs[i][0].name}'")
                t += segs[i][1]
                continue
            ff = out / f"elf_fill_{len(fills)}.mov"
            fills.append(ff)
            t += render_segment(str(ff), gen_timed(rng, max(0.4, at - t)), path, box, scale, ffmpeg=ffmpeg, cache=cache)
            lines.append(f"file '{ff.name}'")
        if what == "text":
            lines.append(f"file '{mf.name}'")
            t += mlen
            continue
        big = it[3] == "snehulak"
        sm_ = scene_mode(t) if big else scene_mode(t, FUN)
        if sm_ and (sm_[0] == it[1] or (big and it[1] == "magic")):
            f, ln, sbox, b = scene_file(it[3], *sm_)
            lines.append(f"file '{b.name}'")
            scenes.append((t, str(f), sbox, ln))
            t += ln
    while t < length + 120:
        t += normal()
    lst = out / "elf.ffconcat"
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(lst)
