#!/usr/bin/env python3
"""
Překryvná vrstva do záznamu LIVE
--------------------------------
Video z TikToku obsahuje jen obraz a zvuk – skóre bitvy, dary ani komentáře v něm nejsou (kreslí je až
aplikace). Sběrač si je ale během nahrávání ukládá do <záznam>.events.jsonl. Tenhle skript z nich udělá
titulky ve formátu ASS a vypálí je do kopie videa (<video>_overlay.mp4).

Výstup je 1920×1080 (klasické video na šířku, jako přehrávač na webu u „Poslední LIVE“):
  * uprostřed video na výšku přes celou výšku snímku, vlevo zatím volné místo,
  * vpravo panel „Komentáře“ – nové komentáře přibývají dole, starší se posouvají nahoru,
  * ve videu pruh bitvy se skóre a odpočtem (po konci WIN / LOSE), oznámení darů vlevo dole, velké dary uprostřed,
  * co-host / duel: černé pruhy nad a pod okny se oříznou a obraz se roztáhne do šířky (jako na webu).

Použití (ve složce collector):
    .venv\\Scripts\\python.exe overlay.py "cesta\\k\\video.mp4"            celé video
    .venv\\Scripts\\python.exe overlay.py video.mp4 --start 600 --duration 60   jen ukázka (rychlé)
    .venv\\Scripts\\python.exe overlay.py video.mp4 --frame 615               jeden snímek jako PNG
    --delay 2      posune vše o 2 s později (záporné = dřív), když dary „předbíhají“ obraz
    --events X     soubor událostí, když neleží vedle videa
    --from-db      starší záznam bez souboru událostí: jen dary, stažené ze Supabase (secret klíč z .env)
                   + --start-time "2026-11-23 16:55:43" (přesný začátek videa; jinak se bere minuta z názvu)
Nebo přetáhni MP4 myší na overlay.bat.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- vzhled (barvy ASS = &HAABBGGRR)
FONT = os.getenv("OVERLAY_FONT", "Arial")
PINK, BLUE = "&H5A3DFF&", "&HF2C433&"           # strana hostitelky / soupeře (#FF3D5A, #33C4F2)
GOLD, GREY = "&H4AD5FF&", "&HCFCFCF&"
TOAST_LANES = 3          # kolik oznámení darů může být vidět najednou
TOAST_HOLD = 3.0         # s – jak dlouho oznámení zůstane po posledním daru série
COMBO_GAP = 8.0          # s – pauza, po které se stejný dar počítá jako nová série
BIG_GIFT = 99            # mincí – od kolika se dar ukáže i velký uprostřed
RESULT_HOLD = 180.0      # s – jak dlouho po konci bitvy zůstane výsledek (vítězné kolo)

# rozvržení snímku 1920×1080: [žebříček dárců] [video] [panel komentářů]
CANVAS_W, CANVAS_H = 1920, 1080
MARGIN = 40              # okraj snímku
BOARD_W = 420            # šířka žebříčku vlevo
PANEL_W = 540            # šířka panelu komentářů vpravo
PANEL_GAP = 28           # mezera mezi videem a panely
BOARD_ROWS = 10          # kolik dárců žebříček ukazuje
WATERMARK = os.getenv("OVERLAY_WATERMARK", "galeriehanby.netlify.app")   # prázdné = bez vodoznaku
TITLES = {1: "RICO", 2: "PONGO", 3: "CHARLEY"}  # tituly podle umístění (jako na webu)
MEDALS = {1: ("&H30C2F2&", "&H00648A&"), 2: ("&HDFD6CF&", "&H74685E&"), 3: ("&H5A94D9&", "&H143D6E&")}  # (pozadí, text)
BG_COLOR = "0x0F0F12"    # pozadí snímku (ffmpeg)
MIN_CROP = 6.0           # s – nejkratší úsek s černými pruhy (co-host / duel), který se ořízne
MAX_CROPS = 4            # kolik různých výřezů nejvýš (každý = jedna větev ve filtru ffmpeg)


# ---------------------------------------------------------------- pomocné funkce
def clean(text: str | None, limit: int = 40) -> str:
    """Přezdívky bývají ze „𝐟𝐚𝐧𝐜𝐲“ písmen a emoji – převeď na běžná písmena, emoji vyhoď (font je nemá)."""
    s = unicodedata.normalize("NFKC", text or "")
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        if ord(ch) > 0xFFFF or cat in ("So", "Cs", "Co", "Cn", "Cf", "Mn") or 0xFE00 <= ord(ch) <= 0xFE0F:
            continue
        out.append(" " if cat.startswith("Z") or ch in "\r\n\t" else ch)
    s = re.sub(r"\s+", " ", "".join(out)).strip()
    s = s.replace("\\", "/").replace("{", "(").replace("}", ")")
    for deco, repl in DECOR.items():          # ozdobné „srdíčko“ z cizího písma → ♥ (Arial ho má)
        s = s.replace(deco, repl)
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


# Znaky z exotických písem, které se v přezdívkách používají jako ozdoba (Arial je nemá → libass je nevykreslí
# a zahltí výpis varováním „fontselect: failed to find any fallback with glyph …“).
DECOR = {"ꨄ": "♥", "ᥫ᭡": "♥", "ᥫ": "♥", "᭡": ""}


def run_ffmpeg(cmd: list[str], cwd: str) -> int:
    """Spustí ffmpeg a jeho výpis propustí dál, jen opakovaná varování libass o chybějícím znaku v písmu
    („fontselect: failed to find any fallback …“, chodí u každého snímku) vypíše jen jednou."""
    proc = subprocess.Popen(cmd, cwd=cwd, stderr=subprocess.PIPE)
    out = sys.stderr.buffer if hasattr(sys.stderr, "buffer") else None
    seen: set[bytes] = set()
    buf = b""
    while True:
        chunk = proc.stderr.read1(4096) if hasattr(proc.stderr, "read1") else proc.stderr.read(4096)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if b"fontselect: failed to find any fallback" in line:
                key = line.split(b"glyph", 1)[-1].strip()
                if key in seen:
                    continue
                seen.add(key)
                line += "  (znak se nevykreslí; další stejná varování skrývám)".encode()
            if out:
                out.write(line + b"\n"); out.flush()
        if b"\r" in buf and out:                # průběžný stav (frame=… time=…) se přepisuje na jednom řádku
            head, buf = buf.rsplit(b"\r", 1)
            out.write(head + b"\r"); out.flush()
    if buf and out:
        out.write(buf); out.flush()
    return proc.wait()


def name_of(ev: dict) -> str:
    return clean(ev.get("nick")) or clean(ev.get("user")) or "?"


def ass_time(sec: float) -> str:
    sec = max(sec, 0.0)
    cs = int(round(sec * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def num(n: int) -> str:
    return f"{n:,}".replace(",", " ")                    # 1 820 jako na TikToku


def rect(w: float, h: float) -> str:
    w, h = round(w), round(h)
    return f"m 0 0 l {w} 0 {w} {h} 0 {h}"


def find_ffmpeg(explicit: str | None) -> str:
    cand = explicit or os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not cand or not Path(cand).exists():
        sys.exit("ffmpeg nenalezen – nainstaluj ho (winget install ffmpeg) nebo nastav FFMPEG_PATH.")
    return cand


def probe(ffmpeg: str, video: Path) -> tuple[int, int, float]:
    ffprobe = str(Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix))
    if not Path(ffprobe).exists():
        ffprobe = shutil.which("ffprobe") or ffprobe
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height:format=duration", "-of", "json", str(video)],
                         capture_output=True, text=True, check=True).stdout
    info = json.loads(out)
    st = info["streams"][0]
    return int(st["width"]), int(st["height"]), float(info.get("format", {}).get("duration") or 0)


def find_events(video: Path) -> Path | None:
    stem = re.sub(r"(_overlay)?$", "", video.stem)
    stem = re.sub(r"_dil\d+$", "", stem)
    here = Path(__file__).resolve().parent
    for folder in (video.parent, here / "recordings" / video.parent.name, here / "recordings"):
        p = folder / f"{stem}.events.jsonl"
        if p.exists():
            return p
    return None


def load_events(path: Path) -> list[dict]:
    evs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                evs.append(json.loads(line))
            except json.JSONDecodeError:
                pass                                   # useknutý poslední řádek po pádu PC
    return sorted(evs, key=lambda e: e.get("t", 0))


def part_start(events: list[dict], video: Path) -> float:
    """Čas (epoch) začátku dílu videa = čas 0 ve videu."""
    stem = re.sub(r"_overlay$", "", video.stem)
    parts = [e for e in events if e.get("type") == "part"]
    alt = stem[:-5] if stem.endswith("_dil1") else None   # 1. díl vícedílného záznamu sběrač přejmenuje na _dil1
    for e in parts:
        if e.get("file") in (stem, alt):
            return float(e["t"])
    if len(parts) == 1:
        return float(parts[0]["t"])
    m = re.match(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2})", stem)   # nouzově podle názvu souboru (přesnost na minutu)
    if m:
        return datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M").timestamp()
    sys.exit("Nevím, kdy video začalo (chybí záznam 'part' v událostech). Použij --start-time.")


def load_env() -> None:
    """Hodnoty z collector/.env (když overlay.py běží ručně, ne ze sběrače) – nepřepisuje už nastavené."""
    env = Path(__file__).resolve().with_name(".env")
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def gifts_from_db(streamer: str, t0: float, duration: float) -> list[dict]:
    """Dary ze Supabase pro časový úsek videa (pro záznamy pořízené před ukládáním událostí)."""
    import httpx
    from datetime import timezone
    load_env()
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SECRET_KEY")
    if not url or not key or key == "sb_secret_...":
        sys.exit("--from-db potřebuje SUPABASE_URL a SUPABASE_SECRET_KEY v collector/.env")
    headers = {"apikey": key}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    r = httpx.get(url.rstrip("/") + "/rest/v1/gifts", headers=headers, timeout=30, params=[
        ("select", "ts,user_id,unique_id,nickname,gift_name,gift_id,count,diamonds"),
        ("streamer", f"eq.{streamer}"), ("ts", f"gte.{iso(t0 - 5)}"), ("ts", f"lte.{iso(t0 + duration + 5)}"),
        ("order", "ts"), ("limit", "20000")])
    r.raise_for_status()
    out = []
    for g in r.json():
        cnt = max(int(g["count"] or 1), 1)
        out.append({"t": datetime.fromisoformat(g["ts"].replace("Z", "+00:00")).timestamp(), "type": "gift",
                    "uid": g["user_id"], "user": g["unique_id"], "nick": g["nickname"], "gift": g["gift_name"],
                    "gift_id": g["gift_id"], "count": cnt, "unit": int(g["diamonds"] or 0) // cnt, "streak": False})
    return out


# ---------------------------------------------------------------- tvary a odhad šířky textu
NARROW, WIDE = set("ijlI.,:;!|'()[]{} f t"), set("mwMW@%")


def text_w(s: str, fs: float, bold: bool = False) -> float:
    """Hrubý odhad šířky textu v Arialu (bez fontu nejde změřit přesně) – stačí na velikost bubliny."""
    w = 0.0
    for ch in s:
        if ch in NARROW:
            w += 0.30
        elif ch in WIDE:
            w += 0.86
        elif ch.isupper() or ch.isdigit():
            w += 0.67
        else:
            w += 0.55
    return w * fs * (1.08 if bold else 1.0)


def rrect(w: float, h: float, r: float) -> str:
    """Zaoblený obdélník jako ASS kresba."""
    w, h = round(w), round(h)
    r = max(0, min(round(r), w // 2, h // 2))
    if r == 0:
        return rect(w, h)
    c = round(r * 0.448)                                # řídicí body Bézierovy křivky pro kruhový oblouk (1 − 0,552)
    return (f"m {r} 0 l {w - r} 0 b {w - c} 0 {w} {c} {w} {r} l {w} {h - r} b {w} {h - c} {w - c} {h} {w - r} {h} "
            f"l {r} {h} b {c} {h} 0 {h - c} 0 {h - r} l 0 {r} b 0 {c} {c} 0 {r} 0")


AVATAR_COLORS = ["&H7A5CFF&", "&HE0A33D&", "&H5BC86B&", "&HD86FD6&", "&H3FB3FF&", "&HB07BFF&", "&H6BD4F5&"]


# ---------------------------------------------------------------- obrázky: profilovky jako vrstva PNG nad titulky
# ASS (libass) obrázky kreslit neumí. Profilovky se proto předkreslí do průhledných PNG (jeden obrázek na každý stav
# žebříčku), ffmpeg je přečte jako sekvenci (concat demuxer s délkami) a položí přes hotové titulky. Pod každou
# profilovkou zůstává barevné kolečko s iniciálou z titulků – když fotka chybí, je vidět to.
def avatar_base() -> str | None:
    """Kde jsou profilovky: veřejný bucket avatars v Supabase (avatars/<user_id>), sběrač je tam nahrává."""
    base = (os.getenv("OVERLAY_AVATAR_BASE") or "").strip()
    if base:
        return base.rstrip("/") + "/"
    url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    return f"{url}/storage/v1/object/public/avatars/" if url else None


def fetch_avatars(uids: list[str]) -> dict:
    """Stáhne profilovky (PIL obrázky) podle user_id; co chybí nebo nejde stáhnout, se vynechá."""
    base = avatar_base()
    uids = sorted({u for u in uids if u and u.isdigit()})
    if not base or not uids or os.getenv("OVERLAY_AVATARS", "1").strip().lower() in ("0", "off", "no", "ne"):
        return {}
    try:
        import httpx
        from PIL import Image
    except ImportError as ex:
        print(f"Profilovky přeskočeny (chybí {ex.name}) – v žebříčku zůstanou iniciály.")
        return {}
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO

    def get(uid: str):
        try:
            r = httpx.get(base + uid, timeout=15, follow_redirects=True)
            if r.status_code != 200 or not r.content:
                return uid, None
            im = Image.open(BytesIO(r.content))
            im.load()
            return uid, im.convert("RGB")
        except Exception:
            return uid, None

    with ThreadPoolExecutor(8) as pool:
        got = {u: im for u, im in pool.map(get, uids) if im is not None}
    print(f"Profilovky: {len(got)} z {len(uids)} dárců")
    return got


def round_avatar(im, size: int):
    """Čtvercový výřez fotky jako kolečko (vyhlazený okraj: maska kreslená 4× větší)."""
    from PIL import Image, ImageDraw
    w, h = im.size
    side = min(w, h)
    sq = im.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2)).resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    out = sq.convert("RGBA")
    out.putalpha(mask.resize((size, size), Image.LANCZOS))
    return out


class Pics:
    """Obrázky v jednom obdélníku snímku (box = x, y, š, v) v čase: [(od, do, x, y, klíč, obrázek)]."""

    def __init__(self, box: tuple[int, int, int, int]):
        self.box, self.items = box, []
        self._round: dict[tuple, object] = {}

    def avatar(self, start: float, end: float, x: int, y: int, uid: str, photo, size: int) -> None:
        key = (uid, size)
        if key not in self._round:
            self._round[key] = round_avatar(photo, size)
        self.items.append((start, end, x - self.box[0], y - self.box[1], key, self._round[key]))

    def write(self, folder: Path, end: float) -> Path | None:
        """Vyrobí PNG pro každý stav a seznam pro concat demuxer; None, když není co kreslit."""
        items = [it for it in self.items if it[1] > 0 and it[0] < end]
        if not items:
            return None
        from PIL import Image
        cuts = sorted({0.0, end, *(min(max(it[0], 0.0), end) for it in items), *(min(max(it[1], 0.0), end) for it in items)})
        segs: list[list] = []                            # [od, do, klíč stavu]
        for a, b in zip(cuts, cuts[1:]):
            if b - a < 0.001:
                continue
            state = tuple(sorted((it[2], it[3], it[4]) for it in items if it[0] < b and it[1] > a))
            if segs and segs[-1][2] == state:
                segs[-1][1] = b
            else:
                segs.append([a, b, state])
        files: dict[tuple, str] = {}
        lookup = {(it[2], it[3], it[4]): it[5] for it in items}
        for _, _, state in segs:
            if state in files:
                continue
            img = Image.new("RGBA", (self.box[2], self.box[3]), (0, 0, 0, 0))
            for x, y, key in state:
                pic = lookup[(x, y, key)]
                img.alpha_composite(pic, (x, y))
            name = f"pic{len(files):05d}.png"
            img.save(folder / name, compress_level=1)
            files[state] = name
        lst = folder / "pics.txt"
        lines = ["ffconcat version 1.0"]
        for a, b, state in segs:
            lines += [f"file {files[state]}", f"duration {b - a:.3f}"]
        lines.append(f"file {files[segs[-1][2]]}")       # poslední obrázek ještě jednou (jinak se jeho délka nepočítá)
        lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Obrázková vrstva: {len(files)} různých stavů, {len(segs)} změn")
        return lst


# ---------------------------------------------------------------- stavba titulků
def even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


class Geo:
    """Rozvržení výstupního snímku: vlevo žebříček dárců, uprostřed sloupec s videem, vpravo komentáře.
    Video (w×h = sjednocený rozměr zdroje) se zmenší na celou výšku snímku. Během co-hostu / duelu (černé pruhy
    nad a pod okny) se místo celého videa ukáže jen výřez s okny, roztažený na celou šířku sloupce."""

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.cw, self.ch = CANVAS_W, CANVAS_H
        self.board = (MARGIN, MARGIN, BOARD_W, CANVAS_H - 2 * MARGIN)
        self.panel = (CANVAS_W - MARGIN - PANEL_W, MARGIN, PANEL_W, CANVAS_H - 2 * MARGIN)
        self.col = (MARGIN + BOARD_W + PANEL_GAP, self.panel[0] - PANEL_GAP)   # sloupec videa (od, do)
        self.video = self.fit((0, 0, w, h))
        self.u = self.video[3] / 1280                    # měřítko prvků ve videu vůči 720×1280
        self.crops: list[tuple[float, float, tuple, tuple]] = []   # (od, do [s výstupu], výřez ve w×h, kam na snímku)

    def fit(self, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """Kam na snímek patří obraz / výřez: co největší ve sloupci videa, na střed."""
        col_w = self.col[1] - self.col[0]
        k = min(col_w / box[2], CANVAS_H / box[3])
        dw, dh = even(box[2] * k), even(box[3] * k)
        return self.col[0] + (col_w - dw) // 2, (CANVAS_H - dh) // 2, dw, dh

    place = fit

    def spans(self, end: float) -> list[tuple[float, float, tuple[int, int, int, int]]]:
        """Časová osa [(od, do, kde je obraz)] – mimo co-host celé video, během něj výřez."""
        out, t = [], 0.0
        for s, e, _, dest in sorted(self.crops):
            if s > t:
                out.append((t, s, self.video))
            out.append((max(s, 0.0), e, dest))
            t = max(t, e)
        if t < end:
            out.append((t, end, self.video))
        return out

    def at(self, t: float) -> tuple[tuple[int, int, int, int], bool]:
        """Kde je v čase t (s výstupu) obraz na snímku a jestli je to výřez s okny co-hostu / duelu."""
        for s, e, _, dest in self.crops:
            if s <= t < e:
                return dest, True
        return self.video, False


class Ass:
    def __init__(self, geo: Geo):
        w, h = geo.cw, geo.ch
        self.geo, self.w, self.h, self.lines = geo, w, h, []
        self.avatars: dict = {}                          # user_id → fotka (PIL)
        self.pics = Pics(geo.board)                      # profilovky v žebříčku vlevo
        u = geo.u
        self.u = u
        o, s = max(1, round(2 * u)), max(1, round(1 * u))
        self.header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Shape,{FONT},10,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: Text,{FONT},{round(24*u)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: Shadowed,{FONT},{round(24*u)},&H00FFFFFF,&H00FFFFFF,&H50000000,&H80000000,0,0,0,0,100,100,0,0,1,{o},{s},7,0,0,0,1
Style: Big,{FONT},{round(44*u)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,{round(3*u)},{round(2*u)},5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def add(self, start: float, end: float, style: str, text: str, layer: int = 0) -> None:
        if end - start >= 0.02 and end > 0:
            self.lines.append((start, f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}"))

    def shape(self, start, end, x, y, drawing, color, alpha="&H00&", layer=1, extra=""):
        self.add(start, end, "Shape", rf"{{\an7\pos({round(x)},{round(y)})\p1\bord0\shad0\c{color}\1a{alpha}{extra}}}{drawing}",
                 layer)

    def dump(self) -> str:
        return self.header + "\n".join(l for _, l in sorted(self.lines, key=lambda x: x[0])) + "\n"


def build_gifts(ass: Ass, gifts: list[dict], vt) -> None:
    """Dary seskupí do sérií (stejný dárce + dar); každá série = bublina jako v TikToku s rostoucím xN."""
    combos: list[dict] = []
    open_: dict[tuple, dict] = {}
    for e in gifts:
        key = (e.get("uid") or e.get("user"), e.get("gift_id") or e.get("gift"))
        c = open_.get(key)
        if c is None or e["t"] - c["steps"][-1][0] > COMBO_GAP:
            c = {"ev": e, "steps": []}
            combos.append(c)
            open_[key] = c
        count = int(e.get("count") or 1)
        if not c["steps"] or count != c["steps"][-1][1]:
            c["steps"].append((e["t"], count))
        c["last"] = e["t"]
        if not e.get("streak"):
            open_.pop(key, None)                        # série skončila

    u = ass.u
    ph, pad, av = round(62 * u), round(5 * u), round(52 * u)
    fs_name, fs_sub, fs_cnt = round(23 * u), round(20 * u), round(48 * u)
    lane_free = [-1e9] * TOAST_LANES
    for c in sorted(combos, key=lambda c: c["steps"][0][0]):
        start, end = vt(c["steps"][0][0]), vt(c["last"]) + TOAST_HOLD
        lane = next((i for i in range(TOAST_LANES) if lane_free[i] <= start), None)
        if lane is None:
            lane = min(range(TOAST_LANES), key=lambda i: lane_free[i])
        lane_free[lane] = end
        (rx, ry, rw, rh), _ = ass.geo.at(start)          # bubliny vlevo dole v obraze (i ve výřezu duelu)
        x = rx + round(14 * u)
        e, y = c["ev"], round(ry + rh - 28 * u - ph - lane * (ph + 12 * u))
        who, gift = name_of(e), clean(e.get("gift"), 22) or "dárek"
        sub = f"poslal(a) {gift}"
        pw = pad + av + round(10 * u) + max(text_w(who, fs_name, True), text_w(sub, fs_sub)) + round(20 * u)
        col = AVATAR_COLORS[sum(map(ord, str(e.get("uid") or who))) % len(AVATAR_COLORS)]
        fade = r"\fad(180,300)"
        slide = rf"\move({x - 40},{y},{x},{y},0,180)"
        # bublina, avatar s iniciálou, jméno a dar
        ass.add(start, end, "Shape", rf"{{\an7{slide}\p1\bord0\shad0\c&H000000&\1a&H70&{fade}}}{rrect(pw, ph, ph / 2)}", 3)
        ass.add(start, end, "Shape", rf"{{\an7\move({x - 40 + pad},{y + pad},{x + pad},{y + pad},0,180)\p1\bord0\shad0"
                                     rf"\c{col}{fade}}}{rrect(av, av, av / 2)}", 4)
        ass.add(start, end, "Text", rf"{{\an5\move({x - 40 + pad + av // 2},{y + ph // 2},{x + pad + av // 2},{y + ph // 2},0,180)"
                                    rf"\b1\fs{round(26*u)}{fade}}}{initial(who)}", 5)
        tx = x + pad + av + round(10 * u)
        ass.add(start, end, "Text", rf"{{\an1\move({tx - 40},{y + ph // 2 + 1},{tx},{y + ph // 2 + 1},0,180)\b1\fs{fs_name}"
                                    rf"{fade}}}{who}", 5)
        ass.add(start, end, "Text", rf"{{\an7\move({tx - 40},{y + ph // 2 + round(3*u)},{tx},{y + ph // 2 + round(3*u)},0,180)"
                                    rf"\fs{fs_sub}\c&HE6E6E6&{fade}}}{sub}", 5)
        # xN vedle bubliny – při každém zvýšení „poskočí“
        cx = round(x + pw + 10 * u)
        steps = c["steps"]
        for i, (t, count) in enumerate(steps):
            s = vt(t)
            nxt = vt(steps[i + 1][0]) if i + 1 < len(steps) else end
            f = (r"\fad(120,0)" if i == 0 else "") + (r"\fad(0,300)" if i == len(steps) - 1 and i > 0 else "")
            if i == 0 and len(steps) == 1:
                f = r"\fad(120,300)"
            pop = r"\fscx150\fscy150\t(0,160,\fscx100\fscy100)"
            ass.add(s, nxt, "Shadowed", rf"{{\an4\pos({cx},{y + ph // 2})\b1\i1\fs{fs_cnt}\bord{round(3*u)}\3c&H552CFE&"
                                        rf"\shad0{pop}{f}}}x{count}", 6)
        total = int(e.get("unit") or 0) * steps[-1][1]
        if total >= BIG_GIFT:
            text = (rf"{{\pos({rx + rw // 2},{round(ry + rh * 0.36)})\fad(200,400)\fscx60\fscy60\t(0,250,\fscx110\fscy110)"
                    rf"\t(250,450,\fscx100\fscy100)}}{who}\N{{\c{GOLD}}}{gift} x{steps[-1][1]}"
                    rf"{{\fs{round(26*u)}\c&HFFFFFF&}}\N{total} mincí")
            ass.add(start, start + 4.0, "Big", text, layer=7)


def wrap(text: str, fs: float, max_w: float, max_lines: int = 2) -> list[str]:
    """Zalomí text podle odhadnuté šířky; co se nevejde, zkrátí se třemi tečkami."""
    words, lines, cur = text.split(" "), [], ""
    for wd in words:
        cand = (cur + " " + wd).strip()
        if text_w(cand, fs) <= max_w or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = wd
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip() + "…"
    out = []
    for ln in lines:                                   # jedno extrémně dlouhé slovo
        while text_w(ln, fs) > max_w and len(ln) > 4:
            ln = ln[:-2].rstrip("…") + "…"
        out.append(ln)
    return out


def initial(name: str) -> str:
    return next((ch for ch in name if ch.isalnum()), "?").upper()


def draw_panel(ass: Ass, box: tuple[int, int, int, int], title: str, until: float) -> None:
    """Tmavý panel s rámečkem a hlavičkou (jako karta na webu)."""
    px, py, pw, ph = box
    ass.shape(0, until, px, py, rrect(pw, ph, 16), "&H3A3A3A&", layer=0)
    ass.shape(0, until, px + 2, py + 2, rrect(pw - 4, ph - 4, 14), "&H221E1E&", layer=0)
    ass.add(0, until, "Text", rf"{{\an4\pos({px + 24},{py + 34})\b1\fs28\c&HAAAAAA&}}{title}", 1)
    ass.shape(0, until, px + 2, py + 66, rect(pw - 4, 2), "&H3A3A3A&", layer=1)


def board_rows(ass: Ass, start: float, end: float, order: list[dict], y0: int, row_h: int, who_now: str,
               titles: bool) -> None:
    """Řádky žebříčku: pořadí (medaile), avatar s iniciálou, jméno (u top 3 celkově titul), mince vpravo."""
    px, _, pw, _ = ass.geo.board
    av, fs_name, fs_cnt = 44, 26, 26
    for rank, d in enumerate(order, 1):
        y = y0 + (rank - 1) * row_h
        cy = y + row_h // 2
        if d["key"] == who_now:                         # právě daroval: řádek krátce zvýrazněný
            ass.shape(start, min(end, start + 2.5), px + 10, y + 3, rrect(pw - 20, row_h - 6, 12), "&H5A3DFF&",
                      "&HB0&", layer=1, extra=r"\fad(150,600)")
        medal = MEDALS.get(rank)
        ass.add(start, end, "Text", rf"{{\an5\pos({px + 38},{cy})\b1\fs28"
                                    rf"\c{medal[0] if medal else '&HBEBEBE&'}}}{rank}", 3)
        ax = px + 62
        col = AVATAR_COLORS[sum(map(ord, d["key"])) % len(AVATAR_COLORS)]
        ass.shape(start, end, ax, cy - av // 2, rrect(av, av, av / 2), col, layer=2)
        ass.add(start, end, "Text", rf"{{\an5\pos({ax + av // 2},{cy})\b1\fs22}}{initial(d['who'])}", 3)
        photo = ass.avatars.get(d["key"])
        if photo is not None:                           # fotka přes kolečko s iniciálou (vrstva PNG nad titulky)
            ass.pics.avatar(start, end, ax, cy - av // 2, d["key"], photo, av)
        cnt = num(d["coins"])
        cnt_w = text_w(cnt, fs_cnt, True)
        ass.add(start, end, "Text", rf"{{\an6\pos({px + pw - 22},{cy})\b1\fs{fs_cnt}\c&H4AD5FF&}}{cnt}", 3)
        nx = ax + av + 12
        name_w = px + pw - 22 - cnt_w - 14 - nx
        name = d["who"]
        while len(name) > 2 and text_w(name, fs_name, True) > name_w:
            name = name[:-2].rstrip() + "…"
        if titles and medal:                            # titul (RICO / PONGO / CHARLEY) nad jménem
            ttl = TITLES[rank]
            tw = text_w(ttl, 16, True) + 14
            ass.shape(start, end, nx, cy - 30, rrect(tw, 22, 6), medal[0], layer=2)
            ass.add(start, end, "Text", rf"{{\an5\pos({round(nx + tw / 2)},{cy - 19})\b1\fs16\c{medal[1]}}}{ttl}", 3)
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy + 12})\b1\fs{fs_name}}}{name}", 3)
        else:
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy})\b1\fs{fs_name}}}{name}", 3)


def build_board(ass: Ass, gifts: list[dict], vt, video_end: float, alltime: list[dict] | None = None) -> None:
    """Vlevo průběžný žebříček dárců tohoto vysílání; pod ním (když jsou data z databáze) celkové top 3
    s tituly RICO / PONGO / CHARLEY = stav před vysíláním + dary z videa. Po každém dokončeném daru se přepočítá."""
    px, py, pw, ph = ass.geo.board
    forever = video_end + 60
    draw_panel(ass, ass.geo.board, "Top dárci vysílání", forever)
    top = py + 76
    before: dict[str, dict] = {}                        # celkem před vysíláním (z databáze)
    for r in alltime or []:
        key = str(r.get("user_id") or "")
        if key and int(r.get("diamonds") or 0) > 0:
            before[key] = {"key": key, "who": clean(r.get("nickname")) or clean(r.get("unique_id")) or "?",
                           "coins": int(r["diamonds"]), "first": 0.0}
    live_n = BOARD_ROWS if not before else BOARD_ROWS - 1
    live_h = 84 if not before else 64
    sec_y = top + live_n * live_h + 10                  # oddíl „Celkově“
    if before:
        ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 2), "&H3A3A3A&", layer=1)
        ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{sec_y + 30})\b1\fs24\c&HAAAAAA&}}Celkově – top 3", 1)
    totals: dict[str, dict] = {}
    states: list[tuple[float, list[dict], list[dict], str]] = []   # (čas, vysílání, celkově, kdo právě daroval)

    def overall() -> list[dict]:
        merged = {k: dict(v) for k, v in before.items()}
        for k, d in totals.items():
            m = merged.setdefault(k, {"key": k, "who": d["who"], "coins": 0, "first": d["first"]})
            m["coins"] += d["coins"]
            m["who"] = d["who"]
        return sorted(merged.values(), key=lambda d: (-d["coins"], d["first"]))[:3]

    if before:
        states.append((float("-inf"), [], overall(), ""))
    for e in gifts:
        if e.get("streak"):
            continue                                    # série ještě běží – počítá se až její konec
        coins = int(e.get("unit") or 0) * max(int(e.get("count") or 1), 1)
        if coins <= 0:
            continue
        key = str(e.get("uid") or e.get("user") or name_of(e))
        d = totals.setdefault(key, {"key": key, "who": name_of(e), "coins": 0, "first": e["t"]})
        d["coins"] += coins
        d["who"] = name_of(e)
        order = sorted(totals.values(), key=lambda d: (-d["coins"], d["first"]))[:live_n]
        states.append((e["t"], [dict(d) for d in order], overall() if before else [], key))
    first_gift = next((vt(s[0]) for s in states if s[1]), forever)
    ass.add(0, first_gift, "Text", rf"{{\an5\pos({px + pw // 2},{top + live_n * live_h // 2})\fs26\c&H808080&}}"
                                   "Zatím žádné dary", 1)
    for i, (t, order, best, who_now) in enumerate(states):
        start = vt(t) if t != float("-inf") else -1.0
        end = vt(states[i + 1][0]) if i + 1 < len(states) else vt(video_end)
        if end - start < 0.02:
            continue
        board_rows(ass, start, end, order, top, live_h, who_now, titles=False)
        if best:
            board_rows(ass, start, end, best, sec_y + 58, 84, who_now, titles=True)


def build_watermark(ass: Ass, video_end: float) -> None:
    """Adresa webu průhledně v pravém dolním rohu obrazu (i ve výřezu duelu)."""
    text = clean(WATERMARK, 60)
    if not text:
        return
    u = ass.u
    for s, e, (rx, ry, rw, rh) in ass.geo.spans(video_end + 60):
        ass.add(s, e, "Shadowed", rf"{{\an3\pos({rx + rw - round(16 * u)},{ry + rh - round(14 * u)})\b1\fs{round(24 * u)}"
                                  rf"\1a&H50&\3a&H90&\4a&HB0&}}{text}", 6)


def build_comments(ass: Ass, comments: list[dict], vt, video_end: float) -> None:
    """Panel „Komentáře“ vpravo od videa (jako na webu): avatar s iniciálou, jméno šedě, text bíle.
    Nový komentář přibude dole, ostatní se posunou nahoru; co přeteče nad hlavičku panelu, zmizí."""
    px, py, pw, ph = ass.geo.panel
    forever = video_end + 60
    draw_panel(ass, ass.geo.panel, "Komentáře", forever)
    top, bottom = py + 70, py + ph - 16                  # oblast seznamu
    clip = rf"\clip({px},{top},{px + pw},{py + ph - 4})"

    first = vt(comments[0]["t"]) if comments else forever
    ass.add(0, first, "Text", rf"{{\an5\pos({px + pw // 2},{(top + bottom) // 2})\fs26\c&H808080&}}"
                              "Zatím žádné komentáře", 1)
    if not comments:
        return

    fs_n, fs_t, av, pad, gap = 24, 30, 48, 8, 10
    line_h, name_h = round(fs_t * 1.04), round(fs_n * 1.15)   # řádkování, jak ho kreslí libass
    ax = px + 22                                         # avatar
    tx = ax + av + 14                                    # jméno a text
    max_text_w = px + pw - 24 - tx

    def row(c: dict) -> dict:
        who = name_of(c)
        lines = wrap(clean(c.get("text"), 220) or "(emoji)", fs_t, max_text_w, max_lines=4)
        h = max(pad + name_h + line_h * len(lines) + pad, av + 2 * pad)
        col = AVATAR_COLORS[sum(map(ord, str(c.get("user") or who))) % len(AVATAR_COLORS)]
        return {"who": who, "lines": lines, "h": h, "col": col}

    rows = [row(c) for c in comments]
    for i, e in enumerate(comments):
        start = vt(e["t"])
        end = vt(comments[i + 1]["t"]) if i + 1 < len(comments) else vt(video_end)
        if end - start < 0.02:
            continue
        shift = rows[i]["h"] + gap                      # o kolik se starší posunou nahoru
        y = bottom
        for depth, j in enumerate(range(i, max(-1, i - 30), -1)):   # odspodu: nejnovější první
            r = rows[j]
            y -= r["h"]
            if y + r["h"] < top:
                break                                   # celý nad hlavičkou – starší už nejsou vidět
            dy = 24 if depth == 0 else shift
            fx = r"\fad(150,0)" if depth == 0 else ""
            r_end = end
            if y < top:                                 # nevejde se celý → při posunu nahoru plynule zmizí
                if y + shift < top:
                    break                               # nebyl celý vidět už předtím
                r_end, fx = min(end, start + 0.25), r"\fad(0,200)"
            ay = y + pad
            ass.add(start, r_end, "Shape", rf"{{\an7\move({ax},{ay + dy},{ax},{ay},0,180){clip}\p1\bord0\shad0"
                                         rf"\c{r['col']}{fx}}}{rrect(av, av, av / 2)}", 2)
            ass.add(start, r_end, "Text", rf"{{\an5\move({ax + av // 2},{ay + av // 2 + dy},{ax + av // 2},{ay + av // 2},0,180)"
                                        rf"{clip}\b1\fs22{fx}}}{initial(r['who'])}", 3)
            body = r"\N".join(r["lines"])
            ass.add(start, r_end, "Text", rf"{{\an7\move({tx},{y + pad - 2 + dy},{tx},{y + pad - 2},0,180){clip}{fx}"
                                        rf"\b1\fs{fs_n}\c&HBEBEBE&}}{r['who']}\N{{\b0\fs{fs_t}\c&HFFFFFF&}}{body}", 3)
            y -= gap


def our_side(events: list[dict], streamer: str) -> str | None:
    """ID hostitelky v bitvě: z události 'owner', podle display_id, nebo podle toho, čí skóre roste po našich darech."""
    for e in events:
        if e.get("type") == "owner" and e.get("id"):
            return str(e["id"])
    for e in events:
        if e.get("type") == "battle":
            for aid, a in (e.get("anchors") or {}).items():
                if (a.get("display_id") or "").lower() == streamer.lower():
                    return aid
    votes: dict[str, int] = {}
    gifts = [e["t"] for e in events if e.get("type") == "gift" and not e.get("streak")]
    prev: dict[str, int] = {}
    for e in events:
        if e.get("type") != "score":
            continue
        for aid, sc in (e.get("scores") or {}).items():
            if sc > prev.get(aid, 0) and any(0 <= e["t"] - g <= 3 for g in gifts):
                votes[aid] = votes.get(aid, 0) + 1
            prev[aid] = sc
    return max(votes, key=votes.get) if votes else None


def parse_battles(events: list[dict]) -> list[dict]:
    """Bitvy z událostí: {id, start, end_at, finish, scores:[(t,{aid:sc})], result} (časy = hodiny PC)."""
    st_offsets = [e["t"] - e["st"] / 1000 for e in events if e.get("st")]
    clock = statistics.median(st_offsets) if st_offsets else 0.0       # rozdíl hodin PC vs. TikTok
    battles: list[dict] = []
    cur: dict | None = None
    finish_actions = ("FINISH", "LINK_MIC_BATTLE_BATTLE_ACTION_CUT_SHORT")
    for e in events:
        typ, bid = e.get("type"), e.get("battle_id")
        if typ == "battle":
            action = e.get("action", "")
            if action not in ("OPEN", "ACCEPT") + finish_actions:
                continue                                # pozvánky, odmítnutí apod. pruh nezobrazí
            if cur is None or cur["id"] != bid:
                start = e["t"]
                if e.get("start_ms") and action in ("OPEN", "ACCEPT") and clock:
                    start = min(e["t"], e["start_ms"] / 1000 + clock)
                cur = {"id": bid, "start": start, "end_at": None, "finish": None, "scores": [], "result": {},
                       "combo": {}, "combo_end": {}}
                battles.append(cur)
            if e.get("combo"):                          # série výher od TikToku: při startu / po konci
                cur["combo_end" if action in finish_actions else "combo"] = dict(e["combo"])
            end_ms = e.get("end_ms") or ((e.get("start_ms") or 0) + 1000 * (e.get("duration") or 0))
            if e.get("start_ms") and end_ms and cur["end_at"] is None:
                cur["end_at"] = end_ms / 1000 + clock
            if e.get("scores"):
                cur["scores"].append((e["t"], dict(e["scores"])))
            if action in finish_actions:
                cur["finish"] = e["t"]
                cur["result"] = {k: v.get("score", 0) for k, v in (e.get("result") or {}).items()}
        elif typ == "score" and e.get("scores"):
            if cur is None or cur["id"] != bid:
                cur = {"id": bid, "start": e["t"], "end_at": None, "finish": None, "scores": [], "result": {},
                       "combo": {}, "combo_end": {}}
                battles.append(cur)
            cur["scores"].append((e["t"], dict(e["scores"])))
    return battles


# Časové značky: záznam z TikToku umí uprostřed „resetovat hodiny“ (skok o dny, snímky bez pts, zvuk mírně
# pozpátku) – přehrávač to přejde, ale kodér/muxer MP4 skončí chybou („Packet duration … out of range“).
# Obraz: čas běží dál o skutečný rozdíl mezi snímky, nesmyslný skok (záporný, > max_gap s, chybějící pts)
# nebo podezřele malý (< 5 ms) se nahradí jedním snímkem (1/30 s).
# První snímek se pozná podle N, ne podle isnan(PREV_INPTS): po snímku bez pts je PREV_INPTS taky NaN
# a výraz by se „resetoval“ zpět na původní (rozbitý) čas → ffmpeg zahodil desítky sekund obrazu.
def fix_pts(max_gap: float = 5.0) -> str:
    return ("setpts='if(eq(N,0),PTS-STARTPTS,"
            f"if(gt(PTS-PREV_INPTS,0.005/TB)*lt(PTS-PREV_INPTS,{max_gap:g}/TB),PREV_OUTPTS+PTS-PREV_INPTS,"
            "PREV_OUTPTS+1/(30*TB)))'")


def normalize_vf(w: int, h: int) -> str:
    """Obraz v pevném rozměru w×h (při změně rozlišení uprostřed videa se zmenší a doplní okraji)."""
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease:eval=frame,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:eval=frame,setsar=1")


def detect_crops(ffmpeg: str, video: Path, w: int, h: int, offset: float, length: float) -> list[tuple]:
    """Úseky, kdy má obraz nahoře a dole černé pruhy (co-host / duel – TikTok posílá vždy 9:16 a okna jsou
    uprostřed). Projde jen klíčové snímky (rychlé i u dvouhodinového videa) přes cropdetect.
    Vrací [(od, do, (x, y, šířka, výška))] v sekundách výstupu a v souřadnicích obrazu w×h."""
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-skip_frame", "nokey", "-reinit_filter", "0"]
    if offset:
        cmd += ["-ss", f"{offset:.3f}"]
    cmd += ["-i", str(video)]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    # klíčové snímky bývají po 2–4 s → skok do 30 s je skutečná mezera, ne rozbitá časová značka
    cmd += ["-an", "-vf", f"{normalize_vf(w, h)},{fix_pts(30)},cropdetect=limit=24:round=2:reset=1:skip=0", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=1800)
    except (subprocess.TimeoutExpired, OSError) as ex:
        print(f"Hledání oken co-hostu přeskočeno ({ex}) – video bude bez ořezu.")
        return []
    samples: list[tuple[float, tuple | None]] = []
    for m in re.finditer(r"\bt:(-?[\d.]+).*?crop=(\d+):(\d+):(\d+):(\d+)", r.stderr):
        t = float(m.group(1))
        cw, ch, cx, cy = map(int, m.groups()[1:])
        mid = cy + ch / 2
        ok = 0.2 * h < ch < 0.92 * h and cw > 0.6 * w and abs(mid - h / 2) < 0.15 * h
        samples.append((t, (cx, cy, cw, ch) if ok else None))
    samples.sort(key=lambda s: s[0])
    tol = 0.03 * h

    def similar(a: tuple, b: tuple) -> bool:
        return all(abs(p - q) <= tol for p, q in zip(a, b))

    def union(boxes: list[tuple]) -> tuple[int, int, int, int]:
        x0 = min(b[0] for b in boxes) // 2 * 2
        y0 = min(b[1] for b in boxes) // 2 * 2
        x1 = min(w, max(b[0] + b[2] for b in boxes))
        y1 = min(h, max(b[1] + b[3] for b in boxes))
        return x0, y0, (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2

    # Přesnost hranic = rozestup klíčových snímků (pár sekund). Konec se bere u posledního snímku s pruhy (+0,5 s):
    # radši chvilku černé pruhy navíc, než aby po konci co-hostu zůstal přiblížený výřez obrazu jedné osoby.
    runs: list[dict] = []
    cur: dict | None = None
    for i, (t, box) in enumerate(samples):
        nxt = min(samples[i + 1][0] if i + 1 < len(samples) else t + 2.0, t + 0.5)
        if box and cur and similar(box, cur["last"]):
            cur["end"], cur["last"] = nxt, box
            cur["boxes"].append(box)
            continue
        if cur:
            runs.append(cur)
        cur = {"start": t, "end": nxt, "boxes": [box], "last": box} if box else None
    if cur:
        runs.append(cur)
    runs = [r for r in runs if r["end"] - r["start"] >= MIN_CROP and len(r["boxes"]) >= 2]
    # podobné výřezy sloučit (každý jiný výřez = další větev filtru); nejvýš MAX_CROPS nejdelších
    groups: list[dict] = []
    for r in runs:
        box = union(r["boxes"])
        g = next((g for g in groups if similar(box, g["box"])), None)
        if g is None:
            groups.append({"box": box, "boxes": [box], "runs": [r]})
        else:
            g["boxes"].append(box)
            g["box"] = union(g["boxes"])
            g["runs"].append(r)
    groups.sort(key=lambda g: -sum(r["end"] - r["start"] for r in g["runs"]))
    out = []
    for g in groups[:MAX_CROPS]:
        out += [(max(r["start"], 0.0), r["end"], g["box"]) for r in g["runs"]]
    return sorted(out)


def battle_window(b: dict, nxt: dict | None, video_end: float) -> float:
    if b["finish"]:
        stop = b["finish"] + RESULT_HOLD
    elif b["end_at"]:
        stop = b["end_at"] + RESULT_HOLD
    else:
        stop = (b["scores"][-1][0] if b["scores"] else b["start"]) + 60
    return min(stop, video_end, nxt["start"] if nxt is not None else stop)


def build_battles(ass: Ass, battles: list[dict], ours: str | None, vt, video_end: float) -> None:
    u = ass.u
    bh = round(30 * u)
    fs = round(24 * u)
    PINK_C, BLUE_C = "&H552CFE&", "&HF6B34F&"            # #FE2C55, #4FB3F6
    for i, b in enumerate(battles):
        stop = battle_window(b, battles[i + 1] if i + 1 < len(battles) else None, video_end)
        s0, s1 = vt(b["start"]), vt(stop)
        for probe_t in (s0 + min(10.0, max(s1 - s0, 0) / 2), max(s0, 0.0) + 0.5, s0 + 1.0):
            (rx, ry, rw, rh), cropped = ass.geo.at(probe_t)
            if cropped:
                break
        if cropped:                                      # výřez s okny duelu: pruh přes horní okraj oken (jako web)
            bx, bw, by = rx + round(6 * u), rw - round(12 * u), ry + round(6 * u)
        else:                                            # okna nenalezena: pruh nahoře v obraze
            bx, bw, by = rx, rw, ry + round(rh * 0.035)
        panel_top = by + bh
        timeline: list[tuple[float, int, int]] = [(b["start"], 0, 0)]
        for t, sc in b["scores"]:
            me = ours if ours in sc else (next(iter(sc)) if sc else None)
            timeline.append((t, sc.get(me, 0) if me else 0, sum(v for k, v in sc.items() if k != me)))
        if b["result"]:
            me = ours if ours in b["result"] else next(iter(b["result"]))
            timeline.append((b["finish"], b["result"].get(me, 0), sum(v for k, v in b["result"].items() if k != me)))
        # pruh se skóre
        for j, (t, mine, other) in enumerate(timeline):
            s = vt(t)
            e = vt(timeline[j + 1][0]) if j + 1 < len(timeline) else vt(stop)
            if e <= s:
                continue
            frac = 0.5 if mine + other == 0 else min(max(mine / (mine + other), 0.08), 0.92)
            lw = round(bw * frac)
            ass.shape(s, e, bx, by, rect(lw, bh), PINK_C)
            ass.shape(s, e, bx + lw, by, rect(bw - lw, bh), BLUE_C)
            ass.shape(s, e, bx + lw - round(2 * u), by, rect(round(4 * u), bh), "&HFFFFFF&", "&H50&", layer=2)
            ass.add(s, e, "Shadowed", rf"{{\an4\pos({bx + round(10*u)},{by + bh // 2})\b1\fs{fs}\bord{max(1, round(1.5*u))}}}"
                                      + num(mine), layer=3)
            ass.add(s, e, "Shadowed", rf"{{\an6\pos({bx + bw - round(10*u)},{by + bh // 2})\b1\fs{fs}\bord{max(1, round(1.5*u))}}}"
                                      + num(other), layer=3)
        # pilulka s odpočtem (během bitvy) / „Vítězné kolo“ (po konci)
        ph, cx = round(34 * u), bx + bw // 2

        def pill(s0: float, s1: float, label: str) -> None:
            pw = text_w(label, round(22 * u), True) + round(30 * u)
            ass.shape(s0, s1, cx - pw / 2, panel_top, rrect(pw, ph, ph / 2), "&H000000&", "&H60&", layer=3)
            ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{panel_top + ph // 2})\b1\fs{round(22*u)}}}{label}", layer=4)

        end_at = min(x for x in (b["end_at"], b["finish"]) if x) if (b["end_at"] or b["finish"]) else None
        if b["end_at"]:
            t = b["start"]
            while t < end_at:
                left = max(int(end_at - t + 0.999), 0)
                pill(vt(t), vt(min(t + 1, end_at)), f"{left // 60:02d}:{left % 60:02d}")
                t += 1
        # odznaky v rozích oken: během duelu série výher („WIN x8“), po konci WIN xN / LOSE
        fsb, bdh = round(22 * u), round(32 * u)
        by2 = panel_top + round(10 * u) if cropped else panel_top + ph + round(8 * u)

        def badge(s0: float, s1: float, side: int, label: str, col: str) -> None:
            if s1 <= s0:
                return
            bwid = text_w(label, fsb, True) + round(24 * u)
            xx = bx + round(10 * u) if side == 0 else bx + bw - round(10 * u) - bwid
            ass.shape(s0, s1, xx, by2, rrect(bwid, bdh, bdh / 2), "&H202020&", "&H50&", layer=3, extra=r"\fad(200,200)")
            ass.add(s0, s1, "Text", rf"{{\an5\pos({round(xx + bwid / 2)},{by2 + bdh // 2})\b1\i1\fs{fsb}\c{col}\fad(200,200)}}{label}", 4)

        def sides(d: dict) -> tuple[int, int]:
            if not d:
                return 0, 0
            me = ours if ours in d else next(iter(d))
            return int(d.get(me, 0)), int(max((v for k, v in d.items() if k != me), default=0))

        streak = sides(b["combo"])
        if not b["combo"]:                              # TikTok sérii neposlal → spočítej z předchozích duelů v záznamu
            k = 0
            for prev in reversed(battles[:i]):
                if prev.get("won") is True:
                    k += 1
                else:
                    break
            streak = (k, 0)
        battle_end = b["finish"] or stop
        for side in (0, 1):
            if streak[side] > 0:
                badge(vt(b["start"]), vt(battle_end), side, f"WIN x{streak[side]}", GOLD)
        if b["finish"]:
            pill(vt(b["finish"]), vt(stop), "Vítězné kolo")
            final = timeline[-1]
            if final[1] == final[2]:
                labels = ("DRAW", "DRAW")
            else:
                labels = ("WIN", "LOSE") if final[1] > final[2] else ("LOSE", "WIN")
            b["won"] = labels[0] == "WIN"
            after = sides(b["combo_end"]) if b["combo_end"] else (
                (streak[0] + 1 if labels[0] == "WIN" else 0), (streak[1] + 1 if labels[1] == "WIN" else 0))
            for side, lab in enumerate(labels):
                text = f"WIN x{after[side]}" if lab == "WIN" and after[side] > 1 else lab
                badge(vt(b["finish"]), vt(stop), side, text, GOLD if lab == "WIN" else "&HDDDDDD&")
            # velký nápis uprostřed na pár sekund (jako animace v aplikaci)
            big = "WIN" if labels[0] == "WIN" else ("DRAW" if labels[0] == "DRAW" else "LOSE")
            ymid = ry + rh // 2
            ass.add(vt(b["finish"]), vt(b["finish"]) + 3.0, "Big",
                    rf"{{\pos({cx},{ymid})\fs{round(72*u)}\i1\c{GOLD if big == 'WIN' else '&HDDDDDD&'}"
                    rf"\fscx40\fscy40\t(0,250,\fscx115\fscy115)\t(250,450,\fscx100\fscy100)\fad(100,400)}}{big}", 8)


def build_ass(events: list[dict], t0: float, delay: float, geo: Geo, duration: float, offset: float = 0.0,
              alltime: list[dict] | None = None, avatars: bool = True) -> Ass:
    streamer = next((e.get("streamer") for e in events if e.get("type") == "meta"), "") or ""
    ass = Ass(geo)
    if avatars:                                          # dárci z videa + celkové top 3 před vysíláním
        uids = [str(e.get("uid") or "") for e in events if e.get("type") == "gift"]
        uids += [str(r.get("user_id") or "") for r in (alltime or [])[:3]]
        ass.avatars = fetch_avatars(uids)

    def vt(t: float) -> float:
        return t - t0 + delay - offset

    video_end = t0 + duration if duration else max((e["t"] for e in events), default=t0)
    gifts = [e for e in events if e.get("type") == "gift"]
    build_board(ass, gifts, vt, video_end, alltime)
    build_comments(ass, [e for e in events if e.get("type") == "comment"], vt, video_end)
    build_gifts(ass, gifts, vt)
    build_watermark(ass, vt(video_end))
    build_battles(ass, parse_battles(events), our_side(events, streamer), vt, video_end)
    return ass


def compose_graph(geo: Geo, pics: tuple[int, int] | None = None) -> str:
    """filter_complex: pozadí 1920×1080, na něm video (mimo co-host) a výřezy s okny (během co-hostu), pak titulky."""
    groups: list[tuple[tuple, tuple, list]] = []         # (výřez, kam, [(od, do)])
    for s, e, box, dest in geo.crops:
        g = next((g for g in groups if g[0] == box), None)
        if g is None:
            groups.append((box, dest, [(s, e)]))
        else:
            g[2].append((s, e))
    n = len(groups)
    vx, vy, vw, vh = geo.video
    head = f"[0:v]{normalize_vf(geo.w, geo.h)},{fix_pts()},fps=30"
    parts = [head + (f",split={n + 1}" + "".join(f"[s{i}]" for i in range(n + 1)) if n else "[s0]")]
    parts.append(f"[s0]scale={vw}:{vh}[v0]")
    for i, (box, dest, _) in enumerate(groups, 1):
        parts.append(f"[s{i}]crop={box[2]}:{box[3]}:{box[0]}:{box[1]},scale={dest[2]}:{dest[3]}[c{i}]")
    parts.append(f"color=c={BG_COLOR}:s={geo.cw}x{geo.ch}:r=30[bg]")
    spans = lambda lst: "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in lst)
    every = [se for g in groups for se in g[2]]
    hide = f":enable='not({spans(every)})'" if every else ""
    parts.append(f"[bg][v0]overlay=x={vx}:y={vy}:shortest=1{hide}[o0]")
    for i, (_, dest, lst) in enumerate(groups, 1):
        parts.append(f"[o{i - 1}][c{i}]overlay=x={dest[0]}:y={dest[1]}:enable='{spans(lst)}'[o{i}]")
    if pics:                                             # profilovky (vstup 1 = sekvence PNG) až přes titulky
        parts.append(f"[o{n}]ass=overlay.ass[t]")
        parts.append(f"[t][1:v]overlay=x={pics[0]}:y={pics[1]}:shortest=1:eof_action=repeat[out]")
    else:
        parts.append(f"[o{n}]ass=overlay.ass[out]")
    return ";".join(parts)


# ---------------------------------------------------------------- CLI
def main() -> None:
    p = argparse.ArgumentParser(description="Vypálí do záznamu LIVE dary, komentáře a bitvy.")
    p.add_argument("video", type=Path)
    p.add_argument("--events", type=Path, help="soubor .events.jsonl (výchozí: vedle videa)")
    p.add_argument("--out", type=Path, help="výstup (výchozí: <video>_overlay.mp4)")
    p.add_argument("--delay", type=float, default=float(os.getenv("OVERLAY_DELAY", 0)),
                   help="posun událostí v s (+ později, - dřív)")
    p.add_argument("--start", type=float, default=0.0, help="ukázka: od které sekundy videa")
    p.add_argument("--duration", type=float, default=0.0, help="ukázka: kolik sekund")
    p.add_argument("--frame", type=float, help="uložit jen jeden snímek v dané sekundě (PNG)")
    p.add_argument("--start-time", help="ruční začátek videa, např. '2026-11-23 16:55:43'")
    p.add_argument("--preset", default=os.getenv("OVERLAY_PRESET", "veryfast"), help="x264 preset (rychlost)")
    p.add_argument("--crf", default=os.getenv("OVERLAY_CRF", "23"))
    p.add_argument("--ass-only", action="store_true", help="jen vytvořit soubor titulků .ass")
    p.add_argument("--from-db", action="store_true", help="bez souboru událostí: dary ze Supabase")
    p.add_argument("--streamer", help="účet (pro --from-db; výchozí = název složky s videem)")
    p.add_argument("--size", help="pevný rozměr výstupu ŠxV (např. 720x1280) – sběrač tak sjednotí díly vysílání, "
                                  "aby šly spojit bez překódování; menší obraz se zmenší/doplní okraji")
    p.add_argument("--alltime", type=Path, help="JSON s celkovým žebříčkem před vysíláním (sběrač ho stáhne z databáze) "
                                                "→ pod žebříčkem vysílání celkové top 3")
    p.add_argument("--ffmpeg")
    a = p.parse_args()

    load_env()                                           # SUPABASE_URL → profilovky (veřejný bucket avatars)
    video = a.video.resolve()
    if not video.exists():
        sys.exit(f"Video nenalezeno: {video}")
    ffmpeg = find_ffmpeg(a.ffmpeg)
    w, h, duration = probe(ffmpeg, video)
    events_path = a.events or find_events(video)
    if a.from_db:
        streamer = (a.streamer or video.parent.name).lstrip("@").lower()
        events = [{"t": 0, "type": "meta", "streamer": streamer}]
        t0 = datetime.strptime(a.start_time, "%Y-%m-%d %H:%M:%S").timestamp() if a.start_time \
            else part_start([], video)
        events += gifts_from_db(streamer, t0, duration)
    else:
        if not events_path or not events_path.exists():
            sys.exit("Nenašel jsem soubor událostí (.events.jsonl) vedle videa – zadej ho přes --events,\n"
                     "nebo u starších záznamů použij --from-db (jen dary).")
        events = load_events(events_path)
        t0 = datetime.strptime(a.start_time, "%Y-%m-%d %H:%M:%S").timestamp() if a.start_time \
            else part_start(events, video)

    lead = min(2.0, a.frame) if a.frame is not None else 0.0
    offset = (a.frame - lead) if a.frame is not None else a.start
    if a.size:                                           # sjednocený rozměr (díly jednoho vysílání)
        try:
            w, h = (int(x) for x in a.size.lower().split("x"))
        except ValueError:
            sys.exit(f"--size musí být ve tvaru ŠxV, např. 720x1280 (je: {a.size})")
    geo = Geo(w, h)
    # úseky co-hostu / duelu; u jednoho snímku se prohledá i okolí (úsek musí trvat aspoň MIN_CROP)
    scan_from = max(0.0, offset - 60) if a.frame is not None else offset
    if a.frame is not None:
        length = offset - scan_from + lead + 60
    else:
        length = a.duration or max(duration - offset, 0.0)
    shift = offset - scan_from
    for s, e, box in detect_crops(ffmpeg, video, w, h, scan_from, length):
        if e - shift > 0:
            geo.crops.append((s - shift, e - shift, box, geo.place(box)))
    alltime = None
    if a.alltime:
        try:
            alltime = json.loads(a.alltime.read_text(encoding="utf-8"))
        except (OSError, ValueError) as ex:
            print(f"Celkový žebříček se nepodařilo načíst ({ex}) – jen žebříček vysílání.")
    ass = build_ass(events, t0, a.delay, geo, duration, offset=offset, alltime=alltime, avatars=not a.ass_only)
    ass_text = ass.dump()
    counts = {k: sum(1 for e in events if e.get("type") == k) for k in ("gift", "comment", "battle", "score")}
    crop_s = sum(e - s for s, e, _, _ in geo.crops)
    print(f"Události: {counts['gift']} darů, {counts['comment']} komentářů, "
          f"{counts['battle']} zpráv o bitvě, {counts['score']} změn skóre; video {w}×{h}, {duration/60:.1f} min"
          f" → výstup {geo.cw}×{geo.ch}"
          + (f"; co-host / duel (ořez pruhů) {len(geo.crops)}× celkem {crop_s/60:.1f} min" if geo.crops else ""))

    suffix = "_overlay" if a.frame is None else f"_overlay_{int(a.frame)}s"
    out = (a.out or video.with_name(video.stem + suffix + (".png" if a.frame is not None else ".mp4"))).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        ass_file = Path(tmp) / "overlay.ass"            # krátké jméno bez diakritiky → bez escapování ve filtru
        ass_file.write_text(ass_text, encoding="utf-8")
        if a.ass_only:
            target = out.with_suffix(".ass")
            shutil.copyfile(ass_file, target)
            print(f"Titulky: {target}")
            return
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-y"]   # warning: ať je vidět i příčina chyby
        if offset:
            cmd += ["-ss", f"{offset:.3f}"]
        # Stream z TikToku umí uprostřed vysílání změnit parametry (např. zvuk mono → stereo nebo jiná vzorkovací
        # frekvence při bitvě / co-hostu, výjimečně i rozměr obrazu). Kopírování zvuku do MP4 pak novější ffmpeg
        # odmítne („Error muxing a packet … Not yet implemented“) → zvuk se znovu kóduje do jednotného AAC
        # a obraz se drží v pevném rozměru (při změně se zmenší a doplní okraji, nedeformuje se).
        # Časové značky viz fix_pts(). Zvuk: čas podle počtu vzorků (souvislý, bez skoků).
        # fps=30: setpts mění jen čas snímku, ne jeho délku – a novější ffmpeg nesmyslnou délku z poškozeného snímku
        # předá kodéru („Application provided duration … invalid“). Filtr fps skládá výstup jen podle času
        # a každému snímku nastaví délku přesně 1/30 s (zároveň srovná proměnlivou snímkovou frekvenci TikToku).
        # -reinit_filter 0 + scale eval=frame: při změně rozlišení uprostřed videa (duel) ffmpeg jinak filtry sestaví
        # znovu, setpts začne od nuly (N=0, STARTPTS) a všechny další snímky zahodí jako „pozdě“ – obraz skončil.
        # Takhle filtry zůstanou, scale si každý snímek sám zmenší/doplní na pevný rozměr w×h.
        # Složení snímku 1920×1080 (pozadí, video / výřez co-hostu, titulky) viz compose_graph().
        out_len = (lead + 60) if a.frame is not None else (a.duration or max(duration - offset, 0.0))
        # vrstva radši o hodinu delší než video (délka z ffprobe nemusí sedět) – overlay končí s videem (shortest=1)
        pics = ass.pics.write(Path(tmp), out_len + 3600) if ass.avatars else None
        cmd += ["-reinit_filter", "0", "-i", str(video)]
        if pics:
            cmd += ["-f", "concat", "-safe", "0", "-i", str(pics)]
        cmd += ["-filter_complex", compose_graph(geo, ass.pics.box[:2] if pics else None), "-map", "[out]"]
        if a.frame is not None:
            cmd += ["-ss", f"{lead:.3f}", "-frames:v", "1", "-update", "1", str(out)]
        else:
            if a.duration:
                cmd += ["-t", f"{a.duration:.3f}"]
            # -bf 0: bez B-snímků je pts == dts. Záznam z TikToku má občas skok v časových značkách; s B-snímky pak
            # rozdíl pts/dts přeteče a muxer MP4 skončí chybou „pts/dts pair unsupported“ → „Not yet implemented“.
            cmd += ["-map", "0:a?", "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf), "-bf", "0", "-pix_fmt", "yuv420p",
                    "-af", "aresample=48000,asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                    "-movflags", "+faststart", str(out)]
        print("Vyrábím:", out)
        code = run_ffmpeg(cmd, tmp)
        if code != 0:
            sys.exit(f"ffmpeg skončil s chybou {code}")
    print("Hotovo:", out)


if __name__ == "__main__":
    main()
