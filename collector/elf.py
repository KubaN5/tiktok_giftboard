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
        napped = False
        rest_at = rng.randint(0, 2) if rng.random() < 0.4 else -1   # 16. 12. (Jakub): občas si na ~půl minuty
        for n_ in range(rng.randint(3, 5)):                          # sedne doprostřed věnce
            if n_ == rest_at:
                go(rng.uniform(0.47, 0.53))
                here("rest", rng.uniform(28.0, 36.0))
                continue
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


def build_show(folder: str, path: Path, box: tuple[int, int, int, int], length: float, seed: int,
               scale: float = 1.4, pool: int = 8, magic_every: float = 300.0, ffmpeg: str = "ffmpeg") -> str:
    """Vyrobí zásobu úseků + úsek s nápisem a seznam pro concat demuxer pokrývající `length` sekund.
    Nápis se ukáže zhruba každých magic_every s (16. 12. Jakub: každých 5 min, ± půl minuty). Vrátí cestu k seznamu."""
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
    targets, k = [], 1
    while k * magic_every < length:
        targets.append(k * magic_every + rng.uniform(-30, 30))
        k += 1
    if not targets:
        targets = [length * 0.4]
    lines, t, last = ["ffconcat version 1.0"], 0.0, []
    while t < length + 120:
        if targets and t >= targets[0]:
            targets.pop(0)
            lines.append(f"file '{mf.name}'")
            t += mlen
            continue
        choices = [i for i in range(pool) if i not in last] or list(range(pool))
        i = rng.choice(choices)
        last = (last + [i])[-3:]
        lines.append(f"file '{segs[i][0].name}'")
        t += segs[i][1]
    lst = out / "elf.ffconcat"
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(lst)
