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
    --delay 2      posune vše o 2 s později (výchozí je -2, viz DEFAULT_DELAY) (záporné = dřív), když dary „předbíhají“ obraz
    --events X     soubor událostí, když neleží vedle videa
    --from-db      starší záznam bez souboru událostí: jen dary, stažené ze Supabase (secret klíč z .env)
                   + --start-time "2026-11-23 16:55:43" (přesný začátek videa; jinak se bere minuta z názvu)
Nebo přetáhni MP4 myší na overlay.bat.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import xmas

# ---------------------------------------------------------------- vzhled (barvy ASS = &HAABBGGRR)
FONT = os.getenv("OVERLAY_FONT", "Arial")
PINK, BLUE = "&H5A3DFF&", "&HF2C433&"           # strana hostitelky / soupeře (#FF3D5A, #33C4F2)
GOLD, GREY = "&H4AD5FF&", "&HCFCFCF&"
GOLD_ALERT = "&H004AD5FF"                                 # barva velkých nápisů (styl Alert)
DEL_SHOW = 7.0           # s – jak dlouho panel ukazuje „Smazané komentáře“
DEL_GAP = 30.0           # s – nejkratší rozestup dvou přepnutí
TOAST_LANES = 3          # kolik oznámení darů může být vidět najednou
TOAST_HOLD = 3.0         # s – jak dlouho oznámení zůstane po posledním daru série
COMBO_GAP = 8.0          # s – pauza, po které se stejný dar počítá jako nová série
BIG_GIFT = 99            # mincí – od kolika se dar ukáže i velký uprostřed
EPIC_GIFT = int(os.getenv("OVERLAY_EPIC_GIFT", "1000"))   # od kolika coinů velkolepé oznámení (záře, paprsky, velký dar)
EPIC_HOLD = 8.0          # s
EPIC_THUMB = 3.5         # s od začátku velkolepého oznámení – dar už vyjel celý a je vidět text (snímek na miniaturu)
COMMENT_LAG = float(os.getenv("OVERLAY_COMMENT_LAG", "5"))  # s – komentáře navíc později než ostatní události:
                         # TikTok je posílá dřív, než je divák vidí (30. 11.: overlay byl ~5 s napřed oproti chatu v appce)
ANIM_LAG = float(os.getenv("OVERLAY_ANIM_LAG", "9"))   # s – dary s animací TikToku / efektem na obličeji navíc později:
                         # 4. 12.: v appce běží animace ~9–10 s po zprávě o daru (dinosaur: odpočet duelu u nás 1:12, v appce
                         # 1:00–1:02; Semsemia: Adél reaguje ~10 s po naší animaci) → posune se animace, bublina i zlatý řádek
GIFT_LAG = float(os.getenv("OVERLAY_GIFT_LAG", str(ANIM_LAG)))   # s – VŠECHNY dary navíc později: bublina, žebříček,
                         # „Aktuálně vybráno“ i celý duel (odpočet, body, výsledek, mise). 8. 12.: body v duelu naskakovaly ~8 s před animací daru
                         # a před reakcí Adél v obraze (7. 12. 22:39 → 22:47, 18:06 → 18:14; 6. 12. 40:19 → reakce 40:26,
                         # animace 40:28; 57:10 → 57:18) – obraz streamu jde za zprávami o dary ~8–9 s. Komentáře
                         # (COMMENT_LAG) zůstávají; dary s animací mají celkem max(ANIM_LAG, GIFT_LAG)
BATTLE_LAG = GIFT_LAG     # duel bez synchronizace podle SEI jako dary; se SEI vlastní posun (SYNC_BATTLE_LAG)
DEFAULT_DELAY = -2.0     # s – posun všech událostí (dary, komentáře, duel): změřeno 30. 11. na dílu 1 z 29. 11. (odpočet duelu
                         # u nás 3:36, v původním streamu 3:34 → události chodily o ~2 s později než obraz); přepíše OVERLAY_DELAY
DUEL_CHAPTERS = os.getenv("OVERLAY_DUEL_CHAPTERS", "0").strip().lower() in ("1", "ano", "yes", "true")
RESULT_HOLD = 180.0      # s – jak dlouho po konci bitvy zůstane výsledek (vítězné kolo)

# rozvržení snímku 1920×1080: [žebříček dárců] [video] [panel komentářů]
CANVAS_W, CANVAS_H = 1920, 1080
MARGIN = 40              # okraj snímku
BOARD_W = 420            # šířka žebříčku vlevo
PANEL_W = 540            # šířka panelu komentářů vpravo
PANEL_GAP = 28           # mezera mezi videem a panely
BOARD_ROWS = 10          # kolik dárců žebříček ukazuje
TOP3_ROW_H = 80          # výška řádku u celkového top 3 (dole zbývá místo na adresu webu)
WATERMARK = os.getenv("OVERLAY_WATERMARK", "galeriehanby.netlify.app")   # prázdné = bez vodoznaku
YT_NAME = os.getenv("OVERLAY_YT_NAME", "@Galeriehanby").strip()   # YouTube kanál na závěrečné kartě (handle – podle něj se kanál najde)
USD_PER_COIN = 0.005     # odhad výdělku tvůrce za minci (jako na webu)
CZK_PER_USD = 22.35      # záložní kurz; aktuální se načte v main() (frankfurter.dev), OVERLAY_USD_CZK přepíše
SINCE = os.getenv("OVERLAY_SINCE", "24. 11. 2026").strip()   # odkdy se sbírá (u celkového top 3; prázdné = skrýt)
TITLES = {1: "RICO", 2: "PONGO", 3: "CHARLEY"}  # tituly podle umístění (jako na webu)
MEDALS = {1: ("&H30C2F2&", "&H00648A&"), 2: ("&HDFD6CF&", "&H74685E&"), 3: ("&H5A94D9&", "&H143D6E&")}  # (pozadí, text)
# Vzhled panelů kolem videa: OVERLAY_THEME=light (výchozí, světlé jako web ve dne) / dark (původní tmavé, bez 3D).
# 14. 12. (Jakub: světlé je nepříjemné na oči) – návrhy tmavších vzhledů se všemi úpravami 3D panelů, hlaviček
# a kartiček: tlumena (šedobílá), grafit (tmavě šedá), noc (tmavě modrá). Co je přes video (pruh duelu, oznámení
# darů, velké dary, karta po duelu, vodoznak), zůstává tmavé poloprůhledné – na obraze se čte líp.
THEMES = {
    "light": {"bg": "#EEF0F4", "border": "#D6D8DC", "fill": "#FFFFFF", "line": "#E7E9EC", "track": "#DFE2E6",
              "text": "#1E1E22", "muted": "#666A6E", "faint": "#90969A", "name": "#666A6E", "strong": "#32363A",
              "gold": "#C28900", "edge": "#C9CFDB", "shadow": "#1B2A4A", "lift": 0.75, "deep": 0.38, "gloss": "&H60&",
              "emboss": True, "medal_dark": True,
              "heads": None, "plate": None, "card_edge": "#DFE4EE", "card": "#FFFFFF",
              "gcard": ((255, 246, 207), (255, 226, 138), (226, 185, 58), (94, 65, 0), (122, 88, 10)),
              "ecard": ((248, 245, 255), (236, 229, 255), (201, 186, 243), (107, 47, 176))},
    "tlumena": {"bg": "#9EA5B1", "border": "#B3B9C2", "fill": "#D5D9E0", "line": "#C2C7CF", "track": "#BEC4CD",
                "text": "#1E2026", "muted": "#5C6169", "faint": "#7E848D", "name": "#5C6169", "strong": "#2E3238",
                "gold": "#A87600", "edge": "#9EA6B4", "shadow": "#1B2A4A", "lift": 0.45, "deep": 0.38, "gloss": "&H90&",
                "emboss": True, "medal_dark": True,
                "heads": {"board": ("#E3D3A6", "#7E5200", "#CDB473", "#B98700"),
                          "panel": ("#C6D4EA", "#1F4E91", "#A2B8DC", "#3B6FC0")},
                "plate": ("#9FA7B3", [(0.0, "#E0E3E8"), (0.42, "#D8DCE2"), (0.58, "#CED3DA"), (1.0, "#DBDFE4")]),
                "card_edge": "#B2B9C4", "card": "#DDE0E5",
                "gcard": ((236, 222, 178), (226, 199, 120), (190, 150, 40), (86, 58, 0), (112, 80, 8)),
                "ecard": ((222, 216, 236), (208, 199, 232), (170, 156, 214), (92, 40, 152))},
    "seda": {"bg": "#7C838F", "border": "#9AA1AC", "fill": "#B9BEC7", "line": "#A6ACB6", "track": "#A3A9B3",
             "text": "#15171B", "muted": "#3E434B", "faint": "#5A606A", "name": "#3E434B", "strong": "#22252A",
             "gold": "#7A5200", "edge": "#7E8693", "shadow": "#141A26", "lift": 0.30, "deep": 0.35, "gloss": "&HA8&",
             "emboss": False, "medal_dark": True,
             "heads": {"board": ("#CDBB8A", "#5E3E00", "#B39C5C", "#9A7000"),
                       "panel": ("#A9BAD6", "#173E78", "#8CA0C4", "#2F5FA8")},
             "plate": ("#8C939F", [(0.0, "#C9CDD4"), (0.42, "#C1C6CD"), (0.58, "#B6BBC3"), (1.0, "#C4C8CF")]),
             "card_edge": "#8E95A1", "card": "#C4C8CF",
             "gcard": ((218, 200, 146), (204, 178, 102), (160, 124, 30), (70, 46, 0), (92, 64, 4)),
             "ecard": ((196, 188, 220), (182, 172, 212), (140, 126, 190), (70, 28, 128))},
    "seda-tmavsi": {"bg": "#3A3E45", "border": "#5A5F68", "fill": "#4B5058", "line": "#5E636C", "track": "#5E636C",
                    "text": "#F2F3F5", "muted": "#C3C7CE", "faint": "#9BA0A8", "name": "#D0D4DA", "strong": "#E6E8EB",
                    "gold": "#FFD15C", "edge": "#2A2D32", "shadow": "#000000", "lift": 0.14, "deep": 0.0,
                    "gloss": "&HB8&", "emboss": False, "medal_dark": False,
                    "heads": {"board": ("#6A5A36", "#FFD56A", "#7E6B3E", "#E0B040"),
                              "panel": ("#3D5378", "#A8CAFF", "#4C6590", "#6E9BE6")},
                    "plate": ("#6A707A", [(0.0, "#5A5F68"), (0.42, "#545962"), (0.58, "#4E535B"), (1.0, "#575C65")]),
                    "card_edge": "#2E3136", "card": "#575C65",
                    "gcard": ((112, 92, 44), (96, 78, 32), (60, 48, 16), (255, 222, 120), (246, 204, 100)),
                    "ecard": ((84, 74, 116), (72, 62, 102), (44, 36, 70), (222, 196, 255))},
    # 14. 12. (Jakub: „co nejhezčí a nejpřívětivější“) – GALERIE: stream vystavený jako obraz v galerii. Teplá
    # grafitová stěna se světlem za streamem, panely jako matné desky, dárci s mosaznými / stříbrnými / bronzovými
    # medailemi a štítky RICO / PONGO / CHARLEY jako ryté plaketky, komentáře v bublinách jako na webu.
    "galerie": {"bg": "#36373B", "border": "#5A5D63", "fill": "#46474B", "line": "#5C5F65", "track": "#26272A",
                "text": "#F0F1F4", "muted": "#C3C6CD", "faint": "#9DA1A9", "name": "#CED1D7", "strong": "#E4E6EA",
                "gold": "#F3C76B", "edge": "#1E1F22", "shadow": "#000000", "lift": 0.12, "deep": 0.0, "gloss": "&HC0&",
                "emboss": False, "medal_dark": False,
                "heads": {"board": ("#56575C", "#F5CE78", "#D6AC54", "#E0B65A"),
                          "panel": ("#56575C", "#B0CCF5", "#6E98D6", "#7FA6DC")},
                "plate": None, "card_edge": "#1E1F22", "card": "#3E3F43",
                "gcard": ((238, 211, 140), (208, 173, 92), (150, 114, 44), (58, 40, 6), (84, 60, 12)),
                "ecard": ((78, 72, 100), (68, 62, 88), (40, 36, 56), (234, 226, 255))},
    "grafit": {"bg": "#111317", "border": "#2C3038", "fill": "#1C1F25", "line": "#2C3038", "track": "#2C3038",
               "text": "#EEF0F3", "muted": "#A0A6B0", "faint": "#757C87", "name": "#B4BAC4", "strong": "#D8DCE2",
               "gold": "#F2C14E", "edge": "#08090B", "shadow": "#000000", "lift": 0.10, "deep": 0.0, "gloss": "&HC8&",
               "emboss": False, "medal_dark": False,
               "heads": {"board": ("#3A3122", "#F2C14E", "#4E4128", "#D9A63A"),
                         "panel": ("#1F2C42", "#7DB0FF", "#2C3E5C", "#5B8FE0")},
               "plate": ("#383D46", [(0.0, "#2C3038"), (0.42, "#262A31"), (0.58, "#22252B"), (1.0, "#292D34")]),
               "card_edge": "#0C0D10", "card": "#262A31",
               "gcard": ((78, 62, 24), (62, 48, 16), (36, 28, 8), (255, 214, 96), (236, 190, 80)),
               "ecard": ((52, 42, 78), (42, 34, 64), (24, 18, 40), (212, 176, 255))},
    "noc": {"bg": "#0A0F1C", "border": "#243049", "fill": "#141C2E", "line": "#243049", "track": "#243049",
            "text": "#EAEEF7", "muted": "#9AA5BC", "faint": "#6E7A92", "name": "#AEB8CC", "strong": "#D6DCEA",
            "gold": "#F2C14E", "edge": "#05080F", "shadow": "#000000", "lift": 0.10, "deep": 0.0, "gloss": "&HC8&",
            "emboss": False, "medal_dark": False,
            "heads": {"board": ("#342B1C", "#F2C14E", "#4A3D22", "#D9A63A"),
                      "panel": ("#172A4C", "#7DB0FF", "#25406E", "#5B8FE0")},
            "plate": ("#2C3A57", [(0.0, "#22304A"), (0.42, "#1D2940"), (0.58, "#192338"), (1.0, "#1F2B43")]),
            "card_edge": "#05080F", "card": "#1D2940",
            "gcard": ((74, 60, 26), (58, 46, 18), (34, 26, 8), (255, 214, 96), (236, 190, 80)),
            "ecard": ((44, 40, 82), (36, 32, 68), (20, 16, 42), (204, 176, 255))},
    # 15. 12. (Jakub: „tmavý vzhled jako na oficiálních stránkách TikToku“) – černé pozadí, ploché tmavě šedé panely
    # bez 3D, bílý text, šedé přezdívky, písmo TikTok Sans (OFL), pořadí 1–3 červeně (#FE2C55) jako seznam diváků
    # 15. 12. (Jakub: „dnešní světlý vzhled, jen ve tmavém – stejné kontrastní rozdíly mezi pozadím, panely, písmem,
    # štítkem Aktuálně vybráno, hlavičkami“) – zrcadlo vzhledu light: panely o kousek světlejší než pozadí (jako světlé
    # bílé panely na šedém), podbarvené 3D hlavičky zlatá / modrá, štítek o stupeň světlejší než panel, kartičky
    "tmavy": {"bg": "#15171B", "border": "#2E3137", "fill": "#1F2126", "line": "#2B2E34", "track": "#33363D",
              "text": "#ECEDEF", "muted": "#A3A7AD", "faint": "#7C8288", "name": "#A3A7AD", "strong": "#DADDE1",
              "gold": "#F2C14E", "edge": "#0A0B0D", "shadow": "#000000", "lift": 0.10, "deep": 0.30, "gloss": "&HD0&",
              "emboss": False, "medal_dark": False,
              "heads": {"board": ("#3B3322", "#F5C963", "#57492A", "#E9A800"),
                        "panel": ("#1F2C43", "#8DB8FF", "#2D4266", "#3B82F6")},
              "plate": ("#3A3E46", [(0.0, "#2C2F36"), (0.42, "#282B31"), (0.58, "#25282E"), (1.0, "#2A2D33")]),
              "card_edge": "#2E3137", "card": "#1F2126",
              "gcard": ((70, 58, 24), (84, 68, 22), (120, 96, 30), (255, 222, 130), (246, 204, 100)),
              "ecard": ((44, 38, 66), (52, 44, 80), (86, 72, 130), (214, 190, 255))},
    # 15. 12. (Jakub: „ve stejném stylu jako web galeriehanby v tmavém režimu“) – barvy z web/index.html (tmavý):
    # pozadí #0f1115, karty #181b22 s linkou #262a33, text #e8eaed, šedá #8b919c, pořadí zlatá / stříbrná / bronzová
    # jako tabulka webu, nadpisy písmem Unbounded se zlatou linkou jako hlavička webu
    "web": {"bg": "#0F1115", "border": "#262A33", "fill": "#181B22", "line": "#262A33", "track": "#101217",
            "text": "#E8EAED", "muted": "#8B919C", "faint": "#6B717C", "name": "#8B919C", "strong": "#FFFFFF",
            "gold": "#F2C230", "edge": "#0F1115", "shadow": "#000000", "lift": 0.0, "deep": 0.0, "gloss": "&HFF&",
            "emboss": False, "medal_dark": False,
            "heads": {"board": ("#181B22", "#F2C230", "#262A33", "#C9A227"),
                      "panel": ("#181B22", "#F2C230", "#262A33", "#C9A227")},
            "plate": ("#262A33", [(0.0, "#1E2129"), (0.42, "#1C1F26"), (0.58, "#1A1D24"), (1.0, "#1D2028")]),
            "card_edge": "#262A33", "card": "#1E2129",
            "gcard": ((58, 48, 18), (48, 39, 12), (30, 24, 6), (242, 194, 48), (236, 190, 80)),
            "ecard": ((46, 38, 70), (38, 31, 60), (24, 19, 40), (214, 186, 255))},
    "tiktok": {"bg": "#000000", "border": "#242428", "fill": "#161619", "line": "#2A2A2F", "track": "#2E2E33",
               "text": "#FFFFFF", "muted": "#A3A3AA", "faint": "#75757D", "name": "#A8A8B0", "strong": "#FFFFFF",
               "gold": "#FFFFFF", "edge": "#000000", "shadow": "#000000", "lift": 0.0, "deep": 0.0, "gloss": "&HFF&",
               "emboss": False, "medal_dark": False,
               "heads": {"board": ("#161619", "#FFFFFF", "#2A2A2F", "#FE2C55"),
                         "panel": ("#161619", "#FFFFFF", "#2A2A2F", "#FE2C55")},
               "plate": ("#2A2A2F", [(0.0, "#222226"), (0.42, "#1F1F23"), (0.58, "#1D1D21"), (1.0, "#212125")]),
               "card_edge": "#000000", "card": "#232327",
               "gcard": ((58, 46, 20), (48, 38, 14), (30, 24, 8), (255, 214, 96), (236, 190, 80)),
               "ecard": ((48, 40, 72), (40, 33, 62), (24, 19, 40), (214, 186, 255))},
}
_TN = os.getenv("OVERLAY_THEME", "light").strip().lower()
THEME = "dark" if _TN == "dark" else (_TN if _TN in THEMES else "light")
TH = THEMES.get(THEME, THEMES["light"])
TIKTOK = THEME == "tiktok"
# 15. 12. (Jakub: „jako web – ne tak černé pozadí“): OVERLAY_WEB_LIFT=10 apod. = pozadí, panely, linky i štítek
# o tolik úrovní světlejší (poměry mezi nimi zůstávají jako na webu)
WEB_LIFT = int(os.getenv("OVERLAY_WEB_LIFT", "0") or 0)
if THEME == "web" and WEB_LIFT:
    def _lift(h: str, d: int = WEB_LIFT) -> str:
        h = h.lstrip("#")
        return "#%02X%02X%02X" % tuple(min(255, int(h[i:i + 2], 16) + d) for i in (0, 2, 4))
    TH = dict(THEMES["web"])
    for _k in ("bg", "border", "fill", "line", "track", "edge", "card_edge", "card"):
        TH[_k] = _lift(TH[_k])
    TH["heads"] = {k: (_lift(v[0]), v[1], _lift(v[2]), v[3]) for k, v in TH["heads"].items()}
WEBLOOK = THEME == "web"                                 # 15. 12.: jako web v tmavém režimu
# 15. 12. (Jakub: „světlý, ale víc do kovova – broušená ocel“): OVERLAY_METAL=1 – pozadí z tmavší broušené oceli,
# panely jako světlé desky z broušeného hliníku (Pillow, jednou do pozadí); hlavičky, štítek a písmo jako světlý
METAL = THEME == "light" and os.getenv("OVERLAY_METAL", "").strip().lower() in ("1", "ano", "on", "ocel")
METAL_BG = int(os.getenv("OVERLAY_METAL_BG", "150"))     # jas oceli v pozadí (0–255)
METAL_PANEL = int(os.getenv("OVERLAY_METAL_PANEL", "224"))   # jas hliníkových desek
METAL_FLAT_BG = os.getenv("OVERLAY_METAL_FLATBG", "").strip().lower() in ("1", "ano", "on")   # pozadí hladká šedá
# 15. 12. (Jakub: „verze ve stylu dřeva“): OVERLAY_WOOD=1 – stěna z ořechových prken, panely z bledého javoru,
# hlavičky z mořeného dřeva (dárci medově, komentáře do šedomodra), štítek jako světlá dřevěná cedulka
WOOD = THEME == "light" and os.getenv("OVERLAY_WOOD", "").strip().lower() in ("1", "ano", "on", "drevo")
# 15. 12. (Jakub: „z ocelového ještě sklo“): OVERLAY_SKLO=1 – stejné rozložení a pozadí (OVERLAY_BACKDROP), panely
# a hlavičky jako matné sklo: rozmazané pozadí pod nimi + bílý / zlatý / modrý závoj, lesklé hrany a odlesk
SKLOMAT = THEME == "light" and os.getenv("OVERLAY_SKLO", "").strip().lower() in ("1", "ano", "on")
# 15. 12. (Jakub): zlaté a fialové kartičky v komentářích zpátky hladké a v původních barvách; elox s broušením
# jen s OVERLAY_METAL_CARDS=1
METAL_CARDS = METAL and os.getenv("OVERLAY_METAL_CARDS", "").strip().lower() in ("1", "ano", "on")
if METAL_CARDS:                                           # 15. 12.: kartičky v komentářích z eloxovaného hliníku
    TH = dict(TH)
    TH["gcard"] = ((255, 236, 182), (240, 212, 140), (184, 146, 66), (104, 66, 0), (128, 90, 14))     # zlatý elox
    TH["ecard"] = ((232, 224, 252), (212, 200, 246), (150, 132, 204), (84, 48, 156))                  # fialový elox
METAL_HL = os.getenv("OVERLAY_METAL_HL", "").strip().lower()    # zlata = zvýraznění dárce zlatým pruhem místo růžového
MATERIAL = METAL or WOOD or SKLOMAT                                  # pozadí, panely, hlavičky a štítek kreslí Pillow (metal_base)
# 15. 12. (Jakub: „šedé pozadí je jednotvárné, nudné“): OVERLAY_BACKDROP = pozadí kolem panelů místo jednolité šedé
# (světlý vzhled i ocel s hladkým pozadím): prechod – šikmý přechod šedé se světlem za panely, vzor – navíc jemné
# šikmé proužky, barvy – šedá s mlhavě růžovým a tyrkysovým nádechem (barvy webu / TikToku)
BACKDROP = os.getenv("OVERLAY_BACKDROP", "").strip().lower() if THEME == "light" else ""
# 15. 12. (Jakub: „hlavičky klidně obarvit nebo předesignovat“) – hlavičky vzhledu tiktok: linka (bílý nadpis,
# červená / tyrkysová linka pod ním), duo (nadpis s červeno-tyrkysovým stínem jako logo TikToku + linka s přechodem),
# tonovane (tmavě podbarvené do červena / tyrkysova, barevný nadpis), plne (plná červená / tyrkysová jako tlačítka)
TT_HEAD = os.getenv("OVERLAY_TT_HEAD", "linka").strip().lower()
if TIKTOK:
    TH = dict(TH)
    if TT_HEAD == "tonovane":
        TH["heads"] = {"board": ("#3A1621", "#FF7A93", "#5A2232", "#FE2C55"),
                       "panel": ("#0F3333", "#6FF5F0", "#1A4D4D", "#25F4EE")}
    elif TT_HEAD == "plne":
        TH["heads"] = {"board": ("#FE2C55", "#FFFFFF", "#FE2C55", "#FE2C55"),
                       "panel": ("#25F4EE", "#000000", "#25F4EE", "#25F4EE")}
if TIKTOK and not os.getenv("OVERLAY_FONT"):              # písmo z oficiálních stránek TikToku (collector/fonts)
    FONT = "TikTok Sans"
# 14. 12. (Jakub: „líbí se mi tenhle vzhled, ale je moc světlý – lehce ztmavit“): OVERLAY_DIM=0.9 apod. = světlý
# vzhled beze změny tvarů a barev, jen plochy (pozadí, panely, kartičky, hlavičky) ztlumené na daný jas; text zůstává
DIM = float(os.getenv("OVERLAY_DIM", "1") or 1)
def _dim_rgb(c: tuple, k: float) -> tuple:
    return tuple(max(0, min(255, round(v * k))) for v in c)
def _dim_hex(h: str, k: float) -> str:
    h = h.lstrip("#")
    return "#%02X%02X%02X" % _dim_rgb(tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)), k)
if THEME == "light" and DIM < 0.999:
    TH = dict(TH)
    for _k in ("bg", "border", "fill", "line", "track", "edge", "card_edge", "card"):
        TH[_k] = _dim_hex(TH[_k], DIM * (0.94 if _k == "bg" else 1))   # pozadí o kousek víc, ať panely vystoupí
    TH["gcard"] = tuple(_dim_rgb(c, DIM) if i < 3 else c for i, c in enumerate(TH["gcard"]))
    TH["ecard"] = tuple(_dim_rgb(c, DIM) if i < 3 else c for i, c in enumerate(TH["ecard"]))
    TH["lift"] = TH["lift"] * DIM ** 6                   # hlavička nahoře méně do bíla
    TH["plate"] = (_dim_hex("#CDD3DC", DIM), [(o, _dim_hex(c, DIM)) for o, c in
                   [(0.0, "#FFFFFF"), (0.42, "#F6F7F9"), (0.58, "#EBEEF2"), (1.0, "#F8F9FB")]])   # štítek „Aktuálně vybráno“
# 14. 12. (Jakub): GALERIE s původním vzhledem hlaviček (podbarvená 3D hlavička, nadpis Arialem) – výchozí;
# OVERLAY_GAL_HEAD=nova = šedá hlavička s barevnou linkou a nadpisem v Pillow
GAL_HEAD_ORIG = os.getenv("OVERLAY_GAL_HEAD", "puvodni").strip().lower() != "nova"
if THEME == "galerie" and GAL_HEAD_ORIG:
    TH = dict(TH, heads={"board": ("#6A5A36", "#FFD56A", "#7E6B3E", "#E0B040"),
                         "panel": ("#3D5378", "#A8CAFF", "#4C6590", "#6E9BE6")})
STYLED = THEME != "dark"                                 # 3D panely, podbarvené hlavičky, kartičky (vše kromě dark)
GALERIE = THEME == "galerie"                             # 14. 12.: panely, stěna a nadpisy kreslí Pillow (galerie_base)
_L = THEME in ("light", "tlumena", "seda")              # světlý podklad (tmavší odstíny medailí, stíny přes video)


def _th(key: str, dark: str) -> str:
    """Barva z palety vzhledu (#RRGGBB → ASS &HBBGGRR&); u původního dark pevná hodnota."""
    if not STYLED:
        return dark
    h = TH[key].lstrip("#")
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


# 14. 12. (Jakub: „ztmav panely, nešahej na hlavičky ani štítek Aktuálně vybráno“): OVERLAY_PANEL_DIM=0.88 apod. =
# tmavší plocha panelů, řádky, kartičky komentářů; hlavičky, štítek a pozadí zůstávají
PANEL_DIM = float(os.getenv("OVERLAY_PANEL_DIM", "1") or 1)
if THEME == "light" and PANEL_DIM < 0.999:
    TH = dict(TH)
    for _k in ("border", "fill", "line", "track", "edge", "card_edge", "card"):
        TH[_k] = _dim_hex(TH[_k], PANEL_DIM)
    TH["gcard"] = tuple(_dim_rgb(c, PANEL_DIM) if i < 3 else c for i, c in enumerate(TH["gcard"]))
    TH["ecard"] = tuple(_dim_rgb(c, PANEL_DIM) if i < 3 else c for i, c in enumerate(TH["ecard"]))
# 14. 12. (Jakub: „nejdřív ztmav pozadí, tmavší šedá“): OVERLAY_BG=#RRGGBB = jen barva pozadí kolem panelů
if re.fullmatch(r"#?[0-9A-Fa-f]{6}", os.getenv("OVERLAY_BG", "").strip()) and STYLED:
    TH = dict(TH, bg="#" + os.getenv("OVERLAY_BG").strip().lstrip("#").upper())
BG_COLOR = ("0x" + TH["bg"].lstrip("#")) if STYLED else "0x0F0F12"   # pozadí snímku (ffmpeg); Shorts vždy tmavé
BG_DARK = "0x0F0F12"
P_BORDER = _th("border", "&H3A3A3A&")                    # rámeček panelu
P_FILL = _th("fill", "&H221E1E&")                        # výplň panelu
P_LINE = _th("line", "&H3A3A3A&")                        # oddělovač
P_TRACK = _th("track", "&H3A3A3A&")                      # podklad lišty k rekordu
P_TEXT = _th("text", "&HFFFFFF&")                        # hlavní text
P_MUTED = _th("muted", "&HAAAAAA&")                      # popisky
P_FAINT = _th("faint", "&H808080&")                      # nenápadné
P_NAME = _th("name", "&HBEBEBE&")                        # jméno u komentáře
P_STRONG = _th("strong", "&HDDDDDD&")                    # duely x : y
P_GOLD = _th("gold", GOLD)                         # čísla (coiny)


# 9. 12.: panely kolem videa jako vystouplé 3D bloky – měkký stín pod panelem a tmavší spodní hrana; uvnitř beze změny
# 10. 12. (návrh): vzhled „skla“ – pod panely barevné pozadí (blobs = pastelové skvrny, video = rozmazaný stream),
# panely průsvitně bílé se světlým okrajem; prázdné = dosavadní plné panely
GLASS = os.getenv("OVERLAY_GLASS", "").strip().lower()
GLASS_A = os.getenv("OVERLAY_GLASS_A", "&H70&")          # průsvitnost výplně panelu (00 plná … FF neviditelná)
PANEL_3D = os.getenv("OVERLAY_PANEL_3D", "1").strip().lower() not in ("0", "off", "no", "ne")
PANEL_EDGE = _th("edge", "&HDBCFC9&")                    # spodní hrana panelu
PANEL_SHADOW = _th("shadow", "&H4A2A1B&")                # stín
# 9. 12.: decentně podbarvená hlavička panelu – dárci do zlata, komentáře do modra (palety níže, OVERLAY_HEAD_PALETTE).
# OVERLAY_HEAD_TINT: pastel (podbarvení + barevný nadpis), line (bílá, barevný nadpis a linka), off
HEAD_TINT = os.getenv("OVERLAY_HEAD_TINT", "pastel").strip().lower()
def _bgr(h: str) -> str:
    """#RRGGBB → barva ASS &HBBGGRR&."""
    h = h.lstrip("#")
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


# palety hlaviček (fill = podbarvení, title = nadpis, soft = linka pod hlavičkou, strong = linka u varianty line)
HEAD_PALETTES = {
    "tiktok": {"board": ("#FFEFF3", "#D6335A", "#FFC9D5", "#FF3B6B"), "panel": ("#E9FAF9", "#138F8B", "#B5ECE9", "#1FC8C3")},
    "zlata": {"board": ("#FFF6DC", "#A86F00", "#F2DC9C", "#E9A800"), "panel": ("#F1EEFF", "#5B47D6", "#D6CFFF", "#7A5CFF")},
    "zlata-modra": {"board": ("#FFF9E9", "#A86F00", "#F3E2B3", "#E9A800"), "panel": ("#EDF4FF", "#2F6FD6", "#C9DBFF", "#3B82F6")},
    "jemna": {"board": ("#FFFCF4", "#A07A2E", "#F4E8C8", "#D9B04A"), "panel": ("#F6F9FF", "#4170B8", "#DCE6F7", "#6E93D0")},
    "velmi-jemna": {"board": ("#FFFEFA", "#8E7A52", "#EFE7D4", "#C9B27A"), "panel": ("#FAFBFE", "#55708F", "#E3E8F1", "#8DA0BA")},
    "fialova": {"board": ("#F4EFFF", "#6A4BD8", "#DCD0FF", "#7A5CFF"), "panel": ("#EDF4FF", "#2F6FD6", "#C9DBFF", "#3B82F6")},
    "broskev": {"board": ("#FFF1E8", "#C95A22", "#FFD3BA", "#FF7A3D"), "panel": ("#EAF8F0", "#2B8A57", "#BFE8D0", "#2FBF71")},
    "seda": {"board": ("#EEF2F8", "#3B4A6B", "#D5DCE8", "#5B6B8F"), "panel": ("#EEF2F8", "#3B4A6B", "#D5DCE8", "#5B6B8F")},
}
FOOTER = os.getenv("OVERLAY_FOOTER", "line").strip().lower()   # adresa webu dole v žebříčku (Jakub 10. 12.: line): classic / line / strip
SUBHEAD = os.getenv("OVERLAY_SUBHEAD", "lines").strip().lower()   # podhlavička „Celkově – top 3“ (Jakub 10. 12.: lines – bez podbarvení): classic / lines / band / pill / divider
HEAD_PALETTE = os.getenv("OVERLAY_HEAD_PALETTE", "zlata-modra").strip().lower()   # 9. 12.: Jakub vybral zlatá + modrá
# 10. 12. (Jakub): nižší hlavičky panelů – výška v px (dřív 64); obsah pod nimi se posune o rozdíl nahoru
HEAD_H = int(os.getenv("OVERLAY_HEAD_H", "60"))   # 11. 12.: o kousek vyšší (56 → 60)
HEAD_D = 64 - HEAD_H
HEAD_FS = int(os.getenv("OVERLAY_HEAD_FS", str(int(28 * HEAD_H / 64 + 0.5))))   # písmo nadpisu poměrně k výšce (64 px → 28)
HEAD_3D = os.getenv("OVERLAY_HEAD_3D", "1").strip().lower() in ("1", "on", "ano")   # 10. 12.: hlavičky decentně 3D (Jakub schválil)
HEAD_RAW = (TH.get("heads") if STYLED else None) or HEAD_PALETTES.get(HEAD_PALETTE, HEAD_PALETTES["zlata-modra"])
if THEME == "light" and DIM < 0.999:                     # ztlumený světlý: podbarvení hlaviček taky
    HEAD_RAW = {k: (_dim_hex(v[0], DIM), v[1], _dim_hex(v[2], DIM), v[3]) for k, v in HEAD_RAW.items()}
# 14. 12. (Jakub, návrh): hlavičky v barvách webu a kompilací – červená #FE2C55 (dárci) + tyrkysová #25F4EE (komentáře)
if os.getenv("OVERLAY_HEADS", "").strip().lower() == "znacka" and STYLED:
    HEAD_RAW = HEAD_PALETTES["tiktok"] if _L else {
        "board": ("#6E2232", "#FF8DA2", "#84303F", "#FE2C55"),
        "panel": ("#1C5659", "#8CF6F1", "#286B6E", "#25F4EE")}


def _hex_rgb(h: str) -> tuple:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a: tuple, b: tuple, k: float) -> tuple:
    return tuple(round(x + (y - x) * k) for x, y in zip(a, b))


def _ass_col(rgb: tuple) -> str:
    return "&H%02X%02X%02X&" % (rgb[2], rgb[1], rgb[0])


def head_3d(ass: "Ass", t0: float, t1: float, x: float, y: float, w: float, h: float, key: str, rounded: bool,
            layer: int = 0) -> None:
    """Decentně vystouplá podbarvená plocha (hlavička / pruh): svislý přechod od světlejšího nahoře k sytějšímu dole
    (vodorovné pruhy s \\clip), tenký lesk nahoře, tmavší spodní hrana a měkký stín pod ní."""
    fill, _, soft, _ = (_hex_rgb(c) for c in HEAD_RAW[key])
    top, bot = _mix(fill, (255, 255, 255), TH["lift"]), _mix(fill, soft, TH["deep"])
    n = 12
    shape = rrect(w, h + 20, 14) if rounded else rect(w, h)
    for i in range(n):
        ya, yb = y + h * i / n, y + h * (i + 1) / n + 1
        ass.shape(t0, t1, x, y, shape, _ass_col(_mix(top, bot, i / (n - 1))), "&H50&" if GLASS else "&H00&", layer=layer,
                  extra=rf"\clip({x:.0f},{ya:.1f},{x + w:.0f},{yb:.1f})")
    ass.shape(t0, t1, x + (10 if rounded else 0), y + 1, rect(w - (20 if rounded else 0), 1), "&HFFFFFF&", TH["gloss"],
              layer=layer)                                # lesk
    ass.shape(t0, t1, x, y + h + 2, rect(w, 3), PANEL_SHADOW, "&HEC&", layer=layer, extra=r"\blur2")   # jemný stín pod
    ass.shape(t0, t1, x, y + h, rect(w, 2), _ass_col(_mix(soft, (90, 70, 20) if key == "board" else (30, 60, 140), 0.18)),
              layer=layer + 1)                            # spodní hrana


HEAD_COLORS = {k: dict(zip(("fill", "title", "soft", "strong"), map(_bgr, v))) for k, v in HEAD_RAW.items()}


def medal_text(rank: int) -> str:
    """Barva čísla pořadí: na světlém tmavší odstín medaile (zlatá na bílé není čitelná)."""
    if TIKTOK:                                          # jako seznam diváků na TikToku: 1–3 červeně, dál šedě
        return "&H552CFE&" if rank <= 3 else "&H8A8A8A&"
    if WEBLOOK:                                         # jako tabulka na webu (.rank.r1 / r2 / r3, jinak šedá)
        return {1: "&H4AD5FF&", 2: "&HD9D1C9&", 3: "&H629AD3&"}.get(rank, "&H9C918B&")
    m = MEDALS.get(rank)
    dark = TH["medal_dark"] if STYLED else False
    return (m[1] if dark else m[0]) if m else ("&H9A9690&" if dark else "&HBEBEBE&")
MIN_CROP = 6.0           # s – nejkratší úsek s černými pruhy (co-host / duel), který se ořízne
MAX_CROPS = 4            # kolik různých výřezů nejvýš (každý = jedna větev ve filtru ffmpeg)
CENTER_HOLD = 4.0        # s – oznámení uprostřed videa (velký dar, nový titul, rekord)
OUTRO_LEN = 12.0         # s – závěrečná karta za koncem videa (poslední díl)
TOAST_BOTTOM = 90        # px (při 1280) – odsazení bublin darů od spodku obrazu (2. 12.: dřív 28, byly utopené dole)
INTRO_LEN = 4.5          # s – úvodní titulek (první díl)
RESULT_PIC = 10.0        # s – obrázek Adél po konci duelu (video / GIF běží celou svou délku)
SHORT_W, SHORT_H = 1080, 1920                # klip na výšku (Shorts)
SHORT_CAPTION = True                         # GALERIE HANBY + popisek nahoře a odkaz na konci (--no-caption vypne)
SHORT_CAP_Y = 250        # px – horní okraj popisku Shorts (nad ním ovládání aplikace YouTube na mobilu)
SHORT_BG = os.getenv("OVERLAY_SHORT_BG", "blur").strip().lower()   # 10. 12.: blur (rozmazaný stream) / dark
ASSET_NAMES = {"win": "vyhra", "lose": "prohra", "draw": "remiza", "off": "komenty"}   # off = klip při vypnutí komentářů
ASSET_EXT = (".gif", ".png", ".jpg", ".jpeg", ".mp4", ".webm", ".mov")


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


def kc(coins: int) -> str:
    """Přibližná hodnota v Kč (jako na webu: mince × 0,005 USD × kurz)."""
    return f"≈ {num(round(coins * USD_PER_COIN * CZK_PER_USD))} Kč"


def rate_day(stream_day: "date") -> "date":
    """4. 12. (Jakub): částka v Kč se po zapsání nemá měnit → kurz ECB z posledního pracovního dne PŘED dnem
    vysílání (ten je v době vysílání už vždy vyhlášený, takže web, video i miniatura ukážou totéž navždy)."""
    return stream_day - timedelta(days=1)


def load_rate(stream_day: "date | None" = None) -> None:
    global CZK_PER_USD
    env = (os.getenv("OVERLAY_USD_CZK") or "").strip().replace(",", ".")
    if env:
        try:
            CZK_PER_USD = float(env)
            return
        except ValueError:
            pass
    try:
        import httpx
        day = rate_day(stream_day or date.today()).isoformat()   # frankfurter vrátí nejbližší dřívější pracovní den
        r = httpx.get(f"https://api.frankfurter.dev/v1/{day}", params={"base": "USD", "symbols": "CZK"}, timeout=10)
        CZK_PER_USD = float(r.json()["rates"]["CZK"])
        print(f"Kurz USD/CZK {CZK_PER_USD} (ECB k {r.json().get('date', day)})")
    except Exception as ex:
        print(f"Kurz USD/CZK se nepodařilo načíst ({ex}) – použit záložní {CZK_PER_USD}")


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


def stream_starts(ffmpeg: str, video: Path) -> tuple[float, float]:
    """Začátek obrazu a zvuku v souboru (s). Záznam z TikToku je může mít různé – 29. 11. začínal zvuk dílu 2
    o 1,017 s dřív než obraz; srovnání obou na nulu pak posunulo zvuk o vteřinu proti obrazu (rty nesedí)."""
    ffprobe = str(Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix))
    if not Path(ffprobe).exists():
        ffprobe = shutil.which("ffprobe") or ffprobe
    try:
        out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type,start_time",
                              "-of", "json", str(video)], capture_output=True, text=True, check=True).stdout
        starts: dict[str, float] = {}
        for st in json.loads(out).get("streams", []):
            kind, t = st.get("codec_type"), st.get("start_time")
            if kind in ("video", "audio") and kind not in starts and t not in (None, "N/A"):
                starts[kind] = float(t)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return 0.0, 0.0
    v, a = starts.get("video"), starts.get("audio")
    if v is None or a is None:
        return 0.0, 0.0
    base = min(v, a)
    return v - base, a - base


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


SEI_SYNC = os.getenv("OVERLAY_SEI_SYNC", "1") == "1"
SYNC_OFFSET = float(os.getenv("OVERLAY_SYNC_OFFSET", "0.0"))       # s – posun událostí vůči času, kdy je Adél dostala (9. 12.: +1 s → flétna až po reakci, Jakub chce o 1 s dřív)
SYNC_GIFT_LAG = float(os.getenv("OVERLAY_SYNC_GIFT_LAG", "0"))     # s – navíc pro dary (při synchronizaci podle SEI)
SYNC_ANIM_LAG = float(os.getenv("OVERLAY_SYNC_ANIM_LAG", "0"))     # s – navíc pro dary s animací
SYNC_BATTLE_LAG = float(os.getenv("OVERLAY_SYNC_BATTLE_LAG", "-5.5"))  # 10. 12.: −5,5 ověřeno (Vítězné kolo 02:55 sedí s TikTokem); s – duel (odpočet, body, výsledek); 9. 12.: Adél
                         # se radovala před koncem odpočtu u nás → −1,5 s; LOSE pak pořád ~2 s pozdě → −3,5 s
SYNC_COMMENT_LAG = float(os.getenv("OVERLAY_SYNC_COMMENT_LAG", "1"))  # s – navíc pro komentáře (9. 12.: 0 = reagovala, až když odjel nahoru; 3 = reagovala ~2 s předtím, než se objevil)


def sei_capture_zero(video: Path, scan: float = 240.0) -> float | None:
    """9. 12.: TikTok vkládá do videa (H.264 SEI) JSON „video_e2e_delay“ s časem, kdy kamera Adél snímek zachytila
    (capture_camera, epoch ms). Vrátí epoch času zachycení PRVNÍHO snímku videa (= čas 0 v overlayi, setpts začíná od
    prvního snímku) jako medián přes první minuty; None bez SEI / bez PyAV. Zpoždění záznamu za zprávami se mezi
    vysíláními mění (6. 12. 3,7 s, 9. 12. < 1 s) – proto se měří u každého dílu zvlášť."""
    try:
        import av
    except ImportError:
        print("Synchronizace podle SEI: chybí PyAV (pip install av) – použije se pevný posun")
        return None
    pat = re.compile(rb'"capture_camera"\s*:\s*(\d{12,14})')
    vals, first = [], None
    try:
        with av.open(str(video)) as c:
            st = c.streams.video[0]
            for pkt in c.demux(st):
                if pkt.pts is None:
                    continue
                pts = float(pkt.pts * st.time_base)
                if first is None or pts < first:
                    first = pts if first is None else min(first, pts)
                if first is not None and pts - first > scan:
                    break
                m = pat.search(bytes(pkt))
                if m:
                    vals.append((pts, int(m.group(1)) / 1000.0))
    except Exception as ex:
        print(f"Synchronizace podle SEI selhala ({type(ex).__name__}: {ex})")
        return None
    if len(vals) < 3 or first is None:
        return None
    offs = sorted(cap - (pts - first) for pts, cap in vals)
    return offs[len(offs) // 2]


SEI_REMAP = os.getenv("OVERLAY_SEI_REMAP", "0") == "1"   # 17. 12.: vypnuto – zdržovalo render ~22 min na díl   # 16. 12.: jen při rozjezdu ≥ 5 s a když délka obrazu po přepočtu sedí se zvukem
REMAP_VF = ""                # 16. 12.: přepočet času obrazu podle kamery (sei_remap) – připojí se za fix_pts()


def sei_remap(video: Path, scan: float = 240.0, max_t: float | None = None,
              budget: float = 120.0) -> tuple[list[tuple[float, float]], float]:
    """16. 12.: při sekání streamu TikTok „ztrácí“ čas obrazu – časové značky snímků běží pomaleji než kamera
    (16. 12. díl 6: od 5. min se rozdíl zvětšoval až na +188 s, 12 min vysílání bylo ve videu 9 min; zvuk měl
    správnou délku). Vrátí body (čas snímku od začátku videa, o kolik je skutečný čas kamery napřed oproti začátku)
    a konec obrazu. Bez SEI nebo když se rozdíl nemění (< 1,5 s) → prázdný seznam.
    17. 12.: čte se jen do max_t s videa a nejvýš budget s – 6. 12. díl 1 (36 s videa) se četl 35 min a render
    celého vysílání se tím protáhl o ~50 min."""
    try:
        import av
    except ImportError:
        return [], 0.0
    pat = re.compile(rb'"capture_camera"\s*:\s*(\d{12,14})')
    rows, first, last = [], None, 0.0
    t_start = time.monotonic()
    try:
        with av.open(str(video)) as c:
            st = c.streams.video[0]
            for pkt in c.demux(st):
                if time.monotonic() - t_start > budget:
                    print(f"Přepočet času podle SEI vynechán: čtení videa trvá přes {budget:.0f} s")
                    return [], 0.0
                if pkt.pts is None:
                    continue
                pts = float(pkt.pts * st.time_base)
                first = pts if first is None else min(first, pts)
                if max_t is not None and pts - first > max_t:
                    break
                last = max(last, pts)
                m = pat.search(bytes(pkt))
                if m:
                    rows.append((pts, int(m.group(1)) / 1000.0))
    except Exception as ex:
        print(f"Přepočet času podle SEI selhal ({type(ex).__name__}: {ex})")
        return [], 0.0
    if len(rows) < 10 or first is None:
        return [], 0.0
    rows = [(p - first, cap) for p, cap in rows]
    base = sorted(cap - p for p, cap in rows if p < scan) or [rows[0][1] - rows[0][0]]
    base = base[len(base) // 2]
    knots: list[tuple[float, float]] = []
    win, cur, t_next = 10.0, [], 10.0
    for p, cap in rows + [(1e12, 0.0)]:
        if p >= t_next and cur:
            ps = sorted(x[0] for x in cur)
            ds = sorted(x[1] for x in cur)
            d = ds[len(ds) // 2]
            knots.append((ps[len(ps) // 2], d if abs(d) >= 1.0 else 0.0))   # šum ±1 s (snímky bez SEI) se nebere
            cur = []
            while t_next <= p:
                t_next += win
        if p < 1e11:
            cur.append((p, cap - p - base))
    if not knots or max(abs(d) for _, d in knots) < 5.0:  # jen zřetelný rozjezd (běžný šum je ±1–2 s)
        return [], last - first
    # zjednodušení (body, kde se rozdíl mění) a hlídání, aby čas obrazu pořád rostl
    simp = [knots[0]]
    for i in range(1, len(knots) - 1):
        if abs(knots[i][1] - simp[-1][1]) >= 0.4 or abs(knots[i + 1][1] - knots[i][1]) >= 0.4:
            simp.append(knots[i])
    if len(knots) > 1:
        simp.append(knots[-1])
    mono = [simp[0]]
    for p, d in simp[1:]:
        p0, d0 = mono[-1]
        if p <= p0:
            continue
        d = max(d, d0 - 0.8 * (p - p0))                  # výstup roste aspoň 0,2 s za 1 s
        mono.append((p, d))
    return mono, last - first


def remap_expr(knots: list[tuple[float, float]], shift: float) -> str:
    """Výraz D(x) pro setpts: lineárně mezi body, před prvním / za posledním konstanta; x = čas snímku od začátku
    videa. Vyvážený strom if(), ať výraz není hluboký."""
    def lin(i: int) -> str:
        (p0, d0), (p1, d1) = knots[i], knots[i + 1]
        k = (d1 - d0) / (p1 - p0)
        return f"({d0:.4f}+(x-{p0:.4f})*{k:.6f})"

    def tree(lo: int, hi: int) -> str:                   # úseky lo..hi-1 (úsek i = mezi body i a i+1)
        if hi - lo == 1:
            return lin(lo)
        mid = (lo + hi) // 2
        return f"if(lt(x,{knots[mid][0]:.4f}),{tree(lo, mid)},{tree(mid, hi)})"
    if len(knots) == 1:
        body = f"{knots[0][1]:.4f}"
    else:
        body = (f"if(lt(x,{knots[0][0]:.4f}),{knots[0][1]:.4f},if(gte(x,{knots[-1][0]:.4f}),{knots[-1][1]:.4f},"
                f"{tree(0, len(knots) - 1)}))")
    return body.replace("x", f"(T{shift:+.4f})")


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


ANIM_DIR = Path(os.getenv("OVERLAY_ANIM_DIR") or (Path.home() / ".cache" / "giftboard-anims"))


def gift_anim_urls(events: list[dict]) -> dict[str, dict]:
    """3. 12.: odkazy na originální animace darů ze zpráv o daru (sběrač zapisuje {"type": "gift_asset"}).
    Video dárky (resourceType 4 – MP4 s barvou a maskou průhlednosti vedle sebe v zipu); 22. 12.: i jiné typy, když mají
    ve videoResourceList variantu h264 (Good Afternoon = typ 8). Efekty na obličeji (typ 5) kreslí telefon hostitelky
    přímo do obrazu, ty už v záznamu jsou."""
    out: dict[str, dict] = {}
    for e in events:
        if e.get("type") != "gift_asset" or not isinstance(e.get("asset"), dict):
            continue
        a = e["asset"]
        rt = int(a.get("resourceType") or 0)
        if rt == 5:                                     # efekt na obličeji – je v záznamu sám
            continue
        urls, md5 = [], ""
        for v in a.get("videoResourceList") or []:      # h264 = obyčejné MP4 (bytevc1 = H.265, *_encrypt šifrované)
            if v.get("videoTypeName") == "h264":
                urls, md5 = list((v.get("videoUrl") or {}).get("urlList") or []), str(v.get("videoMd5") or "")
        if not urls and rt == 4:
            urls, md5 = list((a.get("resourceUrl") or {}).get("urlList") or []), str(a.get("md5") or "")
        urls = [u for u in urls if str(u).startswith("https://")]
        if urls and re.fullmatch(r"[0-9a-f]{32}", md5 or ""):
            out[str(e.get("gift_id"))] = {"urls": urls, "md5": md5, "gift": e.get("gift")}
    return out


def face_gift_ids(events: list[dict]) -> set[str]:
    """4. 12.: dárky s efektem na obličeji (resourceType 5 – brýle, krab…): telefon hostitelky je kreslí přímo
    do obrazu, takže jsou v záznamu; naše oznámení uprostřed by je jen zakrylo (FEST Explorer 3. 12.)."""
    return {str(e.get("gift_id")) for e in events if e.get("type") == "gift_asset"
            and isinstance(e.get("asset"), dict) and int(e["asset"].get("resourceType") or 0) == 5}


def fetch_anims(found: dict[str, dict]) -> dict[str, dict]:
    """Stáhne a rozbalí zipy animací do ANIM_DIR/<md5>/ (jen output.mp4 a config.json, nic jiného ze zipu);
    vrací gift_id → {mp4, cfg (rgbFrame, aFrame, w, h), dur}. Co nejde, se vynechá (zůstane vlastní efekt)."""
    if not found or os.getenv("OVERLAY_ANIMS", "1").strip().lower() in ("0", "off", "no", "ne"):
        return {}
    import zipfile
    from io import BytesIO
    out: dict[str, dict] = {}
    for gid, info in found.items():
        d = ANIM_DIR / info["md5"]
        mp4, cfgf = d / "output.mp4", d / "config.json"
        try:
            if not (mp4.exists() and cfgf.exists()):
                import httpx
                data = None
                for u in info["urls"]:
                    try:
                        r = httpx.get(u, timeout=30, follow_redirects=True)
                        if r.status_code == 200 and r.content[:2] == b"PK" and len(r.content) < 60_000_000:
                            data = r.content
                            break
                    except Exception:
                        continue
                if data is None:
                    continue
                d.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(BytesIO(data)) as z:
                    names = {Path(n).name: n for n in z.namelist() if not n.endswith("/")}
                    cfg_name = names.get("config.json")
                    if not cfg_name:
                        continue
                    cfg_raw = json.loads(z.read(cfg_name))
                    part = cfg_raw.get("portrait") or cfg_raw.get("landscape") or {}
                    vname = names.get(Path(str(part.get("path") or "output.mp4")).name)
                    if not vname:
                        continue
                    mp4.write_bytes(z.read(vname))       # pod pevným jménem – cesty ze zipu se nepoužijí
                    cfgf.write_text(json.dumps(cfg_raw), encoding="utf-8")
            raw = json.loads(cfgf.read_text(encoding="utf-8"))
            part = raw.get("portrait") or raw.get("landscape") or {}
            if "rgbFrame" not in part or "aFrame" not in part:
                # 6. 12.: starší dary (Fireworks) mají v config.json jen path/align → klasický formát AlphaPlayeru:
                # vlevo maska průhlednosti, vpravo barva, každá polovina široká jako výsledek
                vw, vh = video_size(mp4)
                part = {**part, "aFrame": [0, 0, vw // 2, vh], "rgbFrame": [vw // 2, 0, vw // 2, vh],
                        "w": vw // 2, "h": vh}
            rgb, al = [int(x) for x in part["rgbFrame"]], [int(x) for x in part["aFrame"]]
            w, h = int(part.get("w") or rgb[2]), int(part.get("h") or rgb[3])
            frames = int(part.get("f") or 0)
            dur = (frames / 30.0) if frames else (asset_duration(mp4) or 4.0)
            out[gid] = {"mp4": mp4, "cfg": {"rgb": rgb, "a": al, "w": w, "h": h}, "dur": max(1.0, min(dur, 12.0)),
                        "gift": info.get("gift")}
        except Exception as ex:
            print(f"Animace daru {info.get('gift')} ({gid}): {ex}")
    if found:
        print(f"Originální animace darů: {len(out)} z {len(found)}" + (f" ({', '.join(str(v['gift']) for v in out.values())})" if out else ""))
    return out


def anim_place(ass, start: float, cfg: dict) -> tuple[int, int, int, int, int]:
    """Kam animaci (4. 12., Jakub): na šířku celého obrazu – v duelu přes obě okna jako na TikToku, mimo duel přes
    celé video; dole zarovnaná. Když je vyšší než obraz (široké okno duelu), shora se ořízne → (x, y, š, v, vidět_v)."""
    (rx, ry, rw, rh), cropped = ass.geo.at(start)
    k = rw / cfg["w"]
    dw, dh = even(rw), even(cfg["h"] * k)
    # 4. 12. (Jakub): v duelu dole až u spodku snímku jako na mobilu (smí přečnívat pod okna), mimo duel spodek videa
    bottom = ass.geo.ch if cropped else ry + rh
    vis = min(dh, even(bottom - ry))
    return rx, bottom - vis, dw, dh, vis


def fetch_images(kind: str, keys: list[str]) -> dict:
    """Stáhne obrázky z veřejného bucketu Supabase (avatars/<user_id>, gifts/<gift_id>) jako PIL obrázky (RGBA);
    co chybí nebo nejde stáhnout, se vynechá."""
    base = avatar_base()
    keys = sorted({str(k) for k in keys if k not in (None, "") and str(k).isdigit()})
    if not base or not keys or os.getenv("OVERLAY_AVATARS", "1").strip().lower() in ("0", "off", "no", "ne"):
        return {}
    if kind != "avatars":
        base = base.rstrip("/").rsplit("/", 1)[0] + f"/{kind}/"
    try:
        import httpx
        from PIL import Image
    except ImportError as ex:
        print(f"Obrázky ({kind}) přeskočeny (chybí {ex.name}) – zůstanou iniciály / text.")
        return {}
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO

    def get(key: str):
        try:
            r = httpx.get(base + key, timeout=15, follow_redirects=True)
            if r.status_code != 200 or not r.content:
                return key, None
            im = Image.open(BytesIO(r.content))
            im.load()
            return key, im.convert("RGBA")
        except Exception:
            return key, None

    with ThreadPoolExecutor(8) as pool:
        got = {k: im for k, im in pool.map(get, keys) if im is not None}
    print(f"Obrázky {kind}: {len(got)} z {len(keys)}")
    return got


def fetch_avatars(uids: list[str]) -> dict:
    return fetch_images("avatars", uids)


EMO_H = 60               # px – výška nálepky v panelu komentářů


def fetch_emotes(urls: list[str]) -> dict:
    """Stáhne obrázky nálepek (adresy z TikTok CDN, platí jen omezenou dobu) → PIL RGBA zmenšené na výšku EMO_H.
    Co nejde stáhnout, se vynechá (v panelu pak zůstane text „[nálepka]“). Adresa začínající „/“ = místní soubor (test)."""
    urls = sorted({u for u in urls if u})
    if not urls or os.getenv("OVERLAY_AVATARS", "1").strip().lower() in ("0", "off", "no", "ne"):
        return {}
    try:
        import httpx
        from PIL import Image
    except ImportError as ex:
        print(f"Nálepky přeskočeny (chybí {ex.name}).")
        return {}
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO

    def get(u: str):
        try:
            data = Path(u).read_bytes() if u.startswith("/") else httpx.get(u, timeout=15, follow_redirects=True).content
            im = Image.open(BytesIO(data))
            im.seek(0)
            im = im.convert("RGBA")
            return u, im.resize((max(1, round(im.width * EMO_H / im.height)), EMO_H), Image.LANCZOS)
        except Exception:
            return u, None

    with ThreadPoolExecutor(8) as ex:
        out = {u: im for u, im in ex.map(get, urls) if im is not None}
    print(f"Nálepky: {len(out)} z {len(urls)} staženo.")
    return out


def round_avatar(im, size: int, ring: tuple | None = None):
    """Čtvercový výřez fotky jako kolečko (vyhlazený okraj: maska kreslená 4× větší); ring = (barva RGB, šířka)."""
    from PIL import Image, ImageDraw
    w, h = im.size
    side = min(w, h)
    sq = im.convert("RGB").crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
    sq = sq.resize((size, size), Image.LANCZOS)
    big = size * 4
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    out = sq.convert("RGBA")
    out.putalpha(mask.resize((size, size), Image.LANCZOS))
    if ring:
        col, width = ring
        r = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        ImageDraw.Draw(r).ellipse((0, 0, big - 1, big - 1), outline=col + (255,), width=width * 4)
        out.alpha_composite(r.resize((size, size), Image.LANCZOS))
    return out


def fit_image(im, size: int):
    """Obrázek daru (průhledné PNG) zmenšený do čtverce size×size."""
    from PIL import Image
    im = im.copy()
    im.thumbnail((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.alpha_composite(im, ((size - im.width) // 2, (size - im.height) // 2))
    return out



# ---------------------------------------------------------------- text s emoji a ozdobnými písmy (Pillow)
# libass emoji nevykreslí (barevné vůbec) a ozdobná písmena 𝐟𝐚𝐧𝐜𝐲 jen s fontem, který je má – komentáře se proto
# kreslí jako obrázky: hlavní písmo (Liberation Sans = metrika Arialu, jako titulky), pro chybějící znaky záložní
# písma (DejaVu, Noto, DejaVu Math pro 𝐟𝐚𝐧𝐜𝐲 písmena) a barevná emoji (Noto Color Emoji / Segoe UI Emoji).
TEXT_FONTS = {False: ["LiberationSans-Regular.ttf", "arial.ttf", "Arial.ttf", "DejaVuSans.ttf"],
              True: ["LiberationSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf", "DejaVuSans-Bold.ttf"]}
FALLBACK_FONTS = ["DejaVuSans.ttf", "NotoSans-Regular.ttf", "DejaVuMathTeXGyre.ttf", "NotoSansMath-Regular.ttf",
                  "NotoSansSymbols2-Regular.ttf", "NotoSansSymbols-Regular.ttf", "seguisym.ttf", "segoeui.ttf",
                  "FreeSerif.ttf", "FreeSans.ttf", "NotoSansCJK-Regular.ttc", "msyh.ttc", "malgun.ttf"]
EMOJI_FONTS = ["NotoColorEmoji.ttf", "seguiemj.ttf"]
if FONT == "TikTok Sans":                                # 15. 12.: komentáře stejným písmem jako zbytek
    TEXT_FONTS = {False: ["TikTokSans-Regular.ttf"] + TEXT_FONTS[False], True: ["TikTokSans-Bold.ttf"] + TEXT_FONTS[True]}
ASS_PX = 0.9             # velikost písma v titulcích (fs) → Pillow (libass počítá výšku i s horním/dolním přesahem)
_FONT_INDEX: dict[str, str] | None = None
_CMAPS: dict[str, set] = {}


def _font_index() -> dict[str, str]:
    """Název souboru (malými) → cesta: OVERLAY_FONT_DIR, collector/fonts, systémová písma (Linux, Windows)."""
    global _FONT_INDEX
    if _FONT_INDEX is None:
        dirs = [os.getenv("OVERLAY_FONT_DIR") or "", str(Path(__file__).with_name("fonts")),
                "/usr/share/fonts", "/usr/local/share/fonts", str(Path.home() / ".fonts"),
                str(Path.home() / ".local/share/fonts"), r"C:\Windows\Fonts",
                os.path.join(os.getenv("LOCALAPPDATA") or "", "Microsoft", "Windows", "Fonts")]
        _FONT_INDEX = {}
        for d in dirs:
            if d and os.path.isdir(d):
                for root, _, files in os.walk(d):
                    for f in files:
                        if f.lower().endswith((".ttf", ".otf", ".ttc")):
                            _FONT_INDEX.setdefault(f.lower(), os.path.join(root, f))
    return _FONT_INDEX


def _find_font(names: list[str]) -> list[str]:
    idx = _font_index()
    return [idx[n.lower()] for n in names if n.lower() in idx]


def _cmap(path: str) -> set:
    if path not in _CMAPS:
        try:
            from fontTools.ttLib import TTFont
            f = TTFont(path, fontNumber=0, lazy=True)
            _CMAPS[path] = set(f.getBestCmap() or {})
            f.close()
        except Exception:
            _CMAPS[path] = set()
    return _CMAPS[path]


EMOJI_JOIN = {0x200D, 0xFE0F, 0x20E3}


def _is_emoji_mod(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F or cp in EMOJI_JOIN


class RichFont:
    """Písmo jedné velikosti s náhradními písmy a barevnými emoji: šířka, zalomení, kreslení."""

    def __init__(self, fs: float, bold: bool = False):
        from PIL import ImageFont
        self.px = max(8, round(fs * ASS_PX))
        self.fonts: list[tuple[set, object]] = []
        mains = _find_font(TEXT_FONTS[bold])
        if not mains:
            raise RuntimeError("chybí písmo pro komentáře (Liberation Sans / Arial / DejaVu Sans)")
        for path in [mains[0]] + [p for p in _find_font(FALLBACK_FONTS) if p != mains[0]]:
            try:
                self.fonts.append((_cmap(path), ImageFont.truetype(path, self.px)))
            except Exception:
                pass
        self.main = self.fonts[0][1]
        self.ascent, self.descent = self.main.getmetrics()
        self.emoji = None
        for path in _find_font(EMOJI_FONTS):
            for size in (self.px, 109):                    # Noto Color Emoji je bitmapové jen ve velikosti 109
                try:
                    f = ImageFont.truetype(path, size)
                    f.getbbox("\U0001F600")
                    self.emoji = (_cmap(path), f, self.px * 1.08 / size)
                    break
                except Exception:
                    continue
            if self.emoji:
                break

    def runs(self, s: str) -> list[tuple[str, object, bool]]:
        """Rozdělí text na úseky podle písma: (text, písmo, emoji?). Znaky, které nemá žádné písmo, nahradí
        běžnou podobou (NFKC), jinak vynechá."""
        out: list[list] = []
        chars = list(s or "")
        ecmap = self.emoji[0] if self.emoji else set()

        def add(text: str, font, emoji: bool) -> None:
            if out and out[-1][1] is font and out[-1][2] == emoji:
                out[-1][0] += text
            else:
                out.append([text, font, emoji])

        i = 0
        while i < len(chars):
            ch = chars[i]
            cp = ord(ch)
            nxt = ord(chars[i + 1]) if i + 1 < len(chars) else 0
            if out and out[-1][2] and (_is_emoji_mod(cp) or (out[-1][0] and ord(out[-1][0][-1]) == 0x200D)):
                out[-1][0] += ch                            # pokračování emoji (ZWJ, barva pleti, VS16, vlajky)
                i += 1
                continue
            if cp in ecmap and (cp >= 0x1F000 or nxt == 0xFE0F or cp not in self.fonts[0][0]):
                add(ch, self.emoji[1], True)
                i += 1
                continue
            if cp in (0xFE0F, 0xFE0E, 0x200D, 0x200C, 0x200B, 0x2060) or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co"):
                if ch in "\n\t\r":
                    add(" ", self.main, False)
                i += 1
                continue
            if unicodedata.category(ch).startswith("M") and out and not out[-1][2]:
                prev = out[-1][1]                           # diakritika patří k předchozímu písmenu
                if any(f is prev and cp in cm for cm, f in self.fonts):
                    out[-1][0] += ch
                i += 1
                continue
            font = next((f for cm, f in self.fonts if cp in cm), None) or self._extra(cp)
            if font is not None:
                add(ch, font, False)
            else:
                plain = DECOR.get(ch) or unicodedata.normalize("NFKC", ch)
                if plain != ch:
                    chars[i + 1:i + 1] = list(plain)       # zkusit náhradu / běžnou podobu znaku
            i += 1
        return [tuple(r) for r in out]

    def _extra(self, cp: int):
        """Znak, který nemá žádné ze základních písem: projde ostatní nainstalovaná písma Noto (na GitHubu
        fonts-noto-core – ozdoby z cizích abeced v přezdívkách jako ꨄ, ᥫ᭡). Načítá se až při potřebě."""
        from PIL import ImageFont
        if not hasattr(self, "_extras"):
            have = set(TEXT_FONTS[False] + TEXT_FONTS[True] + FALLBACK_FONTS + EMOJI_FONTS)
            self._extras = [p for n, p in sorted(_font_index().items())
                            if n.startswith("notosans") and "-regular." in n and n not in {h.lower() for h in have}]
            self._extra_loaded: dict[str, object] = {}
        for path in self._extras:
            if cp in _cmap(path):
                if path not in self._extra_loaded:
                    try:
                        self._extra_loaded[path] = ImageFont.truetype(path, self.px)
                        self.fonts.append((_cmap(path), self._extra_loaded[path]))
                    except Exception:
                        self._extra_loaded[path] = None
                if self._extra_loaded[path] is not None:
                    return self._extra_loaded[path]
        return None

    def _w(self, text: str, font, emoji: bool) -> float:
        if emoji:
            return font.getlength(text) * self.emoji[2]
        return font.getlength(text)

    def width(self, s: str) -> float:
        return sum(self._w(*r) for r in self.runs(s))

    def wrap(self, s: str, max_w: float, max_lines: int = 2) -> list[str]:
        """Zalomí po slovech; příliš dlouhé slovo rozdělí; co se nevejde, nahradí „…“."""
        words = re.findall(r"\S+", s or "")
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = (cur + " " + w) if cur else w
            if self.width(cand) <= max_w:
                cur = cand
                continue
            if cur:
                lines.append(cur)
            cur = ""
            while self.width(w) > max_w and len(w) > 1:   # dlouhé slovo / řetěz emoji
                k = len(w)
                while k > 1 and self.width(w[:k]) > max_w:
                    k -= 1
                lines.append(w[:k])
                w = w[k:]
            cur = w
        if cur:
            lines.append(cur)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            last = lines[-1]
            while last and self.width(last + "…") > max_w:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
        return lines

    def draw(self, img, x: float, baseline: float, s: str, fill: tuple) -> float:
        """Nakreslí text od (x, účaří); vrací šířku."""
        from PIL import Image, ImageDraw
        d = ImageDraw.Draw(img)
        x0 = x
        for text, font, emoji in self.runs(s):
            if not emoji:
                d.text((x, baseline), text, font=font, fill=fill, anchor="ls")
                x += font.getlength(text)
                continue
            k = self.emoji[2]
            asc, desc = font.getmetrics()
            w = max(1, int(font.getlength(text)) + 4)
            tmp = Image.new("RGBA", (w, asc + desc + 4), (0, 0, 0, 0))
            ImageDraw.Draw(tmp).text((0, asc), text, font=font, embedded_color=True, anchor="ls")
            if abs(k - 1) > 0.01:
                tmp = tmp.resize((max(1, round(tmp.width * k)), max(1, round(tmp.height * k))), Image.LANCZOS)
            # emoji svisle na střed velkých písmen (jako v aplikaci)
            top = round(baseline - self.ascent * 0.92 - (tmp.height - (asc + desc + 4) * k) / 2 - asc * k * 0.06)
            img.alpha_composite(tmp, (round(x), max(top, 0)))
            x += font.getlength(text) * k
        return x - x0


_RICH: dict[tuple, RichFont] = {}


def rich_font(fs: float, bold: bool = False) -> RichFont:
    key = (round(fs * 10), bold)
    if key not in _RICH:
        _RICH[key] = RichFont(fs, bold)
    return _RICH[key]


def ass_rgb(c: str) -> tuple[int, int, int]:
    """Barva z titulků (&HBBGGRR&) → RGB."""
    h = c.strip("&H").rjust(6, "0")[-6:]
    return int(h[4:6], 16), int(h[2:4], 16), int(h[0:2], 16)


class Pics:
    """Obrázky v jednom obdélníku snímku (box = x, y, š, v) v čase. Každý stav (kombinace viditelných obrázků)
    = jedno průhledné PNG; ffmpeg je čte jako sekvenci a položí přes titulky."""

    def __init__(self, box: tuple[int, int, int, int], prefix: str):
        self.box, self.prefix, self.items = box, prefix, []
        self._cache: dict[tuple, object] = {}

    def image(self, start: float, end: float, x: float, y: float, key: tuple, make, z: int = 0) -> None:
        """make() vyrobí obrázek jen poprvé (podle key)."""
        if end <= start:
            return
        if key not in self._cache:
            self._cache[key] = make()
        self.items.append([start, end, round(x) - self.box[0], round(y) - self.box[1], key, self._cache[key], z])

    def avatar(self, start: float, end: float, x: int, y: int, uid: str, photo, size: int, z: int = 0,
               ring: tuple | None = None, pop: bool = False) -> None:
        """Kulatá profilovka; pop = krátce „naskočí“ (zvětšení 60 % → 108 % → 100 %)."""
        steps = [(0.0, 1.0)]
        if pop:
            steps = [(0.0, 0.6), (0.06, 0.85), (0.12, 1.08), (0.2, 1.0)]
        for i, (dt, k) in enumerate(steps):
            s0 = start + dt
            s1 = start + steps[i + 1][0] if i + 1 < len(steps) else end
            sz = max(8, round(size * k))
            off = (size - sz) / 2
            self.image(s0, min(s1, end), x + off, y + off, ("av", uid, sz, ring),
                       lambda sz=sz: round_avatar(photo, sz, ring), z)

    def cut(self, windows: list[tuple[float, float]], only: str | None = None) -> None:
        """Vyřízne časová okna (např. karta s výsledkem duelu přes žebříček); only = jen položky s tímto klíčem."""
        for ws, we in windows:
            out = []
            for it in self.items:
                s0, s1 = it[0], it[1]
                if s1 <= ws or s0 >= we or (only and it[4][0] != only):
                    out.append(it)
                    continue
                if s0 < ws:
                    out.append([s0, ws, *it[2:]])
                if s1 > we:
                    out.append([we, s1, *it[2:]])
            self.items = out

    def spans(self, end: float) -> list[tuple[float, float]]:
        """Kdy je ve vrstvě něco vidět (sloučené intervaly) – mimo ně ffmpeg vrstvu vůbec neskládá."""
        iv = sorted((max(it[0], 0.0), min(it[1], end)) for it in self.items if it[1] > 0 and it[0] < end)
        out: list[list[float]] = []
        for s0, s1 in iv:
            if out and s0 <= out[-1][1] + 0.05:
                out[-1][1] = max(out[-1][1], s1)
            else:
                out.append([s0, s1])
        return [(a, b) for a, b in out]

    def write(self, folder: Path, end: float, upto: float | None = None) -> Path | None:
        """Vyrobí PNG pro každý stav a seznam pro concat demuxer; None, když není co kreslit.
        upto = délka výstupu: stavy po ní se nevyrábějí (1. 12.: klip na 48 s vyráběl obrázky komentářů na hodinu
        dopředu), poslední stav jen vydrží do end."""
        lim = min(end, upto) if upto else end
        items = [it for it in self.items if it[1] > 0 and it[0] < lim]
        if not items:
            return None
        from PIL import Image
        cuts = sorted({0.0, lim, *(min(max(it[0], 0.0), lim) for it in items), *(min(max(it[1], 0.0), lim) for it in items)})
        segs: list[list] = []                            # [od, do, klíč stavu]
        for a, b in zip(cuts, cuts[1:]):
            if b - a < 0.001:
                continue
            state = tuple(sorted({(it[6], it[2], it[3], it[4]) for it in items if it[0] < b and it[1] > a}))
            if segs and segs[-1][2] == state:
                segs[-1][1] = b
            else:
                segs.append([a, b, state])
        if segs and lim < end:
            segs[-1][1] = end
        files: dict[tuple, str] = {}
        lookup = {(it[6], it[2], it[3], it[4]): it[5] for it in items}
        todo: list[tuple[tuple, str]] = []
        for _, _, state in segs:
            if state in files:
                continue
            files[state] = f"{self.prefix}{len(files):05d}.png"
            todo.append((state, files[state]))

        def make(job: tuple[tuple, str]) -> None:
            state, name = job
            img = Image.new("RGBA", (self.box[2], self.box[3]), (0, 0, 0, 0))
            for k in state:                              # seřazeno podle z (vrstvy), pak polohy
                img.alpha_composite(lookup[k], (max(k[1], 0), max(k[2], 0)))
            img.save(folder / name, compress_level=1)

        for state, _ in todo:                            # obrázky položek vyrobit předem (mají vlastní cache)
            for k in state:
                lookup[k].load()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max(1, min(8, os.cpu_count() or 2))) as ex:   # skládání a zlib uvolňují GIL
            list(ex.map(make, todo))
        lst = folder / f"{self.prefix}.txt"
        lines = ["ffconcat version 1.0"]
        for a, b, state in segs:
            lines += [f"file {files[state]}", f"duration {b - a:.3f}"]
        lines.append(f"file {files[segs[-1][2]]}")       # poslední obrázek ještě jednou (jinak se jeho délka nepočítá)
        lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Obrázková vrstva {self.prefix}: {len(files)} různých stavů, {len(segs)} změn")
        return lst


# ---------------------------------------------------------------- stavba titulků
def even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


VIDEO_FRAME = os.getenv("OVERLAY_VIDEO_FRAME", "").strip().lower() in ("1", "ano", "on")   # 15. 12.: rámeček videa
VIDEO_INSET = os.getenv("OVERLAY_VIDEO_INSET", "").strip().lower() in ("1", "ano", "on")   # video na výšku panelů


class Geo:
    """Rozvržení výstupního snímku: vlevo žebříček dárců, uprostřed sloupec s videem, vpravo komentáře.
    Video (w×h = sjednocený rozměr zdroje) se zmenší na celou výšku snímku. Během co-hostu / duelu (černé pruhy
    nad a pod okny) se místo celého videa ukáže jen výřez s okny, roztažený na celou šířku sloupce."""

    def __init__(self, w: int, h: int, short: bool = False):
        self.w, self.h, self.short = w, h, short
        if short:                                        # klip na výšku: jen video přes celý snímek
            self.cw, self.ch = SHORT_W, SHORT_H
            self.board = self.panel = None
            self.col = (0, SHORT_W)
        else:
            self.cw, self.ch = CANVAS_W, CANVAS_H
            self.board = (MARGIN, MARGIN, BOARD_W, CANVAS_H - 2 * MARGIN)
            self.panel = (CANVAS_W - MARGIN - PANEL_W, MARGIN, PANEL_W, CANVAS_H - 2 * MARGIN)
            self.col = (MARGIN + BOARD_W + PANEL_GAP, self.panel[0] - PANEL_GAP)   # sloupec videa (od, do)
        self.video = self.fit((0, 0, w, h))
        self.u = self.video[3] / 1280                    # měřítko prvků ve videu vůči 720×1280
        self.crops: list[tuple[float, float, tuple, tuple]] = []   # (od, do [s výstupu], výřez ve w×h, kam na snímku)

    def fit(self, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """Kam na snímek patří obraz / výřez: co největší ve sloupci videa, na střed.
        15. 12.: OVERLAY_VIDEO_INSET=1 – obraz jen na výšku postranních panelů (stejný horní a dolní okraj)."""
        col_w = self.col[1] - self.col[0]
        top = (MARGIN + (7 if VIDEO_FRAME else 0)) if (VIDEO_INSET and not self.short) else 0   # rámeček = okraj panelů
        avail_h = self.ch - 2 * top
        k = min(col_w / box[2], avail_h / box[3])
        dw, dh = even(box[2] * k), even(box[3] * k)
        return self.col[0] + (col_w - dw) // 2, top + (avail_h - dh) // 2, dw, dh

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
        self.gift_imgs: dict = {}                        # gift_id → obrázek daru (PIL)
        self.pics = Pics(geo.board, "pic") if geo.board else None   # profilovky v žebříčku vlevo
        self.stamp: datetime | None = None              # začátek vysílání (datum v úvodu, kartě duelu, závěru)
        self.gb = None                                   # fotky a obrázky darů v bublinách (build_gifts)
        self.fx = Pics((0, 0, w, h), "fx")               # obrázky kdekoli na snímku (oznámení, závěr) – jen občas
        self.cm: Pics | None = None                      # panel komentářů jako obrázky (emoji, fotky, odznaky)
        self.duel_photos: dict = {}                      # adresa → profilovka soupeřky (úvod duelu)
        self.xmas = False                                # 9. 12.: vánoční vzhled (xmas.py, 21.–26. 12.)
        self.xm_l: Pics | None = None                    # vánoční výzdoba vlevo / vpravo (věnce, vločky, čepice sněhu)
        self.xm_v: Pics | None = None                    # 16. 12.: sněhová čepice na horní hraně okna vysílání
        self.xm_c: Pics | None = None                    # 16. 12.: vánoční věnec přes horní okraj videa (jednoduché vysílání)
        self.xm_r: Pics | None = None
        self.bar_rect: tuple | None = None               # časová osa vysílání v panelu komentářů (lízátko)
        self.board_lines: list[int] = []                 # vodorovné čáry žebříčku (sněhové čepice)
        self.tl: Pics | None = None                      # ikonky na časové ose vysílání (🎁, ⚔️, 🏆)
        self.title_steps: list[tuple[float, list[str]]] = []
        self.alltime_ids: dict[str, str] = {}            # @jméno → user_id (celkový žebříček z databáze)
        self.alltime_rank: dict[str, int] = {}           # user_id → pořadí v celkovém žebříčku před vysíláním
        self.users: dict[str, dict] = {}                 # uid → odznaky a fotka komentujícího (události „user“)
        self.stream_span: tuple[float, float] | None = None   # začátek a konec celého vysílání (časová osa)
        self.moments: list[dict] = []                    # velké dary, nové tituly, rekord → oznámení uprostřed
        self.chapters: list[dict] = []                   # kapitoly pro YouTube {t, title, prio}
        self.thumbs: list[dict] = []                     # 3. 12.: momenty pro miniaturu {t, kind, score} (thumbs.py)
        self.muted: list[dict] = []                      # 3. 12.: poslední komentář každého ztlumeného {who, text, t, img}
        self.span: tuple[float, float] | None = None     # úsek se záznamem vysílání (bez úvodu a závěrečné karty)
        self.stats: dict = {}                            # rekord, nováčci (od sběrače)
        self.new_ids: set[str] = set()
        self.assets: dict[str, list[Path]] = {}          # výsledek duelu → obrázky / GIFy / videa (náhodně)
        self.asset_spans: dict[Path, list] = {}          # soubor → [(od, do, x, y, š, v)]
        self.anims: dict[str, dict] = {}                 # 3. 12.: gift_id → originální animace TikToku {mp4, cfg, dur}
        self.quiet: list[tuple[float, float]] = []       # 4. 12.: úseky s vypnutými komentáři (čas videa)
        self.face_gifts: set[str] = set()                # 4. 12.: efekty na obličeji (telefon je kreslí do obrazu)
        self.anim_spans: list[tuple] = []                # [(mp4, cfg, od, do, x, y, š, v)]
        self.slots: list[tuple[float, float]] = []       # obsazené časy oznámení uprostřed
        self.totals_final: dict[str, dict] = {}          # dárci vysílání na konci (závěrečná karta)
        self.battle_results: list[dict] = []
        self.chrome: dict = {}                           # 14. 12.: GALERIE – co nakreslit do pozadí (panely, oddíly, kartička)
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
Style: Alert,{ALERT_FONT},{round(ALERT_FS*u)},{GOLD_ALERT},&H00FFFFFF,&H00202020,&H80000000,0,0,0,0,100,100,1,0,1,{round(4*u)},{round(3*u)},5,0,0,0,1
Style: Big,{FONT},{round(44*u)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,{round(3*u)},{round(2*u)},5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def add(self, start: float, end: float, style: str, text: str, layer: int = 0) -> None:
        if end - start >= 0.02 and end > 0:
            self.lines.append((start, f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}"))

    def cut_lines(self, i0: int, i1: int, windows: list[tuple[float, float]]) -> None:
        """15. 12.: titulky self.lines[i0:i1] se v časových oknech schovají (např. štítek Aktuálně vybráno
        během přehledu ztlumených komentářů)."""
        def secs_(v: str) -> float:
            h, m, x = v.split(":")
            return int(h) * 3600 + int(m) * 60 + float(x)
        out = []
        for st, ln in self.lines[i0:i1]:
            head, a_, b_, rest = ln.split(",", 3)
            spans = [(max(st, 0.0), secs_(b_))]
            for ws, we in windows:
                nxt = []
                for s0, s1 in spans:
                    if s1 <= ws or s0 >= we:
                        nxt.append((s0, s1))
                        continue
                    if s0 < ws:
                        nxt.append((s0, ws))
                    if s1 > we:
                        nxt.append((we, s1))
                spans = nxt
            out += [(s0, f"{head},{ass_time(s0)},{ass_time(s1)},{rest}") for s0, s1 in spans if s1 - s0 >= 0.02]
        self.lines[i0:i1] = out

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
            gid = str(e.get("gift_id") or "")
            c = {"ev": e, "steps": [], "lag": max(ANIM_LAG - GIFT_LAG, 0.0) if gid in ass.anims or gid in ass.face_gifts else 0.0}
            combos.append(c)
            open_[key] = c
        count = int(e.get("count") or 1)
        if not c["steps"] or count != c["steps"][-1][1]:
            c["steps"].append((e["t"], count))
        c["last"] = e["t"]
        if not e.get("streak"):
            open_.pop(key, None)                        # série skončila

    u = ass.u
    # rozměry podle webu TikToku (3. 12., naměřeno): bublina 200×48, fotka 40, text 100, obrázek daru 40 uvnitř vpravo
    ph = round(62 * u)
    q = ph / 48                                          # px webu → px výstupu
    pad, av, gsz, pw = round(4 * q), round(40 * q), round(40 * q), round(200 * q)
    fs_name, fs_sub = round(15 * q), round(12.5 * q)
    fs_x, fs_cnt = round(24 * q), round(34 * q)
    txt_max = round(100 * q)
    # 3. 12.: bubliny jako TikTok – fotka dárce, oříznutý popisek, obrázek daru přes konec bubliny, bílé „x N“.
    # Fotky a obrázky darů ve vlastní vrstvě (ass.gb) jen přes levý dolní roh obrazu (malá PNG).
    rects = [ass.geo.video] + [c[3] for c in ass.geo.crops]
    gx0 = min(r[0] for r in rects)
    gx1 = max(r[0] for r in rects) + round(560 * u)
    gy1 = max(r[1] + r[3] for r in rects)
    gy0 = min(r[1] + r[3] for r in rects) - round((TOAST_BOTTOM + 8) * u) - TOAST_LANES * round(ph + 12 * u) - gsz
    ass.gb = Pics((gx0, max(0, gy0), gx1 - gx0, gy1 - max(0, gy0)), "gb")
    lane_free = [-1e9] * TOAST_LANES
    owner: list[int | None] = [None] * TOAST_LANES
    plan: list[list] = []                                # [série, od, do, pruh]
    for c in sorted(combos, key=lambda c: c["steps"][0][0] + c["lag"]):
        start, end = vt(c["steps"][0][0]) + c["lag"], vt(c["last"]) + c["lag"] + TOAST_HOLD
        lane = next((i for i in range(TOAST_LANES) if lane_free[i] <= start), None)
        if lane is None:                                 # všechny pruhy obsazené → nejstarší bublina uhne
            lane = min(range(TOAST_LANES), key=lambda i: lane_free[i])
            if owner[lane] is not None:
                plan[owner[lane]][2] = max(plan[owner[lane]][1] + 0.3, start)
        lane_free[lane], owner[lane] = end, len(plan)
        plan.append([c, start, end, lane])
    seen_new: set[str] = set()
    for c, start, end, lane in plan:
        (rx, ry, rw, rh), _ = ass.geo.at(start)          # bubliny vlevo dole v obraze (i ve výřezu duelu)
        x = rx + round(14 * u)
        e, y = c["ev"], round(ry + rh - TOAST_BOTTOM * u - ph - lane * (ph + 12 * u))
        who, gift = name_of(e), clean(e.get("gift"), 22) or "dárek"
        sub = f"poslal(a) {gift}"
        uid = str(e.get("uid") or "")
        first = uid in ass.new_ids and uid not in seen_new   # úplně první dar v životě → NOVÁČEK
        if first:
            seen_new.add(uid)
            sub = f"NOVÁČEK · {sub}"
        while len(who) > 2 and text_w(who, fs_name, True) > txt_max:
            who = who[:-2].rstrip() + "…"
        while len(sub) > 2 and text_w(sub, fs_sub, first) > txt_max:
            sub = sub[:-2].rstrip() + "…"
        gimg = ass.gift_imgs.get(str(e.get("gift_id") or ""))
        col = AVATAR_COLORS[sum(map(ord, str(e.get("uid") or who))) % len(AVATAR_COLORS)]
        fade = r"\fad(180,300)"
        slide = rf"\move({x - 40},{y},{x},{y},0,180)"
        # bublina, avatar s iniciálou, jméno a dar
        # pozadí: přechod vlevo tmavší (40 %) → vpravo průhlednější (12 %), jako web – tři vrstvy oříznuté zprava
        for al, frac in (("&HE0&", 1.0), ("&HED&", 0.8), ("&HED&", 0.6), ("&HED&", 0.4), ("&HED&", 0.2)):
            clip = rf"\clip(0,0,{round(x + pw * frac)},{ass.geo.ch})" if frac < 1 else ""
            ass.add(start, end, "Shape", rf"{{\an7{slide}\p1\bord0\shad0\c&H000000&\1a{al}{clip}{fade}}}"
                                         rf"{rrect(pw, ph, ph / 2)}", 3)
        ass.add(start, end, "Shape", rf"{{\an7\move({x - 40 + pad},{y + pad},{x + pad},{y + pad},0,180)\p1\bord0\shad0"
                                     rf"\c{col}{fade}}}{rrect(av, av, av / 2)}", 4)
        ass.add(start, end, "Text", rf"{{\an5\move({x - 40 + pad + av // 2},{y + ph // 2},{x + pad + av // 2},{y + ph // 2},0,180)"
                                    rf"\b1\fs{round(26*u)}{fade}}}{initial(who)}", 5)
        tx = x + pad + av + round(4 * q)
        ny = y + round(25 * q)
        ass.add(start, end, "Text", rf"{{\an1\move({tx - 40},{ny},{tx},{ny},0,180)\b1\fs{fs_name}\bord0\shad0"
                                    rf"{fade}}}{who}", 5)
        sub_txt = (rf"{{\b1\c{GOLD}}}NOVÁČEK{{\b0\c&HD0D0D0&}} · " + sub.split(" · ", 1)[1]) if first and " · " in sub else sub
        sy = y + round(27 * q)
        ass.add(start, end, "Text", rf"{{\an7\move({tx - 40},{sy},{tx},{sy},0,180)"
                                    rf"\fs{fs_sub}\c&HFFFFFF&\bord0\shad0{fade}}}{sub_txt}", 5)
        img_from = start + 0.18                          # po dojetí bubliny
        photo = ass.avatars.get(uid)
        if photo is not None and end > img_from:         # fotka přes kolečko s iniciálou
            ass.gb.avatar(img_from, end - 0.25, x + pad, y + pad, uid, photo, av)
        if gimg is not None and end > img_from:          # obrázek daru uvnitř pravého konce bubliny (jako web)
            ass.gb.image(img_from, end - 0.25, x + pw - round(12 * q) - gsz, y + pad, ("gift", str(e.get("gift_id")), gsz),
                         lambda g=gimg: fit_image(g, gsz), z=1)
        # „x N“ za bublinou: malé x + velké číslo kurzívou, číslo při každém zvýšení „poskočí“
        cx = round(x + pw + 6 * q)
        # 3. 12.: x a číslo v JEDNOM řádku – titulky je pak posadí na společné účaří (dva samostatné nápisy se zarovnávaly
        # podle spodku řádku → větší číslo vyjelo nad x); „poskočení“ (\t) platí jen pro číslo za ním
        steps = c["steps"]
        for i, (t, count) in enumerate(steps):
            s = vt(t) + c["lag"]
            nxt = min(vt(steps[i + 1][0]) + c["lag"] if i + 1 < len(steps) else end, end)   # bublina mohla uhnout dřív
            f = (r"\fad(120,0)" if i == 0 else "") + (r"\fad(0,300)" if i == len(steps) - 1 and i > 0 else "")
            if i == 0 and len(steps) == 1:
                f = r"\fad(120,300)"
            ass.add(s, nxt, "Text", rf"{{\an4\pos({cx},{y + ph // 2})\b1\i1\bord{max(1, round(u))}\3c&H000000&\3a&HB0&\shad0{f}"
                                    rf"\fs{fs_x}}}x{{\fs{fs_cnt}\fscx150\fscy150\t(0,160,\fscx100\fscy100)}}{count}", 6)
        total = int(e.get("unit") or 0) * steps[-1][1]
        if total >= BIG_GIFT:                           # velký dar → oznámení uprostřed (s fotkou a obrázkem daru)
            ass.moments.append({"kind": "gift", "t": start, "uid": uid, "who": who, "gift": gift,
                                "gift_id": e.get("gift_id"), "count": steps[-1][1], "total": total,
                                "prio": 2 if total >= 999 else 1})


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


def metal_stripes(ass: "Ass", t0: float, t1: float, x: float, y: float, w: float, h: float, r: float, layer: int,
                  fad: str = "", seed: int = 0, step: int = 2) -> None:
    """15. 12.: broušení v titulcích – tenké vodorovné vlásečnice (světlé / tmavé, náhodné krytí), v zaoblených
    rozích zkrácené, aby nepřetékaly mimo kartu."""
    import math
    import random as _rnd
    rs = _rnd.Random(seed)
    for yy in range(round(y) + 2, round(y + h) - 2, step):
        v = rs.random()
        if v >= 0.55:
            continue
        dy = min(yy - y, y + h - yy)
        ins = r - math.sqrt(max(0.0, r * r - (r - dy) ** 2)) if dy < r else 0.0
        ass.shape(t0, t1, x + 2 + ins, yy, rect(max(1.0, w - 4 - 2 * ins), 1),
                  "&HFFFFFF&" if v < 0.3 else "&H40392F&", "&H%02X&" % (222 + round(v * 50)), layer=layer, extra=fad)


def metal_plate_ass(ass: "Ass", t0: float, t1: float, x: float, y: float, w: float, h: float, r: float, layer: int,
                    fad: str = "", seed: int = 0, shadow: bool = True) -> None:
    """15. 12.: deska z broušeného hliníku kreslená titulky (karty, úvod, závěr) – stín, kovový obrys, plocha,
    vlásečnice a lesk na horní hraně (jako panely vzhledu ocel)."""
    body = (METAL_PANEL - 3, METAL_PANEL, METAL_PANEL + 4)
    if shadow:
        ass.shape(t0, t1, x + 4, y + 12, rrect(w - 8, h, r), "&H000000&", "&H90&", layer=layer, extra=r"\blur14" + fad)
    ass.shape(t0, t1, x, y, rrect(w, h, r), "&H7E746E&", layer=layer, extra=fad)
    ass.shape(t0, t1, x + 1, y + 1, rrect(w - 2, h - 2, max(1, r - 1)), _ass_col(body), layer=layer, extra=fad)
    metal_stripes(ass, t0, t1, x, y, w, h, r, layer, fad, seed)
    ass.shape(t0, t1, x + r, y + 2, rect(max(1, w - 2 * r), 1), "&HFFFFFF&", "&H40&", layer=layer, extra=fad)


def brushify(img, amp: float = 9.0, seed: int = 0):
    """15. 12.: Pillow obrázek (RGBA) „přebrousit“ – vodorovné vlásečnice přes plochu (kartičky v komentářích)."""
    import numpy as np
    from PIL import Image
    w, h = img.size
    rng = np.random.default_rng(seed + w * 31 + h)
    n = rng.normal(0, 1, (h, max(4, w // 60))).astype(np.float32)
    n = np.asarray(Image.fromarray(((n * 40 + 128).clip(0, 255)).astype(np.uint8)).resize((w, h), Image.BICUBIC),
                   np.float32) - 128
    a = np.asarray(img, np.float32)
    a[..., :3] = np.clip(a[..., :3] + (n * amp / 40)[..., None], 0, 255)
    return Image.fromarray(a.astype(np.uint8), "RGBA")


def _vgrad(w: int, h: int, top: tuple, bottom: tuple):
    """Svislý přechod barev (Pillow RGBA)."""
    from PIL import Image
    col = Image.new("RGBA", (1, 2))
    col.putpixel((0, 0), top + (255,))
    col.putpixel((0, 1), bottom + (255,))
    return col.resize((w, h), Image.BILINEAR)


# ---------------------------------------------------------------- GALERIE (14. 12.)
# tóny stěny a desek (OVERLAY_GAL_TONE): grafit = teplá tmavší šedá, svetla = světlejší šedá
GAL_TONES = {   # 14. 12. (Jakub): neutrální tmavě šedá, ne do hněda
    "seda": {"wall": ((98, 99, 103), (68, 69, 73), (50, 51, 54)), "face": ((76, 77, 81), (68, 69, 73)),   # 14. 12.: stěna o kus světlejší
             "head": ((92, 93, 98), (84, 85, 90)), "well": ((53, 54, 58), (59, 60, 64))},
    "svetla": {"wall": ((110, 111, 115), (76, 77, 81), (56, 57, 60)), "face": ((94, 95, 99), (85, 86, 90)),
               "head": ((110, 111, 116), (101, 102, 107)), "well": ((70, 71, 75), (77, 78, 82))},
    "grafit": {"wall": ((70, 71, 75), (44, 45, 49), (30, 31, 34)), "face": ((66, 67, 71), (58, 59, 63)),
               "head": ((82, 83, 88), (74, 75, 80)), "well": ((44, 45, 49), (50, 51, 55))},
    # 14. 12. (Jakub): stěna skoro tak světlá jako původní vzhled, panely zůstávají tmavě šedé
    "svetla-stena": {"wall": ((242, 243, 246), (226, 228, 232), (206, 208, 213)), "face": ((76, 77, 81), (68, 69, 73)),
                     "head": ((92, 93, 98), (84, 85, 90)), "well": ((53, 54, 58), (59, 60, 64))},
    # 15. 12. (Jakub: „grafit celkem dobrý, možná trochu zesvětlit pozadí“) – panely jako grafit, stěna světlejší
    "grafit-svetlejsi": {"wall": ((90, 91, 96), (62, 63, 67), (44, 45, 48)), "face": ((66, 67, 71), (58, 59, 63)),
                         "head": ((82, 83, 88), (74, 75, 80)), "well": ((44, 45, 49), (50, 51, 55))},
    "grafit-svetlejsi2": {"wall": ((110, 111, 116), (80, 81, 86), (58, 59, 63)), "face": ((66, 67, 71), (58, 59, 63)),
                          "head": ((82, 83, 88), (74, 75, 80)), "well": ((44, 45, 49), (50, 51, 55))},
    "stredni": {"wall": ((156, 157, 161), (128, 129, 133), (104, 105, 109)), "face": ((76, 77, 81), (68, 69, 73)),
                "head": ((92, 93, 98), (84, 85, 90)), "well": ((53, 54, 58), (59, 60, 64))},
}
GAL_ACCENT = {"board": (214, 172, 84), "panel": (110, 152, 214)}       # linka pod hlavičkou: zlatá / modrá
GAL_TONE = GAL_TONES.get(os.getenv("OVERLAY_GAL_TONE", "svetla-stena").strip().lower(), GAL_TONES["svetla-stena"])
GAL_WALL, GAL_FACE = GAL_TONE["wall"], GAL_TONE["face"]
GAL_NOISE = float(os.getenv("OVERLAY_GAL_NOISE", "0.15"))   # síla zrna stěny (proti pruhům v přechodech; 0 = bez)
GAL_INK = {"board": (255, 222, 146), "panel": (198, 222, 255)}         # nadpisy: zlatá / modrá (14. 12.: prosvícené)
MEDAL_METAL = {   # (přechod odshora, okraj, rytina)
    1: ([(0.0, (255, 241, 196)), (0.42, (242, 201, 104)), (0.58, (222, 168, 62)), (1.0, (249, 213, 122))],
        (128, 90, 24), (96, 62, 8)),
    2: ([(0.0, (252, 253, 255)), (0.42, (218, 223, 230)), (0.58, (190, 197, 206)), (1.0, (234, 238, 242))],
        (110, 118, 128), (58, 64, 74)),
    3: ([(0.0, (252, 216, 186)), (0.42, (222, 154, 104)), (0.58, (198, 126, 74)), (1.0, (238, 182, 136))],
        (120, 70, 34), (86, 42, 12)),
}
MEDAL_RING = {1: (232, 186, 88), 2: (206, 212, 220), 3: (210, 142, 88)}   # kroužek kolem profilovky top 3


def _font_px(file: str, px: float):
    from PIL import ImageFont
    return ImageFont.truetype(str(Path(__file__).with_name("fonts") / file), max(1, round(px)))


def _stops_grad(w: int, h: int, stops: list) -> "Image":
    """Svislý přechod přes víc barev (kov)."""
    from PIL import Image
    col = Image.new("RGB", (1, h))
    for y in range(h):
        f = y / max(h - 1, 1)
        for (a_, ca), (b_, cb) in zip(stops, stops[1:]):
            if f <= b_:
                c = tuple(round(x + (z - x) * (f - a_) / max(b_ - a_, 1e-6)) for x, z in zip(ca, cb))
                break
        col.putpixel((0, y), c)
    return col.resize((w, h))


def medal_img(rank: int, size: int = 34):
    """Kovová medaile s vyrytým pořadím (zlatá / stříbrná / bronzová) – kreslí se 4× větší a zmenší."""
    from PIL import Image, ImageDraw, ImageFilter
    stops, rim, ink = MEDAL_METAL[rank]
    S = 4
    B = size * S
    out = Image.new("RGBA", (B, B + 2 * S), (0, 0, 0, 0))
    sh = Image.new("L", out.size, 0)                     # stín pod medailí
    ImageDraw.Draw(sh).ellipse((S, 2 * S, B - S, B + S), fill=120)
    out.paste((0, 0, 0, 255), (0, 0), sh.filter(ImageFilter.GaussianBlur(2 * S)))
    d = ImageDraw.Draw(out)
    d.ellipse((0, 0, B - 1, B - 1), fill=rim + (255,))
    inset = round(1.6 * S)
    face = _stops_grad(B - 2 * inset, B - 2 * inset, stops)
    m = Image.new("L", face.size, 0)
    ImageDraw.Draw(m).ellipse((0, 0, face.width - 1, face.height - 1), fill=255)
    out.paste(face, (inset, inset), m)
    ring = round(4.2 * S)                                # vnitřní ražený kroužek
    d.ellipse((ring, ring, B - 1 - ring, B - 1 - ring), outline=tuple(max(0, c - 34) for c in stops[2][1]) + (150,),
              width=max(1, round(0.9 * S)))
    f = _font_px("Inter-ExtraBold.otf", B * 0.56)
    t = str(rank)
    cx, cy = B / 2, B / 2 + S * 0.4
    d.text((cx, cy + S * 0.9), t, font=f, fill=(255, 255, 255, 120), anchor="mm")   # světlý odlesk rytiny
    d.text((cx, cy), t, font=f, fill=ink + (255,), anchor="mm")
    return out.resize((size, size + 2), Image.LANCZOS)


def plate_img(rank: int, text: str, h: int = 24):
    """Rytá kovová plaketka s titulem (RICO / PONGO / CHARLEY) – jako štítek na stěně dárců v galerii."""
    from PIL import Image, ImageDraw, ImageFilter
    stops, rim, ink = MEDAL_METAL[rank]
    S = 4
    f = _font_px("Inter-ExtraBold.otf", 13.5 * S)
    sp = 1.6 * S                                          # prostrkání písmen
    tw = sum(f.getlength(ch) for ch in text) + sp * (len(text) - 1)
    W_, H_ = round(tw + 22 * S), h * S
    out = Image.new("RGBA", (W_, H_ + 2 * S), (0, 0, 0, 0))
    sh = Image.new("L", out.size, 0)
    ImageDraw.Draw(sh).rounded_rectangle((S, 2 * S, W_ - S, H_ + S), radius=6 * S, fill=110)
    out.paste((0, 0, 0, 255), (0, 0), sh.filter(ImageFilter.GaussianBlur(1.5 * S)))
    d = ImageDraw.Draw(out)
    d.rounded_rectangle((0, 0, W_ - 1, H_ - 1), radius=6 * S, fill=rim + (255,))
    inset = round(1.4 * S)
    face = _stops_grad(W_ - 2 * inset, H_ - 2 * inset, stops)
    m = Image.new("L", face.size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, face.width - 1, face.height - 1), radius=5 * S, fill=255)
    out.paste(face, (inset, inset), m)
    for dx, dy, col in ((0, 0.9 * S, (255, 255, 255, 120)), (0, 0, ink + (255,))):   # odlesk, pak rytina
        x = (W_ - tw) / 2
        for ch in text:
            d.text((x + dx, H_ / 2 + dy + 0.3 * S), ch, font=f, fill=col, anchor="lm")
            x += f.getlength(ch) + sp
    return out.resize((round(W_ / S), h + 2), Image.LANCZOS)


def backdrop_img(geo: "Geo", lum: int = 160):
    """Pozadí kolem panelů (OVERLAY_BACKDROP): plynulý šikmý přechod chladné šedé, světlo za panely, ztmavené rohy."""
    import numpy as np
    from PIL import Image
    W, H = geo.cw, geo.ch
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    u, v = xx / W, yy / H
    t = np.clip(0.55 * u + 0.45 * v, 0, 1)               # šikmo: vlevo nahoře světlejší
    L = lum + 22 - 44 * t
    for box in (geo.board, geo.panel):                   # měkké světlo za panely
        if box:
            x, y, w, h = box
            cx, cy = x + w / 2, y + h / 2
            L += 20 * np.exp(-(((xx - cx) / (w * 0.95)) ** 2 + ((yy - cy) / (h * 0.75)) ** 2))
    L -= 26 * np.clip(((u - 0.5) ** 2 + (v - 0.5) ** 2) * 2.2 - 0.18, 0, 1)   # rohy do tmava
    if BACKDROP == "reflektor":                          # 15. 12. návrh: světlo za videem, okraje tmavší (oko jde na stream)
        cx_ = (geo.col[0] + geo.col[1]) / 2 if geo.col else W / 2
        L += 34 * np.exp(-(((xx - cx_) / (W * 0.2)) ** 2 + ((yy - H * 0.45) / (H * 0.75)) ** 2))
        L -= 22 * np.clip(((u - 0.5) ** 2 + (v - 0.5) ** 2) * 2.4 - 0.1, 0, 1)
    rgb = np.stack([L - 4, L, L + 6], -1)                # chladná šedá jako dnešní světlý vzhled
    if BACKDROP == "bridlice-vyvazena":                  # 15. 12. (Jakub: modrá převažuje): neutrální šedý střed,
        rgb = np.stack([L - 3, L - 1, L + 3], -1)        # zlatá vlevo stejně silná jako modrá vpravo
        gold = np.exp(-(((xx - W * 0.12) / (W * 0.25)) ** 2 + ((yy - H * 0.5) / (H * 0.75)) ** 2))[..., None]
        blue = np.exp(-(((xx - W * 0.88) / (W * 0.25)) ** 2 + ((yy - H * 0.5) / (H * 0.75)) ** 2))[..., None]
        if os.getenv("OVERLAY_BRIDLICE_ZLATA", "") == "b":   # 16. 12. (Jakub): zlatá vlevo jako u B (zlato-modrá tlumená)
            gold = np.exp(-(((xx - W * 0.1) / (W * 0.36)) ** 2 + ((yy - H * 0.3) / (H * 0.85)) ** 2))[..., None]
            rgb += gold * np.array([18, 18, 20], np.float32) - gold * np.array([24, 14, -14], np.float32) \
                + gold * np.array([24, 12, -20], np.float32)   # světlejší a širší jako u B, odstín B
        if os.getenv("OVERLAY_BRIDLICE_MODRA", "") == "c":   # 16. 12. (Jakub): modrá úplně vpravo jako u C
            edge = np.clip((u - 0.55) / 0.45, 0, 1)[..., None] ** 1.5
            rgb += gold * np.array([24, 14, -14], np.float32) + blue * np.array([-12, 0, 20], np.float32) \
                + edge * np.array([-10, -2, 12], np.float32)
        else:
            rgb += gold * np.array([24, 14, -14], np.float32) + blue * np.array([-12, 0, 20], np.float32)
    if BACKDROP in ("bridlice-3", "bridlice-4"):         # 16. 12. (Jakub: levá strana u C hezčí než u C2): základ C,
        rgb = np.stack([L - 12, L - 3, L + 12], -1)      # vpravo méně modré, ať nepřevažuje
        gold = np.exp(-(((xx - W * 0.12) / (W * 0.22)) ** 2 + ((yy - H * 0.5) / (H * 0.7)) ** 2))[..., None]
        blue = np.exp(-(((xx - W * 0.88) / (W * 0.22)) ** 2 + ((yy - H * 0.5) / (H * 0.7)) ** 2))[..., None]
        if BACKDROP == "bridlice-3":                     # C3: modrá vpravo poloviční, zlatá stejná jako u C
            rgb += gold * np.array([22, 12, -12], np.float32) + blue * np.array([-4, 1, 10], np.float32)
        else:                                            # C4: střed neutrálnější (modrý nádech jen po krajích)
            mid = np.exp(-(((xx - W * 0.5) / (W * 0.24)) ** 2))[..., None]
            rgb += mid * np.array([8, 2, -8], np.float32)
            rgb += gold * np.array([22, 12, -12], np.float32) + blue * np.array([-8, 2, 20], np.float32)
    if BACKDROP == "bridlice":                           # 15. 12. návrh: tmavší modrošedá břidlice, panely vystoupí
        rgb = np.stack([L - 12, L - 3, L + 12], -1)
        gold = np.exp(-(((xx - W * 0.12) / (W * 0.22)) ** 2 + ((yy - H * 0.5) / (H * 0.7)) ** 2))[..., None]
        blue = np.exp(-(((xx - W * 0.88) / (W * 0.22)) ** 2 + ((yy - H * 0.5) / (H * 0.7)) ** 2))[..., None]
        rgb += gold * np.array([22, 12, -12], np.float32) + blue * np.array([-8, 2, 20], np.float32)
    if BACKDROP == "barvy":                              # mlhavý nádech barev webu: růžová vlevo nahoře, tyrkysová vpravo dole
        pink = np.exp(-(((xx - W * 0.12) / (W * 0.33)) ** 2 + ((yy - H * 0.15) / (H * 0.6)) ** 2))[..., None]
        cyan = np.exp(-(((xx - W * 0.9) / (W * 0.33)) ** 2 + ((yy - H * 0.88) / (H * 0.6)) ** 2))[..., None]
        rgb += pink * np.array([22, -8, -2], np.float32) + cyan * np.array([-12, 10, 12], np.float32)
    if BACKDROP in ("zlatomodra", "reflektor"):          # 15. 12.: barvy hlaviček – zlatá od panelu dárců (vlevo),
        gold = np.exp(-(((xx - W * 0.1) / (W * 0.36)) ** 2 + ((yy - H * 0.3) / (H * 0.85)) ** 2))[..., None]
        blue = np.exp(-(((xx - W * 0.9) / (W * 0.36)) ** 2 + ((yy - H * 0.7) / (H * 0.85)) ** 2))[..., None]
        k_ = float(os.getenv("OVERLAY_BACKDROP_SAT", "1") or 1)   # 15. 12.: sytost barev (1 = dosavadní)
        kg = float(os.getenv("OVERLAY_BACKDROP_SAT_GOLD", "") or k_)  # zvlášť zlatá (vlevo) a modrá (vpravo)
        kb = float(os.getenv("OVERLAY_BACKDROP_SAT_BLUE", "") or k_)
        rgb += gold * np.array([24, 12, -20], np.float32) * kg + blue * np.array([-16, -2, 22], np.float32) * kb   # modrá vpravo
    if BACKDROP == "vzor":                               # jemné šikmé proužky (jako rýhovaný plech / papír)
        st = ((xx + yy) % 14 < 1.6).astype(np.float32)
        rgb += (st * 7)[..., None]
    rng = np.random.default_rng(7)                       # zrno proti pruhům v přechodu
    rgb += rng.normal(0, 1.6, rgb.shape[:2])[..., None]
    return Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), "RGB")


def metal_base(ass: "Ass"):
    """15. 12.: pozadí vzhledu „ocel“ – broušená ocel (vodorovné vlásečnice, svislé odlesky), panely jako desky
    z broušeného hliníku se zkosenou hranou a stínem. Titulky (hlavičky, jména, částky) jdou přes něj."""
    from PIL import Image, ImageDraw, ImageFilter, ImageChops
    geo = ass.geo
    W, H = geo.cw, geo.ch

    def brushed(w: int, h: int, base: int, amp: float, sheen: float):
        import numpy as np
        rng = np.random.default_rng(w * 7919 + h * 104729 + base)   # stejný šum v každém dílu vysílání

        def nz(sx: int):
            a = np.clip(rng.normal(128, 70, (h, sx)), 0, 255).astype(np.uint8)
            return Image.fromarray(a, "L").resize((w, h), Image.BICUBIC)
        n1 = nz(max(8, w // 90))                          # dlouhé vlásečnice
        n2 = nz(max(8, w // 14))                          # jemné škrábance
        n = ImageChops.add(n1, n2, scale=2.0)
        lut = [max(0, min(255, round(base + (v - 128) / 128 * amp))) for v in range(256)]
        L = n.point(lut)
        # odlesky kolmo na broušení: plynulé světlejší / tmavší svislé pásy
        import math
        band = Image.new("L", (w, 1))
        band.putdata([max(0, min(255, round(128 + sheen * (0.65 * math.sin(x / w * math.pi * 2.2 + 0.6)
                                                           + 0.35 * math.sin(x / w * math.pi * 5.1 + 1.9)))))
                      for x in range(w)])
        band = band.resize((w, h))
        L = ImageChops.add(L, band, scale=1.0, offset=-128)
        r = L.point(lambda v: max(0, v - 3))
        b = L.point(lambda v: min(255, v + 4))
        return Image.merge("RGB", (r, L, b))

    def wood(w: int, h: int, light: tuple, dark: tuple, period: float = 7.0, warp: float = 26.0, seed: int = 0,
             knots: int = 0):
        """Dřevo s letokruhy: vlnité vodorovné proužky (sinus deformovaný hladkým šumem) + jemná vlákna."""
        import numpy as np
        rng = np.random.default_rng(seed)

        def smooth(sx: int, sy: int):
            a = (rng.random((max(2, sy), max(2, sx))) * 255).astype(np.uint8)
            return np.asarray(Image.fromarray(a).resize((w, h), Image.BICUBIC), np.float32) / 255

        yy = np.arange(h, dtype=np.float32)[:, None]
        xx = np.arange(w, dtype=np.float32)[None, :]
        wp = smooth(w // 260 + 2, h // 60 + 2) * warp + smooth(w // 90 + 2, h // 30 + 2) * warp * 0.3
        for _ in range(knots):                            # suky: kolem bodu se letokruhy prohnou
            kx, ky, kr = rng.uniform(0.1, 0.9) * w, rng.uniform(0.1, 0.9) * h, rng.uniform(18, 40)
            wp += kr * 1.6 * np.exp(-(((xx - kx) / (kr * 3.2)) ** 2 + ((yy - ky) / kr) ** 2))
        ph = (yy + wp) / period
        t = 0.5 + 0.5 * np.sin(ph * 2 * np.pi + np.sin(ph * 0.37) * 2.2)
        t = t ** 2.2                                      # ostřejší tmavé letokruhy, široké světlé dřevo
        fib = smooth(w // 3 + 2, h // 1 + 2)              # vlákna (krátké vodorovné škrábnutí)
        t = np.clip(t * 0.75 + fib * 0.32 - 0.05, 0, 1)
        L, D = np.array(light, np.float32), np.array(dark, np.float32)
        img = L * (1 - t[..., None]) + D * t[..., None]
        return Image.fromarray(np.clip(img, 0, 255).astype(np.uint8), "RGB")

    def wall_planks():
        """Stěna z ořechových prken (vodorovná prkna se spárami, každé trochu jiné)."""
        img = Image.new("RGB", (W, H))
        ph = 136
        for i, y0 in enumerate(range(0, H, ph)):
            k = 1.0 + ((i * 37) % 7 - 3) * 0.025
            pl = wood(W, ph, tuple(round(c * k) for c in (128, 88, 56)), tuple(round(c * k) for c in (84, 54, 32)),
                      period=9.5, warp=40, seed=11 + i, knots=1)
            img.paste(pl, (0, y0))
            d = ImageDraw.Draw(img)
            d.line((0, y0, W, y0), fill=(46, 30, 18), width=2)
            d.line((0, y0 + 2, W, y0 + 2), fill=(150, 108, 72), width=1)
        return img

    def mat(kind: str, w: int, h: int):
        if WOOD:
            if kind == "bg":
                return wall_planks()
            if kind == "panel":                           # bledý javor
                return wood(w, h, (232, 220, 198), (215, 199, 170), period=14, warp=34, seed=3 if w < 500 else 4)
            if kind == "head_board":                      # medově mořené dřevo
                return wood(w, h, (236, 206, 140), (208, 168, 98), period=8, warp=20, seed=21)
            if kind == "head_panel":                      # šedomodře mořené dřevo
                return wood(w, h, (206, 216, 232), (174, 188, 210), period=8, warp=20, seed=22)
            return wood(w, h, (240, 232, 216), (218, 204, 180), period=10, warp=16, seed=31)   # cedulka (jasan)
        if kind == "bg":
            if (METAL_FLAT_BG or SKLOMAT) and os.getenv("OVERLAY_BACKDROP", "zlatomodra" if SKLOMAT else ""):     # 15. 12.: místo jednolité šedé přechod / vzor
                global BACKDROP
                BACKDROP = os.getenv("OVERLAY_BACKDROP", "zlatomodra").strip().lower()
                return backdrop_img(geo, METAL_BG + 4)
            return Image.new("RGB", (w, h), (METAL_BG - 3, METAL_BG, METAL_BG + 4)) if METAL_FLAT_BG \
                else brushed(w, h, METAL_BG, 9, 9)
        if kind == "panel":
            return brushed(w, h, METAL_PANEL, 12, 14)
        if kind.startswith("head"):
            hb = brushed(w, h, 226, 12, 16)
            tint = (255, 232, 168) if kind == "head_board" else (196, 216, 255)
            return Image.merge("RGB", [c.point(lambda v, t=t: round(v * t / 255)) for c, t in zip(hb.split(), tint)])
        return brushed(w, h, 206, 13, 18)

    RIM = (92, 62, 38, 255) if WOOD else (110, 116, 126, 255)          # obrys desek
    SHADE = (60, 38, 22) if WOOD else (40, 46, 56)                     # stín dole na cedulce
    base = mat("bg", W, H).convert("RGBA")
    S = 2                                                 # zaoblení a hrany vyhlazené (kresleno 2× větší)
    for box in (geo.board, geo.panel):
        if not box:
            continue
        x, y, w, h = box
        sh = Image.new("L", (W, H), 0)                    # stín pod deskou
        ImageDraw.Draw(sh).rounded_rectangle((x + 4, y + 10, x + w - 4, y + h + 8), 18, fill=70 if SKLOMAT else 120)
        sh = sh.filter(ImageFilter.GaussianBlur(14))
        base = Image.composite(Image.new("RGBA", (W, H), (0, 0, 0, 255)), base, sh)
        if SKLOMAT:                                       # matné sklo: rozmazané pozadí + bílý závoj
            under = base.crop((x, y, x + w, y + h)).filter(ImageFilter.GaussianBlur(18))
            veil = Image.new("RGBA", (w, h), (255, 255, 255, 0))
            g = Image.linear_gradient("L").resize((w, h))
            veil.putalpha(g.point(lambda v: round(178 - 30 * v / 255)))    # nahoře víc bílé, dole o kousek méně
            plate = Image.alpha_composite(under, veil)
            gl = Image.new("L", (w, h), 0)                # šikmý odlesk přes horní část
            ImageDraw.Draw(gl).polygon([(0, 0), (w * 0.55, 0), (w * 0.2, h * 0.42), (0, h * 0.42)], fill=26)
            plate = Image.composite(Image.new("RGBA", (w, h), (255, 255, 255, 255)), plate,
                                    gl.filter(ImageFilter.GaussianBlur(30)))
            hb = base.crop((x + 2, y + 2, x + w - 2, y + 2 + HEAD_H)).filter(ImageFilter.GaussianBlur(14))
            tg = (255, 228, 160) if box == geo.board else (190, 212, 255)
            hb = Image.alpha_composite(hb, Image.new("RGBA", hb.size, tg + (175,)))
        else:
            plate = mat("panel", w, h).convert("RGBA")
            # hlavička: pruh z eloxovaného (zbarveného) broušeného hliníku – dárci do zlata, komentáře do modra
            hb = mat("head_board" if box == geo.board else "head_panel", w - 4, HEAD_H).convert("RGBA")
        tint = (236, 206, 140) if WOOD and box == geo.board else (206, 216, 232) if WOOD else \
            (255, 232, 168) if box == geo.board else (196, 216, 255)
        hd = ImageDraw.Draw(hb)
        hd.line((0, HEAD_H - 2, w, HEAD_H - 2), fill=tuple(round(t * 0.62) for t in tint) + (255,), width=2)   # spodní hrana
        hd.line((10, 1, w - 14, 1), fill=(255, 255, 255, 170), width=1)                                       # lesk
        hm = Image.new("L", ((w - 4) * S, (HEAD_H + 20) * S), 0)
        ImageDraw.Draw(hm).rounded_rectangle((0, 0, (w - 4) * S - 1, (HEAD_H + 20) * S - 1), 14 * S, fill=255)
        hm = hm.resize((w - 4, HEAD_H + 20), Image.LANCZOS).crop((0, 0, w - 4, HEAD_H))
        plate.paste(hb, (2, 2), hm)
        # zkosená hrana: světlá nahoře, tmavší dole, tenký obrys
        ov = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        if SKLOMAT:                                       # skleněná hrana: světlá linka po obvodu, jemně tmavší vnějšek
            d.rounded_rectangle((0, 0, w * S - 1, h * S - 1), 16 * S, outline=(60, 66, 80, 70), width=S)
            d.rounded_rectangle((S, S, w * S - 1 - S, h * S - 1 - S), 15 * S, outline=(255, 255, 255, 220), width=2 * S)
        else:
            d.rounded_rectangle((0, 0, w * S - 1, h * S - 1), 16 * S, outline=RIM, width=2 * S)
            d.rounded_rectangle((2 * S, 2 * S, w * S - 1 - 2 * S, h * S - 1 - 2 * S), 14 * S, outline=(255, 255, 255, 150), width=S)
        ov = ov.resize((w, h), Image.LANCZOS)
        grad = Image.linear_gradient("L").resize((w, h))   # spodní část hrany do tmava
        bot = Image.new("RGBA", (w, h), (70, 76, 86, 0))
        bot.putalpha(grad.point(lambda v: round((25 if SKLOMAT else 70) * max(0.0, (v / 255 - 0.82) / 0.18))))
        plate = Image.alpha_composite(plate, bot)
        plate = Image.alpha_composite(plate, ov)
        m = Image.new("L", (w * S, h * S), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w * S - 1, h * S - 1), 16 * S, fill=255)
        base.paste(plate, (x, y), m.resize((w, h), Image.LANCZOS))
    sc = getattr(ass, "chrome", {}).get("score")
    if sc:                                                # „Aktuálně vybráno“: kovová cedulka z broušené oceli
        x, y, w, h = (round(v) for v in sc)
        sh = Image.new("L", (W, H), 0)
        ImageDraw.Draw(sh).rounded_rectangle((x + 2, y + 5, x + w - 2, y + h + 3), 14, fill=110)
        base = Image.composite(Image.new("RGBA", (W, H), (0, 0, 0, 255)), base, sh.filter(ImageFilter.GaussianBlur(5)))
        pl = mat("plate", w, h).convert("RGBA")
        vg = Image.linear_gradient("L").resize((w, h))   # leštěná: světlejší nahoře, tmavší dole
        top = Image.new("RGBA", (w, h), (255, 255, 255, 0))
        top.putalpha(vg.point(lambda v: round(60 * max(0.0, 1 - v / 255 / 0.45))))
        bot = Image.new("RGBA", (w, h), SHADE + (0,))
        bot.putalpha(vg.point(lambda v: round(55 * max(0.0, (v / 255 - 0.6) / 0.4))))
        pl = Image.alpha_composite(Image.alpha_composite(pl, top), bot)
        ov = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        d.rounded_rectangle((0, 0, w * S - 1, h * S - 1), 14 * S, outline=RIM, width=2 * S)   # obrys
        d.rounded_rectangle((2 * S, 2 * S, w * S - 1 - 2 * S, h * S - 1 - 2 * S), 12 * S,
                            outline=(255, 255, 255, 190), width=S)                                         # zkosení
        pl = Image.alpha_composite(pl, ov.resize((w, h), Image.LANCZOS))
        m = Image.new("L", (w * S, h * S), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w * S - 1, h * S - 1), 14 * S, fill=255)
        base.paste(pl, (x, y), m.resize((w, h), Image.LANCZOS))
    return base.convert("RGB")


def galerie_base(ass: "Ass"):
    """14. 12.: pozadí vzhledu GALERIE – stěna se světlem za streamem a jemným zrnem, panely jako matné desky
    se stínem, hlavičky s nadpisy (písmo webu Unbounded), oddíl „Celkově – top 3“, patička a zapuštěné okénko
    „Aktuálně vybráno“. Kreslí se jednou; titulky (jména, částky) pak jdou přes něj."""
    from PIL import Image, ImageDraw, ImageFilter, ImageChops, ImageOps
    geo = ass.geo
    W, H = geo.cw, geo.ch
    spot_c, wall_c, corner_c = GAL_WALL
    wall = Image.new("RGB", (W, H), wall_c)
    g = Image.radial_gradient("L")                        # 256×256: střed 0 → okraj 255
    cx = (geo.col[0] + geo.col[1]) // 2
    sw, sh_ = 1650, 1500                                  # světlo za streamem (trochu shora)
    m = Image.new("L", (W, H), 0)
    m.paste(ImageOps.invert(g).resize((sw, sh_), Image.BICUBIC), (cx - sw // 2, 470 - sh_ // 2))
    m = m.point(lambda v: round(255 * (v / 255) ** 1.35))
    wall = Image.composite(Image.new("RGB", (W, H), spot_c), wall, m)
    vg = g.resize((round(W * 1.5), round(H * 1.6)), Image.BICUBIC).crop(
        (round(W * 0.25), round(H * 0.3), round(W * 0.25) + W, round(H * 0.3) + H))
    vg = vg.point(lambda v: round(255 * max(0.0, (v / 255 - 0.5) / 0.5) ** 1.6))
    wall = Image.composite(Image.new("RGB", (W, H), corner_c), wall, vg)
    lamp = Image.new("L", (W, H), 0)                     # „bodovky“ nad panely: jemně světlejší stěna nad nimi
    for box in (geo.board, geo.panel):
        if box:
            bx, _, bw, _ = box
            lw, lh = round(bw * 1.9), 520
            lamp.paste(ImageOps.invert(g).resize((lw, lh), Image.BICUBIC), (bx + bw // 2 - lw // 2, -lh // 2 + 20))
    lamp = lamp.point(lambda v: round(150 * (v / 255) ** 1.6))
    wall = Image.composite(Image.new("RGB", (W, H), tuple(min(255, c + 26) for c in wall_c)), wall, lamp)
    base = wall.convert("RGBA")
    S = 2

    def rr_mask(w: int, h: int, r: float, top_only: bool = False):
        mk = Image.new("L", (w * S, (h + (r if top_only else 0)) * S), 0)
        ImageDraw.Draw(mk).rounded_rectangle((0, 0, w * S - 1, mk.height - 1), radius=r * S, fill=255)
        mk = mk.crop((0, 0, w * S, h * S)) if top_only else mk
        return mk.resize((w, h), Image.LANCZOS)

    def vgrad(w: int, h: int, top: tuple, bot: tuple):
        return _stops_grad(w, h, [(0.0, top), (1.0, bot)])

    def shadow(box, r, dy, blur, alpha):
        x, y, w, h = box
        layer = Image.new("L", (W, H), 0)
        ImageDraw.Draw(layer).rounded_rectangle((x, y + dy, x + w, y + h + dy), radius=r, fill=alpha)
        base.paste((0, 0, 0, 255), (0, 0), layer.filter(ImageFilter.GaussianBlur(blur)))

    for box, title, key in ass.chrome.get("panels", []):
        x, y, w, h = box
        rad = 16 if not title else 20                    # původní hlavička (titulky) má zaoblení 16
        shadow(box, rad, 16, 30, 120)                    # měkký stín na stěně
        shadow(box, rad, 2, 3, 120)                      # těsný stín u hrany
        base.paste(vgrad(w, h, *GAL_FACE), (x, y), rr_mask(w, h, rad))
        if not title:                                    # hlavičku kreslí titulky (původní vzhled)
            ol = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))
            ImageDraw.Draw(ol).rounded_rectangle((0, 0, w * S - 1, h * S - 1), radius=rad * S, outline=(0, 0, 0, 90),
                                                 width=S)
            base.alpha_composite(ol.resize((w, h), Image.LANCZOS), (x, y))
            continue
        base.paste(vgrad(w, HEAD_H, *GAL_TONE["head"]), (x, y), rr_mask(w, HEAD_H, 20, top_only=True))
        d = ImageDraw.Draw(base)
        d.rectangle((x, y + HEAD_H - 1, x + w - 1, y + HEAD_H), fill=GAL_ACCENT[key] + (255,))   # barevná linka
        d.line((x, y + HEAD_H + 1, x + w - 1, y + HEAD_H + 1), fill=(0, 0, 0, 70), width=1)
        ol = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))    # tenký obrys a světlá horní hrana
        do = ImageDraw.Draw(ol)
        do.rounded_rectangle((0, 0, w * S - 1, h * S - 1), radius=20 * S, outline=(0, 0, 0, 90), width=S)
        do.line((22 * S, S, (w - 22) * S, S), fill=(255, 255, 255, 46), width=S)
        base.alpha_composite(ol.resize((w, h), Image.LANCZOS), (x, y))
        f = _font_px("Inter-Bold.otf", 25)                # 14. 12. (Jakub): obyčejnější písmo místo Unbounded
        tx_, ty_ = x + 24, y + 2 + HEAD_H // 2 + 1
        glow = Image.new("L", (W, H), 0)                 # 14. 12.: nadpis „prosvícený“ – měkká záře pod písmem
        ImageDraw.Draw(glow).text((tx_, ty_), title, font=f, fill=255, anchor="lm")
        base.paste(GAL_INK[key] + (255,), (0, 0), glow.filter(ImageFilter.GaussianBlur(7)).point(lambda v: v * 110 // 255))
        ImageDraw.Draw(base).text((tx_, ty_), title, font=f, fill=GAL_INK[key] + (255,), anchor="lm")

    d = ImageDraw.Draw(base)
    sec_y = ass.chrome.get("sec_y")
    if sec_y is not None and geo.board:                  # oddíl „Celkově – top 3“ a patička s adresou webu
        x, y, w, h = geo.board
        d.line((x + 22, sec_y, x + w - 22, sec_y), fill=(0, 0, 0, 70), width=1)
        d.line((x + 22, sec_y + 1, x + w - 22, sec_y + 1), fill=(255, 255, 255, 26), width=1)
        d.text((x + 24, sec_y + 27), "Celkově – top 3", font=_font_px("Inter-Bold.otf", 19), fill=GAL_INK["board"] + (255,),
               anchor="lm")
        if SINCE:
            d.text((x + w - 24, sec_y + 28), f"od {SINCE}", font=_font_px("Inter-Regular.otf", 15),
                   fill=(160, 164, 171, 255), anchor="rm")
        site = ass.chrome.get("site")
        if site:
            d.line((x + 40, y + h - 40, x + w - 40, y + h - 40), fill=(255, 255, 255, 22), width=1)
            d.text((x + w // 2, y + h - 20), site, font=_font_px("Inter-SemiBold.otf", 16), fill=(152, 156, 164, 255),
                   anchor="mm")
    card = ass.chrome.get("score")
    if card:                                             # „Aktuálně vybráno“: zapuštěné okénko v desce
        cxp, cyp, cw, ch = card
        cw, ch = round(cw), round(ch)
        base.paste(vgrad(cw, ch, *GAL_TONE["well"]), (round(cxp), round(cyp)), rr_mask(cw, ch, 16))
        inner = Image.new("L", (cw, ch), 0)              # vnitřní stín nahoře (okénko je zapuštěné)
        ImageDraw.Draw(inner).rounded_rectangle((-6, -2, cw + 5, ch + 10), radius=18, outline=255, width=8)
        inner = ImageChops.multiply(inner.filter(ImageFilter.GaussianBlur(4)), rr_mask(cw, ch, 16))
        base.paste((0, 0, 0, 255), (round(cxp), round(cyp)), inner.point(lambda v: v * 150 // 255))
    noise = Image.effect_noise((W, H), 7).point(lambda v: 128 + round((v - 128) * GAL_NOISE))   # zrno proti pruhům
    out = ImageChops.add(base.convert("RGB"), Image.merge("RGB", (noise, noise, noise)), 1.0, -128)
    return out


def draw_panel(ass: Ass, box: tuple[int, int, int, int], title: str, until: float) -> None:
    """Panel s rámečkem a hlavičkou (jako karta na webu)."""
    px, py, pw, ph = box
    if GALERIE:                                          # 14. 12.: panel kreslí Pillow do pozadí (galerie_base)
        ass.chrome.setdefault("panels", []).append((box, "" if GAL_HEAD_ORIG else title,
                                                    "board" if box == ass.geo.board else "panel"))
        if not GAL_HEAD_ORIG:
            return
    if PANEL_3D and STYLED and not GLASS and not GALERIE and not MATERIAL:   # 3D: stín a spodní hrana pod panelem (vnitřek stejný)
        # 10. 12.: stín i hrana jsou velké jako celý panel a ffmpeg je do každého snímku míchá celé (i pod panelem,
        # kde nejsou vidět) – render byl o ~30 % pomalejší. Proto je kreslíme jen v pásech kolem panelu (\clip):
        # vypadá to stejně, míchá se jen okraj. M = dosah rozmazání stínu, R = zaoblení rohů panelu.
        M, R = 60, 16
        for c in ((px - M, py - M, px + pw + M, py + R),            # nahoře (+ horní rohy)
                  (px - M, py + R, px + R, py + ph - R),            # vlevo
                  (px + pw - R, py + R, px + pw + M, py + ph - R),  # vpravo
                  (px - M, py + ph - R, px + pw + M, py + ph + M)):  # dole (+ spodní rohy)
            ass.shape(0, until, px + 6, py + 16, rrect(pw - 12, ph - 6, 16), PANEL_SHADOW, "&H98&", layer=0,
                      extra=rf"\blur18\clip({c[0]},{c[1]},{c[2]},{c[3]})")
        ass.shape(0, until, px, py + 3, rrect(pw, ph, 16), PANEL_EDGE, layer=0,   # 10. 12.: užší hrana (dřív 6 px)
                  extra=rf"\clip({px},{py + ph - R},{px + pw},{py + ph + 3})")
    if GALERIE or MATERIAL:                              # deska je v pozadí, tady jen původní hlavička
        pass
    elif GLASS:                                          # sklo: průsvitná výplň + světlý okraj (jen obrys)
        ass.shape(0, until, px, py, rrect(pw, ph, 16), P_FILL, GLASS_A, layer=0)
        ass.shape(0, until, px, py, rrect(pw, ph, 16), "&HFFFFFF&", "&HFF&", layer=0,
                  extra=r"\bord1.5\3c&HFFFFFF&\3a" + ("&H20&" if _L else "&HB0&"))
    else:
        ass.shape(0, until, px, py, rrect(pw, ph, 16), P_BORDER, layer=0)
        ass.shape(0, until, px + 2, py + 2, rrect(pw - 4, ph - 4, 14), P_FILL, layer=0)
    hc = HEAD_COLORS["board" if box == ass.geo.board else "panel"] if STYLED else None
    t_col, line_col, line_h = P_MUTED, P_LINE, 2
    if TIKTOK or WEBLOOK:
        tt_header(ass, until, px, py, pw, "board" if box == ass.geo.board else "panel", title)
        return
    if hc and HEAD_TINT == "pastel" and HEAD_3D:        # decentně 3D hlavička
        if not MATERIAL:                                 # ocel / dřevo: hlavička je v pozadí
            head_3d(ass, 0, until, px + 2, py + 2, pw - 4, HEAD_H, "board" if box == ass.geo.board else "panel", True)
        t_col, line_col = hc["title"], None
    elif hc and HEAD_TINT == "pastel":                   # podbarvená hlavička (zaoblená jen nahoře)
        ass.shape(0, until, px + 2, py + 2, rrect(pw - 4, 40, 14), hc["fill"], layer=0)
        ass.shape(0, until, px + 2, py + 22, rect(pw - 4, HEAD_H - 20), hc["fill"], layer=0)
        t_col, line_col = hc["title"], hc["soft"]
    elif hc and HEAD_TINT == "line":                     # bílá hlavička, barevný nadpis a linka pod ní
        t_col, line_col, line_h = hc["title"], hc["strong"], 3
    emb = r"\shad1\4c&HFFFFFF&\4a&H30&" if line_col is None and TH["emboss"] else ""   # 3D: jemný světlý „ražený“ okraj písma
    ass.add(0, until, "Text", rf"{{\an4\pos({px + 24},{py + 2 + HEAD_H // 2})\b1\fs{HEAD_FS}\c{t_col}{emb}}}{title}", 2)
    if line_col is not None:
        ass.shape(0, until, px + 2, py + 2 + HEAD_H, rect(pw - 4, line_h), line_col, layer=1)


def gold_line(ass: Ass, t0: float, t1: float, x: float, y: float, w: float, h: float, layer: int = 1) -> None:
    """Zlatá linka jako pod hlavičkou webu: linear-gradient(90deg, transparent, #c9a227 18 %, #f2c230 50 %,
    #c9a227 82 %, transparent). 15. 12.: plynule – úseky po 2 px na celé pixely (dřív 24 úseků se skokem barvy)."""
    c0, c1 = (201, 162, 39), (242, 194, 48)
    x0, x1 = round(x), round(x + w)
    for xa in range(x0, x1, 2):
        k = (xa + 1 - x) / w
        d = min(k, 1 - k)                                # 0 na kraji, 0,5 uprostřed
        a_ = min(1.0, d / 0.18)
        col = _mix(c0, c1, max(0.0, (d - 0.18) / 0.32))
        ass.shape(t0, t1, xa, y, rect(min(2, x1 - xa), h), _ass_col(col), "&H%02X&" % round(255 * (1 - a_)), layer=layer)


def tt_header(ass: Ass, until: float, px: int, py: int, pw: int, key: str, title: str) -> None:
    """Hlavička panelu ve vzhledu tiktok (OVERLAY_TT_HEAD)."""
    red, cyan = "&H552CFE&", "&HEEF425&"
    acc = red if key == "board" else cyan
    x, y, w, h = px + 2, py + 2, pw - 4, HEAD_H
    tx, ty = px + 24, py + 2 + HEAD_H // 2
    if WEBLOOK:                                          # jako hlavička webu: Unbounded, zlatá linka s přechodem
        ass.add(0, until, "Text", rf"{{\an4\pos({tx},{ty + 1})\fnUnbounded\b1\fs{round(HEAD_FS * 1.35)}\c&HFFFFFF&}}{title.upper()}", 2)
        gold_line(ass, 0, until, x, y + h - 1, w, 4)
        return
    if TT_HEAD in ("tonovane", "plne"):                  # podbarvená hlavička (zaoblená nahoře, rovně dole)
        fill = HEAD_COLORS[key]["fill"]
        ass.shape(0, until, x, y, rrect(w, h + 20, 14), fill, layer=0, extra=rf"\clip({x},{y},{x + w},{y + h})")
        ass.add(0, until, "Text", rf"{{\an4\pos({tx},{ty})\b1\fs{HEAD_FS}\c{HEAD_COLORS[key]['title']}}}{title}", 2)
        if TT_HEAD == "tonovane":
            ass.shape(0, until, x, y + h, rect(w, 2), acc, layer=1)
        return
    if TT_HEAD == "duo":                                 # nadpis jako logo TikToku: tyrkysový a červený „stín“
        ass.add(0, until, "Text", rf"{{\an4\pos({tx - 2},{ty - 1})\b1\fs{HEAD_FS}\c{cyan}}}{title}", 2)
        ass.add(0, until, "Text", rf"{{\an4\pos({tx + 2},{ty + 1})\b1\fs{HEAD_FS}\c{red}}}{title}", 2)
        ass.add(0, until, "Text", rf"{{\an4\pos({tx},{ty})\b1\fs{HEAD_FS}\c&HFFFFFF&}}{title}", 3)
        n = 24                                           # linka s přechodem červená → tyrkysová
        r0, r1 = (254, 44, 85), (37, 244, 238)
        for i in range(n):
            xa = x + w * i / n
            ass.shape(0, until, xa, y + h, rect(w / n + 1, 3), _ass_col(_mix(r0, r1, i / (n - 1))), layer=1)
        return
    ass.add(0, until, "Text", rf"{{\an4\pos({tx},{ty})\b1\fs{HEAD_FS}\c&HFFFFFF&}}{title}", 2)   # linka
    ass.shape(0, until, x, y + h, rect(w, 3), acc, layer=1)


def board_rows(ass: Ass, start: float, end: float, order: list[dict], y0: int, row_h: int, who_now: str,
               titles: bool) -> None:
    """Řádky žebříčku: pořadí (medaile), avatar s iniciálou, jméno (u top 3 celkově titul), mince vpravo."""
    px, _, pw, _ = ass.geo.board
    av, fs_name, fs_cnt = 44, 26, 26
    for rank, d in enumerate(order, 1):
        y = y0 + (rank - 1) * row_h
        cy = y + row_h // 2
        if d["key"] == who_now:                         # právě daroval: řádek krátce zvýrazněný
            ass.shape(start, min(end, start + 2.5), px + 10, y + 3, rrect(pw - 20, row_h - 6, 12),
                      "&HFFFFFF&" if (GALERIE or TIKTOK or WEBLOOK) else ("&H6CC8F2&" if METAL and METAL_HL == "zlata" else "&H5A3DFF&"),
                      "&HD8&" if WEBLOOK else ("&HD2&" if (GALERIE or TIKTOK) else ("&H90&" if METAL and METAL_HL == "zlata" else "&HB0&")), layer=1,
                      extra=r"\fad(150,600)")
        medal = MEDALS.get(rank)
        if GALERIE and rank == 1:                       # 14. 12.: 1. místo na světlejším podkladu (šedá, ne do hněda)
            ass.shape(start, end, px + 10, y + 4, rrect(pw - 20, row_h - 8, 14), "&HFFFFFF&", "&HF0&", layer=1)
        if GALERIE and medal and ass.pics:              # kovová medaile s vyrytým číslem (obrázek)
            ass.pics.image(start, end, px + 38 - 17, cy - 17, ("medal", rank, 34), lambda r=rank: medal_img(r, 34), z=1)
        elif GALERIE:
            ass.add(start, end, "Text", rf"{{\an5\pos({px + 38},{cy})\fnInter\b600\fs24\c{P_MUTED}}}{rank}", 3)
        else:
            ass.add(start, end, "Text", rf"{{\an5\pos({px + 38},{cy})\b1\fs28"
                                        rf"\c{medal_text(rank)}}}{rank}", 3)
        ax = px + 62
        col = AVATAR_COLORS[sum(map(ord, d["key"])) % len(AVATAR_COLORS)]
        ring = MEDAL_RING.get(rank) if GALERIE else None
        if ring:                                        # kroužek v barvě medaile
            ass.shape(start, end, ax - 3, cy - av // 2 - 3, rrect(av + 6, av + 6, (av + 6) / 2), _ass_col(ring), layer=2)
        ass.shape(start, end, ax, cy - av // 2, rrect(av, av, av / 2), col, layer=2)
        ass.add(start, end, "Text", rf"{{\an5\pos({ax + av // 2},{cy})\b1\fs22}}{initial(d['who'])}", 3)
        photo = ass.avatars.get(d["key"])
        if photo is not None and ass.pics:              # fotka přes kolečko s iniciálou (vrstva PNG nad titulky)
            ass.pics.avatar(start, end, ax, cy - av // 2, d["key"], photo, av)
        if rank == 1 and ass.xmas and ass.pics:         # 9. 12.: čepice Santy na vítězi (jako pódium na webu)
            ass.pics.image(start, end, ax + av / 2 - xmas.HAT_DX * av, cy - av / 2 - xmas.HAT_DY * av, ("hat", av),
                           lambda: xmas.santa_hat(av), z=2)
        cnt, czk_txt = num(d["coins"]), kc(d["coins"])
        cnt_w = max(text_w(cnt, fs_cnt, True), text_w(czk_txt, 17))
        ass.add(start, end, "Text", rf"{{\an6\pos({px + pw - 22},{cy - 9})\b1\fs{fs_cnt}\c{P_GOLD}}}{cnt}", 3)
        kc_fn = r"\fnInter" if GALERIE else ""
        ass.add(start, end, "Text", rf"{{\an6\pos({px + pw - 22},{cy + 15}){kc_fn}"
                                    rf"\fs17\c{P_MUTED}}}{czk_txt}", 3)
        nx = ax + av + 12
        name_w = px + pw - 22 - cnt_w - 14 - nx
        name = d["who"]
        if GALERIE:                                     # 14. 12.: jména Interem (změřeným, ne odhadem Arialu)
            while len(name) > 2 and inter_w(name, fs_name, "Inter-SemiBold.otf") > name_w:
                name = name[:-2].rstrip() + "…"
            nf = rf"\fnInter\b600\fs{fs_name}"
        else:
            while len(name) > 2 and text_w(name, fs_name, True) > name_w:
                name = name[:-2].rstrip() + "…"
            nf = rf"\b1\fs{fs_name}"
        if titles and medal and GALERIE and ass.pics:   # rytá plaketka s titulem nad jménem
            ttl = TITLES[rank]
            ass.pics.image(start, end, nx, cy - 31, ("plate", rank, ttl), lambda r=rank, t=ttl: plate_img(r, t, 22), z=1)
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy + 13}){nf}\c{P_TEXT}}}{name}", 3)
        elif GALERIE:
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy}){nf}\c{P_TEXT}}}{name}", 3)
        elif titles and medal:                          # titul (RICO / PONGO / CHARLEY) nad jménem
            ttl = TITLES[rank]
            tw = text_w(ttl, 16, True) + 14
            ass.shape(start, end, nx, cy - 30, rrect(tw, 22, 6), medal[0], layer=2)
            ass.add(start, end, "Text", rf"{{\an5\pos({round(nx + tw / 2)},{cy - 19})\b1\fs16\c{medal[1]}}}{ttl}", 3)
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy + 12})\b1\fs{fs_name}\c{P_TEXT}}}{name}", 3)
        else:
            ass.add(start, end, "Text", rf"{{\an4\pos({nx},{cy})\b1\fs{fs_name}\c{P_TEXT}}}{name}", 3)


def build_board(ass: Ass, gifts: list[dict], vt, video_end: float, alltime: list[dict] | None = None) -> None:
    """Vlevo průběžný žebříček dárců tohoto vysílání; pod ním (když jsou data z databáze) celkové top 3
    s tituly RICO / PONGO / CHARLEY = stav před vysíláním + dary z videa. Po každém dokončeném daru se přepočítá."""
    px, py, pw, ph = ass.geo.board
    forever = video_end + 60
    draw_panel(ass, ass.geo.board, "Top dárci vysílání", forever)
    top = py + 76 - HEAD_D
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
        ass.board_lines.append(sec_y)
        if GALERIE:
            ass.chrome["sec_y"] = sec_y
        hc = HEAD_COLORS["board"] if STYLED and HEAD_TINT != "off" else None
        sub = "none" if GALERIE else (SUBHEAD if hc else "classic")
        since_col, since_y, since_an = P_FAINT, sec_y + 31, 6
        if sub == "lines":                               # 10. 12.: bez podbarvení – jen zlatý text a dvě jemné zlaté čáry
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 3), hc["soft"], layer=1)              # čáry 3 px
            ass.shape(0, forever, px + 2, sec_y + 47, rect(pw - 4, 3), hc["soft"], layer=1)
            ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{sec_y + 26})\b1\fs24\c{hc['title']}}}Celkově – top 3", 1)
            since_col, since_y = hc["title"], sec_y + 27
        elif sub == "band" and HEAD_3D:                  # pruh decentně 3D jako hlavička
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 2), hc["soft"], layer=1)
            head_3d(ass, 0, forever, px + 2, sec_y + 2, pw - 4, 46, "board", False, layer=1)
            ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{sec_y + 26})\b1\fs24\c{hc['title']}"
                                        rf"\shad1\4c&HFFFFFF&\4a&H30&}}Celkově – top 3", 3)
            since_col, since_y = hc["title"], sec_y + 27
        elif sub == "band":                              # pruh jako hlavička, jen nižší
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 50), hc["fill"], layer=1)
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 2), hc["soft"], layer=1)
            ass.shape(0, forever, px + 2, sec_y + 48, rect(pw - 4, 2), hc["soft"], layer=1)
            ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{sec_y + 26})\b1\fs24\c{hc['title']}}}Celkově – top 3", 1)
            since_col, since_y = hc["title"], sec_y + 27
        elif sub == "pill":                              # zlatý štítek
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 2), hc["soft"], layer=1)
            lab = "CELKOVĚ – TOP 3"
            lw = text_w(lab, 19, True) + 26
            ass.shape(0, forever, px + 18, sec_y + 15, rrect(lw, 32, 16), hc["soft"], layer=1)
            ass.shape(0, forever, px + 18, sec_y + 13, rrect(lw, 32, 16), hc["fill"], layer=1)
            ass.add(0, forever, "Text", rf"{{\an5\pos({round(px + 18 + lw / 2)},{sec_y + 29})\b1\fs19\c{hc['title']}}}{lab}", 1)
        elif sub == "divider":                           # čára – nápis – čára, datum pod ním
            lab = "Celkově – top 3"
            lw = text_w(lab, 24, True)
            cx_ = px + pw // 2
            ass.shape(0, forever, px + 20, sec_y + 22, rect(cx_ - lw / 2 - 14 - px - 20, 2), hc["soft"], layer=1)
            ass.shape(0, forever, cx_ + lw / 2 + 14, sec_y + 22, rect(px + pw - 20 - (cx_ + lw / 2 + 14), 2), hc["soft"], layer=1)
            ass.add(0, forever, "Text", rf"{{\an5\pos({cx_},{sec_y + 22})\b1\fs24\c{hc['title']}}}{lab}", 1)
            since_y, since_an = sec_y + 45, 5
        elif sub == "none":                              # GALERIE: oddíl, patička i datum jsou v pozadí
            pass
        else:
            ass.shape(0, forever, px + 2, sec_y, rect(pw - 4, 2), P_LINE, layer=1)
            ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{sec_y + 30})\b1\fs24\c{P_MUTED}}}Celkově – top 3", 1)
        site = clean(WATERMARK, 60)
        if GALERIE:
            ass.chrome["site"] = site
        elif site and FOOTER in ("line", "strip") and hc:  # patička: adresa uprostřed, oddělená od top 3
            fh = 36
            if FOOTER == "strip":                       # podbarvený pruh se zaoblenými spodními rohy
                ass.shape(0, forever, px + 2, py + ph - fh - 2, rrect(pw - 4, fh, 14), hc["fill"], layer=1)
                ass.shape(0, forever, px + 2, py + ph - fh - 2, rect(pw - 4, 16), hc["fill"], layer=1)
            ass.shape(0, forever, px + (2 if FOOTER == "strip" else 24), py + ph - fh - 2,
                      rect(pw - (4 if FOOTER == "strip" else 48), 2), hc["soft"], layer=1)
            ass.add(0, forever, "Text", rf"{{\an5\pos({px + pw // 2},{py + ph - fh // 2 - 1})\b1\fs19"
                                        rf"\c{hc['title'] if FOOTER == 'strip' else P_FAINT}}}{site}", 1)
        elif site:                                      # adresa webu úplně dole v panelu pod top 3
            ass.add(0, forever, "Text", rf"{{\an4\pos({px + 24},{py + ph - 22})\b1\fs19\c{P_FAINT}}}{site}", 1)
        if SINCE and not GALERIE:                       # nenápadně: odkdy se dary počítají
            sx = px + pw // 2 if since_an == 5 else px + pw - 22
            ass.add(0, forever, "Text", rf"{{\an{since_an}\pos({sx},{since_y})\fs{16 if since_an == 5 else 19}"
                                        rf"\c{since_col}}}od {SINCE}", 1)
    totals: dict[str, dict] = {}
    states: list[tuple[float, list[dict], list[dict], str]] = []   # (čas, vysílání, celkově, kdo právě daroval)

    def overall() -> list[dict]:
        merged = {k: dict(v) for k, v in before.items()}
        for k, d in totals.items():
            m = merged.setdefault(k, {"key": k, "who": d["who"], "coins": 0, "first": d["first"]})
            m["coins"] += d["coins"]
            m["who"] = d["who"]
        return sorted(merged.values(), key=lambda d: (-d["coins"], d["first"]))[:3]

    prev_best = overall() if before else []
    ass.title_steps = []                                # [(čas, [klíče top 3])] → štítek u komentářů
    ass.alltime_ids = {str(r.get("unique_id") or ""): str(r.get("user_id") or "") for r in alltime or []
                       if r.get("unique_id") and r.get("user_id")}
    ass.alltime_rank = {str(r.get("user_id")): i for i, r in enumerate(
        sorted((r for r in alltime or [] if int(r.get("diamonds") or 0) > 0), key=lambda r: -int(r["diamonds"])), 1)}
    if before:
        states.append((float("-inf"), [], prev_best, ""))
        ass.title_steps.append((float("-inf"), [b["key"] for b in prev_best]))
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
        best = overall() if before else []
        if before:                                      # dárce se posunul na RICO / PONGO / CHARLEY → oznámení
            was = next((i for i, b in enumerate(prev_best, 1) if b["key"] == key), 99)
            now = next((i for i, b in enumerate(best, 1) if b["key"] == key), 99)
            if now < was and now <= 3:
                prev = prev_best[now - 1]["who"] if len(prev_best) >= now and prev_best[now - 1]["key"] != key else ""
                ass.moments.append({"kind": "title", "t": vt(e["t"]), "uid": key, "who": d["who"], "rank": now,
                                    "coins": best[now - 1]["coins"], "prio": 3 if now == 1 else 2, "prev": prev})
            prev_best = best
            ass.title_steps.append((e["t"], [b["key"] for b in best]))
        states.append((e["t"], [dict(d) for d in order], best, key))
    ass.totals_final = {k: dict(v) for k, v in totals.items()}
    first_gift = next((vt(s[0]) for s in states if s[1]), forever)
    if not PLAIN:
        ass.add(0, first_gift, "Text", rf"{{\an5\pos({px + pw // 2},{top + live_n * live_h // 2})\fs26\c{P_FAINT}}}"
                                       "Zatím žádné dary", 1)
    for i, (t, order, best, who_now) in enumerate(states):
        start = vt(t) if t != float("-inf") else -1.0
        end = vt(states[i + 1][0]) if i + 1 < len(states) else vt(video_end)
        if end - start < 0.02:
            continue
        board_rows(ass, start, end, order, top, live_h, who_now, titles=False)
        if best:
            board_rows(ass, start, end, best, sec_y + 58, TOP3_ROW_H, who_now, titles=True)




FRAME_STYLE = os.getenv("OVERLAY_FRAME_STYLE", "linka").strip().lower()


def build_video_frame(ass: Ass, end: float) -> None:
    """15. 12. (Jakub): decentní 3D rámeček kolem okna vysílání – horní a levá strana světlejší, spodní a pravá
    tmavší, rohy zkosené, tmavá linka u obrazu, stín na pozadí. Kreslí se jen vně obrazu (nic z videa nezakryje);
    při duelu / co-hostu (výřez s okny) se přesune s obrazem (geo.spans).
    OVERLAY_FRAME_STYLE: stin (bez lemu, jen stín a hrany jako panely), kov (broušený hliník), zlatomodry (elox: vlevo zlatý jako dárci → vpravo modrý jako
    komentáře), zlaty (leštěné zlato), linka (hliník + uvnitř zlato-modrá linka)."""
    b = 7                                                # šířka lemu
    metal = (METAL_PANEL - 3, METAL_PANEL, METAL_PANEL + 4) if METAL else (226, 229, 234)
    GOLD_, BLUE_ = (236, 200, 112), (128, 166, 232)

    def base_at(u: float) -> tuple:                      # barva lemu v místě u (0 = vlevo, 1 = vpravo)
        if FRAME_STYLE == "zlatomodry":
            k = min(1.0, max(0.0, (u - 0.15) / 0.7))
            return _mix(GOLD_, BLUE_, k * k * (3 - 2 * k))
        if FRAME_STYLE == "zlaty":
            return (214, 172, 74)
        return metal

    def lt(c): return _mix(c, (255, 255, 255), 0.42)
    def md(c): return _mix(lt(c), c, 0.5)
    def dk(c): return _mix(c, (50, 44, 40) if FRAME_STYLE == "zlaty" else (60, 66, 78), 0.38)
    def rt(c): return _mix(c, dk(c), 0.6)

    for s, e, (x, y, w, h) in ass.geo.spans(end):
        if e - s < 0.05:
            continue
        x0, y0, x1, y1 = x - b, y - b, x + w + b, y + h + b
        W_ = x1 - x0
        ic = rf"\iclip({x},{y},{x + w},{y + h})"
        if FRAME_STYLE == "stin":                        # bez lemu: jen stín a hrany jako boční panely
            ass.shape(s, e, x + 3, y + 12, rect(w - 6, h - 2), "&H382E28&", "&H58&", layer=0,
                      extra=r"\blur14" + ic)            # stín pod videem (jako pod panely)
            ass.shape(s, e, x - 1, y - 1, rect(w + 2, h + 2), "&H7E746E&", "&H30&", layer=0, extra=ic)   # obrys
            ass.shape(s, e, x, y, rect(w, 2), "&HFFFFFF&", "&H90&", layer=0)          # světlá horní hrana
            ass.shape(s, e, x, y + 2, rect(2, h - 4), "&HFFFFFF&", "&HC0&", layer=0)  # vlevo jemně
            ass.shape(s, e, x, y + h - 2, rect(w, 2), "&H382E28&", "&H90&", layer=0)  # tmavší spodní hrana
            ass.shape(s, e, x + w - 2, y + 2, rect(2, h - 4), "&H382E28&", "&HB0&", layer=0)
            continue
        ass.shape(s, e, x0 + 2, y0 + 10, rect(W_ - 4, y1 - y0), "&H000000&", "&H80&", layer=0,
                  extra=r"\blur18" + ic)                 # stín na pozadí
        rim = "&H1E4F7A&" if FRAME_STYLE == "zlaty" else "&H7E746E&"
        ass.shape(s, e, x0 - 1, y0 - 1, rect(W_ + 2, y1 - y0 + 2), rim, layer=0, extra=ic)   # obrys
        n = 48 if FRAME_STYLE == "zlatomodry" else 1     # přechod po šířce: horní a spodní lišta po plátcích
        for i in range(n):
            xa, xb = x0 + round(W_ * i / n), x0 + round(W_ * (i + 1) / n)
            c = base_at((i + 0.5) / n)
            ass.shape(s, e, xa, y0, rect(xb - xa, b), _ass_col(lt(c)), layer=0)          # nahoře světlá
            ass.shape(s, e, xa, y1 - b, rect(xb - xa, b), _ass_col(dk(c)), layer=0)     # dole tmavší
        cl, cr = base_at(0.0), base_at(1.0)
        ass.shape(s, e, x0, y0 + b, rect(b, y1 - y0 - 2 * b), _ass_col(md(cl)), layer=0)     # vlevo
        ass.shape(s, e, x1 - b, y0 + b, rect(b, y1 - y0 - 2 * b), _ass_col(rt(cr)), layer=0)  # vpravo
        for k in range(b):                               # rohy: zkosení (vpravo nahoře, vlevo dole)
            ass.shape(s, e, x1 - b + k, y0 + k, rect(b - k, 1), _ass_col(lt(cr)), layer=0)
            ass.shape(s, e, x1 - b, y0 + k + 1, rect(k + 1, 1), _ass_col(rt(cr)), layer=0)
            ass.shape(s, e, x0 + k, y1 - b + k, rect(b - k, 1), _ass_col(md(cl)), layer=0)
        if FRAME_STYLE == "zlaty":                       # leštěné zlato: světlá ryska uprostřed lemu
            ass.shape(s, e, x0 + 2, y0 + 3, rect(W_ - 4, 1), "&HD8F4FF&", "&H40&", layer=0)
        if FRAME_STYLE == "linka":                       # hliník + uvnitř zlato-modrá linka
            m = 48
            for i in range(m):
                xa, xb = x - 3 + round((w + 6) * i / m), x - 3 + round((w + 6) * (i + 1) / m)
                kk = min(1.0, max(0.0, ((i + 0.5) / m - 0.15) / 0.7))
                c = _ass_col(_mix((222, 176, 60), (70, 120, 220), kk * kk * (3 - 2 * kk)))
                ass.shape(s, e, xa, y - 3, rect(xb - xa, 2), c, layer=0)
                ass.shape(s, e, xa, y + h + 1, rect(xb - xa, 2), c, layer=0)
            ass.shape(s, e, x - 3, y - 3, rect(2, h + 6), "&H3CB0DE&", layer=0)
            ass.shape(s, e, x + w + 1, y - 3, rect(2, h + 6), "&HDC7846&", layer=0)
        else:
            ass.shape(s, e, x - 1, y - 1, rect(w + 2, h + 2), "&H2A2622&", "&H40&", layer=0, extra=ic)   # linka u obrazu


def build_watermark(ass: Ass, video_end: float) -> None:
    """Adresa webu průhledně vpravo dole v obraze (i ve výřezu duelu); uprostřed už není potřeba, je i v žebříčku."""
    text = clean(WATERMARK, 60)
    if not text:
        return
    u = ass.u
    for s, e, (rx, ry, rw, rh) in ass.geo.spans(video_end + 60):
        ass.add(s, e, "Shadowed", rf"{{\an3\pos({rx + rw - round(16 * u)},{ry + rh - round(14 * u)})\b1\fs{round(28 * u)}"
                                  rf"\1a&H50&\3a&H90&\4a&HB0&}}{text}", 6)


def comments_off(events: list[dict], video_end: float) -> list[tuple[float, float]]:
    """Úseky (časy událostí), kdy hostitelka vypnula komentáře – z událostí {"type": "comments", "on": bool}."""
    out: list[tuple[float, float]] = []
    since = None
    explicit = [e for e in events if e.get("type") == "comments"]
    # 19. 12.: WebcastRoomVerifyMessage nese data.action – 3 = komentáře vypnuté, 4 = zapnuté (ověřeno 19. 12.: 4 těsně
    # před první vlnou „ahoj“, 3 / 4 na začátku / konci ticha). Když první je 4 a předtím nebyl žádný komentář,
    # byly vypnuté už od začátku záznamu (zůstaly z minulého vysílání).
    verify = [(e["t"], (e.get("data") or {}).get("action")) for e in events
              if e.get("type") == "sys" and e.get("method") == "WebcastRoomVerifyMessage"
              and (e.get("data") or {}).get("action") in (3, 4)]
    if not explicit and verify:
        first_t = min((e["t"] for e in events), default=0.0)
        cm_first = min((e["t"] for e in events if e.get("type") == "comment"), default=float("inf"))
        for t, act in verify:
            if act == 3 and since is None:
                since = t
            elif act == 4:
                if since is not None:
                    out.append((since, t))
                elif not out and cm_first > t:              # vypnuté od začátku
                    out.append((first_t, t))
                since = None
        if since is not None:
            out.append((since, video_end + 60))
        return [(a_, b_) for a_, b_ in out if b_ - a_ >= 5]
    if not explicit:
        # 30. 11.: TikTok při vypnutí komentářů pošle WebcastRoomVerifyMessage (v souboru 3× přesně na začátku mezery
        # bez komentářů); zapnutí žádná zpráva nehlásí → konec = první komentář po něm. Úsek kratší než 30 s se
        # zahodí (kdyby zpráva znamenala něco jiného, jen by na chvíli blikla hláška).
        cm = [e["t"] for e in events if e.get("type") == "comment"]
        for e in events:
            if e.get("type") == "sys" and e.get("method") == "WebcastRoomVerifyMessage":
                if since is not None and e["t"] < since[1]:
                    continue
                # zpráva chodí o pár sekund dřív než poslední komentář → vypnutí = první ticho ≥ 30 s,
                # které začíná nejdéle 10 s před a 15 s po zprávě; zapnutí = první komentář po tichu
                for a_, b_ in zip(cm, cm[1:] + [video_end + 60]):
                    if a_ < e["t"] - 10:
                        continue
                    if a_ > e["t"] + 15:
                        break
                    if b_ - a_ >= 30:
                        out.append((max(a_, e["t"]), b_))
                        since = (a_, b_)
                        break
        return out
    for e in explicit:
        if not e.get("on") and since is None:
            since = e["t"]
        elif e.get("on") and since is not None:
            out.append((since, e["t"]))
            since = None
    if since is not None:
        out.append((since, video_end + 60))
    return out


def sync_probe(events: list[dict], crops: list, vt) -> None:
    """19. 12.: zpoždění obrazu Adélina telefonu proti zprávám TikToku. Hranice výřezu (rozdělená obrazovka při
    spojení, návrat na jedno okno) v čase videa vs. nejbližší zpráva o rozložení (LinkMicLayoutState, LinkLayer,
    Link) a začátek duelu. Kladný rozdíl = obraz se přepne až po zprávě."""
    kinds = ("WebcastLinkMicLayoutStateMessage", "WebcastLinkLayerMessage", "WebcastLinkMessage")
    msgs = {k: [vt(e["t"]) for e in events if e.get("type") == "sys" and e.get("method") == k] for k in kinds}
    msgs["duel (začátek)"] = [vt(b_["start"]) for b_ in parse_battles(events)]
    bounds = sorted([(c[0], "začátek") for c in crops] + [(c[1], "konec") for c in crops])
    print(f"SYNC výřezy: {len(crops)} – " + ", ".join(f"{c[0]:.1f}–{c[1]:.1f}" for c in crops[:40]))
    for k, ts in msgs.items():
        diffs = []
        for b, kind in bounds:
            near = [b - t for t in ts if -15 <= b - t <= 25]
            if near:
                d = min(near, key=abs)
                diffs.append(d)
        if diffs:
            sd = sorted(diffs)
            print(f"SYNC {k}: {len(diffs)} párů, medián {sd[len(sd) // 2]:+.1f} s, "
                  f"rozdíly " + " ".join(f"{d:+.1f}" for d in diffs[:40]))
        else:
            print(f"SYNC {k}: {len(ts)} zpráv, žádný pár")


def face_probe(ffmpeg: str, video: Path, w: int, h: int, events: list[dict], crops: list, vt) -> None:
    """19. 12.: efekty na obličeji kreslí Adélin telefon do obrazu → kdy se v obraze objeví (první velká změna
    Adélina okna po daru) = zpoždění jejího telefonu proti našemu času daru. Vypíše „SYNC efekt …“."""
    import numpy as np
    face = face_gift_ids(events)
    gifts = [e for e in events if e.get("type") == "gift" and not e.get("streak") and str(e.get("gift_id") or "") in face]
    onsets = []
    for e in gifts[:30]:
        tv = vt(e["t"])
        if tv < 4:
            continue
        box = next((c[2] for c in crops if c[0] <= tv < c[1]), None)
        x, y, bw, bh = (box[0], box[1], box[2] // 2, box[3]) if box else (0, 0, w, h)
        bw, bh, x, y = bw // 2 * 2, bh // 2 * 2, x // 2 * 2, y // 2 * 2
        sw, sh, fps, pre = 72, 128, 5, 3.0
        r = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{tv - pre:.2f}", "-t", "16", "-i", str(video), "-an", "-vf",
                            f"crop={bw}:{bh}:{x}:{y},scale={sw}:{sh},fps={fps},format=gray", "-f", "rawvideo", "-"],
                           capture_output=True)
        fr = np.frombuffer(r.stdout, np.uint8)
        n = fr.size // (sw * sh)
        if n < fps * 6:
            continue
        fr = fr[: n * sw * sh].reshape(n, sh, sw).astype(np.int16)
        ref = np.median(fr[: fps * 2], axis=0)
        d = np.abs(fr - ref).mean(axis=(1, 2))
        base = float(np.median(d[: fps * 2])) + 1e-3
        noise = float(d[: int(fps * pre)].max())
        thr = max(noise * 1.6, base + 7.0)
        hit = next((i for i in range(int(fps * pre), n) if d[i] > thr and (i + 1 >= n or d[i + 1] > thr)), None)
        onset = None if hit is None else hit / fps - pre
        if onset is not None:
            onsets.append(onset)
        print(f"SYNC efekt {e.get('gift')} ({tv:.0f} s): " + ("neobjevil se" if onset is None else f"{onset:+.1f} s")
              + f" (šum {noise:.1f}, max {float(d[int(fps * pre):].max()):.1f})")
    if onsets:
        so = sorted(onsets)
        print(f"SYNC efekty: {len(so)}×, medián {so[len(so) // 2]:+.1f} s")


def _dbg_off(off, events):
    if os.getenv("OVERLAY_DEBUG"):
        t0 = events[0]["t"] if events else 0
        for a, b in off:
            print("komentáře vypnuté: %d:%02d:%02d – %d:%02d:%02d" % ((a - t0) // 3600, (a - t0) % 3600 // 60, (a - t0) % 60,
                                                                    (b - t0) // 3600, (b - t0) % 3600 // 60, (b - t0) % 60))
    return off



# ---------------------------------------------------------------- události TikToku mezi komentáři
CARD_NAMES = {"mist": "Mlhu 🌫️", "smoke": "Mlhu 🌫️", "critical": "Kritický zásah 💥", "time": "Prodloužení času ⏱️",
              "glove": "Rukavici 🥊", "potion": "Lektvar 🧪", "wave": "Vlnu 🌊", "top2": "Top 2 ⭐", "top3": "Top 3 ⭐"}


def pb_strings(data: bytes, depth: int = 0) -> list[str]:
    """Všechny textové řetězce ze zprávy protobuf bez schématu (rekurzivně přes vnořené zprávy)."""
    out: list[str] = []
    i, n = 0, len(data)
    try:
        while i < n:
            key = 0
            shift = 0
            while True:
                b = data[i]; i += 1
                key |= (b & 0x7F) << shift; shift += 7
                if b < 0x80:
                    break
            wt = key & 7
            if wt == 0:
                while data[i] & 0x80:
                    i += 1
                i += 1
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln = 0; shift = 0
                while True:
                    b = data[i]; i += 1
                    ln |= (b & 0x7F) << shift; shift += 7
                    if b < 0x80:
                        break
                chunk = data[i:i + ln]; i += ln
                if ln > len(chunk):
                    return out
                sub = pb_strings(chunk, depth + 1) if depth < 8 and ln >= 2 else []
                if sub:
                    out += sub
                else:
                    try:
                        t = chunk.decode("utf-8")
                        if t and t.isprintable():
                            out.append(t)
                    except UnicodeDecodeError:
                        pass
            else:
                return out
    except IndexError:
        pass
    return out


def sys_strings(e: dict) -> list[str]:
    """Texty systémové zprávy: z base64 (sběrač od 1. 12. večer) přesně, ze staršího textu po kouscích
    (u kousku se odřízne bajt délky, který payload_text přilepil na začátek nebo konec)."""
    if e.get("b64"):
        import base64
        try:
            return [x.strip() for x in pb_strings(base64.b64decode(e["b64"])) if x.strip()]
        except Exception:
            pass
    out = []
    for seg in (e.get("text") or "").split(" | "):
        seg = seg.strip()
        if len(seg) > 1 and ord(seg[0]) == len(seg[1:].encode("utf-8")):
            seg = seg[1:]
        seg = re.sub(r"[\*\$\"&#J(),;:<>]$", "", seg).strip()
        if seg:
            out.append(seg)
    return out


def parse_notices(events: list[dict], streamer: str = "", ass: "Ass | None" = None) -> list[dict]:
    """Události TikToku, které se v panelu komentářů ukážou jako zvýrazněný řádek: efekt/filtr, pauza,
    připnutý komentář, příchod top dárce (Galerie darů od 15. 12. vypnutá). Opakování stejné události do 2 min se vynechá."""
    out: list[dict] = []
    seen: dict[str, float] = {}
    host = "Adéla"                                       # 10. 12.: Jakub chce „Adéla“, ne „Adél“

    def add(t: float, icon: str, text: str, key: str, hl: str = "", **kw) -> None:
        if t - seen.get(key, -1e9) < 120:
            return
        seen[key] = t
        out.append({"t": t, "type": "notice", "icon": icon, "text": text, **({"hl": hl} if hl else {}), **kw})

    # 19. 12. (Jakub): při vypnutých komentářích se v panelu ukazují zlaté kartičky VŠECH darů (i malých) – za celé
    # kombo jedna (poslední zpráva série nese celkový počet), ať panel není zaplácaný po jedné růžičce
    t_last = max((e["t"] for e in events), default=0.0)
    offw = comments_off(events, t_last + 60) if ass is not None and OFF_GIFTS else []
    for e in events:
        if e.get("type") == "gift" and offw and not e.get("streak") \
                and str(e.get("gift_id") or "") not in getattr(ass, "anims", {}) \
                and str(e.get("gift_id") or "") not in getattr(ass, "face_gifts", set()) \
                and any(a <= e["t"] < b for a, b in offw):
            who = (e.get("nick") or "").strip() or "@" + str(e.get("user") or "?")
            cnt = max(int(e.get("count") or 1), 1)
            total = cnt * int(e.get("unit") or 0)
            add(e["t"], "🎁", f"{who} poslal(a) {e.get('gift') or 'dar'}{' ×' + str(cnt) if cnt > 1 else ''}"
                              f" · {num(total)} {coins_word(total)} {kc(total)}", f"off:{e['t']}", hl="gold",
                who=who, gift=e.get("gift") or "dar", cnt=cnt, total=total, gift_id=str(e.get("gift_id") or ""))
            out[-1]["t"] = e["t"] - COMMENT_LAG + GIFT_LAG + 0.3     # s bublinou daru (dary mají vlastní zpoždění)
            continue
        # 3. 12.: dar s originální animací TikToku → místo oznámení uprostřed zlatý řádek v chatu (kdo poslal)
        if e.get("type") == "gift" and ass is not None and not e.get("streak") \
                and (str(e.get("gift_id") or "") in getattr(ass, "anims", {})
                     or str(e.get("gift_id") or "") in getattr(ass, "face_gifts", set())):
            who = (e.get("nick") or "").strip() or "@" + str(e.get("user") or "?")
            cnt = max(int(e.get("count") or 1), 1)
            total = cnt * int(e.get("unit") or 0)
            add(e["t"], "🎁", f"{who} poslal(a) {e.get('gift') or 'dar'}{' ×' + str(cnt) if cnt > 1 else ''}"
                              f" · {num(total)} {coins_word(total)} {kc(total)}", f"anim:{e['t']}", hl="gold",
                who=who, gift=e.get("gift") or "dar", cnt=cnt, total=total, gift_id=str(e.get("gift_id") or ""))
            out[-1]["t"] = e["t"] - COMMENT_LAG + ANIM_LAG + 0.3     # řádek naskočí s animací (komentáře mají vlastní zpoždění)
            continue
        if e.get("type") == "join" and ass is not None:  # příchod dárce: jen celkové top 10 (top 3 s titulem)
            uid, who = str(e.get("uid") or ""), (e.get("nick") or "").strip() or "@" + str(e.get("user") or "?")
            rank = title_of(ass, uid, e["t"])
            if rank:
                add(e["t"], "👑", f"{who} · {TITLES[rank]} dorazil(a)", f"join:{uid}")
            elif ass.alltime_rank.get(uid, 99) <= 10:
                add(e["t"], "🏅", f"{who} (#{ass.alltime_rank[uid]} v žebříčku) dorazil(a)", f"join:{uid}")
            continue
        if e.get("type") == "social":                    # sledování (sběrač od 1. 12. večer)
            who = (e.get("nick") or "").strip() or ("@" + e["user"] if e.get("user") else "Někdo")
            # sledování ani sdílení se neukazuje (2.–3. 12.: zahlcovalo panel komentářů, Jakub nechce)
            continue
        if e.get("type") != "sys":
            continue
        m, t = e.get("method") or "", e["t"]
        strs = sys_strings(e)
        if m == "WebcastAnchorToolModificationMessage":
            names = [x for x in strs if re.fullmatch(r"[A-Za-z0-9][\w '&+.\-]{2,40}", x) and not x.startswith("Webcast")
                     and x not in ("trending", "normal_video_live", "default") and "_" not in x]
            if names:
                add(t, "✨", f"{host} zapnula efekt {names[0]}", "fx:" + names[0])
        elif m == "WebcastControlMessage":
            low = " ".join(strs).lower()
            if "pause" in low:
                add(t, "⏸️", f"{host} pozastavila vysílání", "pause")
                seen.pop("resume", None)
            elif "resume" in low or "unpause" in low:
                add(t, "▶️", "Vysílání pokračuje", "resume")
                seen.pop("pause", None)
        elif m == "WebcastLinkMicBattleItemCard":
            key = next((x for x in strs if x.startswith("pm_mt_boost_")), "")
            card = next((v for k, v in CARD_NAMES.items() if k in key), None)
            if card:
                i = strs.index(key)
                who = next((x for x in strs[i + 1:] if not x.startswith(("http", "pm_", "#")) and len(x) <= 40), "")
                who = re.sub(r"\s*\(.*$", "", who).strip() or "Někdo"
                # 10. 12.: boost karty (kdo použil / podporovatelé získali) se v chatu neukazují – Jakub nechce
                pass
        elif m == "WebcastRoomPinMessage":               # připnutý komentář (rozložená pole od sběrače)
            d = e.get("data") or {}
            chat = d.get("chatMessage") or d.get("chat_message") or {}
            text = (chat.get("content") or "").strip()
            who = ((chat.get("user") or {}).get("nickname") or "").strip()
            if text and "unpin" not in str(d.get("action") or "").lower():
                short = text if len(text) <= 60 else text[:59].rstrip() + "…"
                add(t, "📌", f"{host} připnula komentář{(' od ' + who) if who else ''}: „{short}“", "pin:" + text)
        elif m == "WebcastGiftGalleryMessage" and os.getenv("OVERLAY_GALLERY_NOTE", "0").strip().lower() in ("1", "ano", "on"):
            # 15. 12. (Jakub): „rozsvítil(a) dar v Galerii darů“ v chatu vypnuto – divákům nic neříká (OVERLAY_GALLERY_NOTE=1 zapne)
            ti = next((i for i, x in enumerate(strs) if "Gift Gallery" in x or "{0:user}" in x), -1)
            names = [x for x in strs[ti + 1:] if not x.startswith(("#", "http", "ttlive", "pm_", "Webcast"))
                     and "{" not in x and len(x) <= 40 and not re.fullmatch(r"[\W\d_]*", x)]
            who = names[0] if names else "Někdo"
            add(t, "✨", f"{who} rozsvítil(a) dar v Galerii darů", "gallery:" + who)
        # Spark Box (TikTok sám rozdá v duelu krabičku s bonusy) se neukazuje – Jakub 10. 12.: divákům nic neříká
    return out


COMMENTS_OFF_TEXT = "Adélka musela vypnout komentáře, tak si laskavě uvědomte, jak se chováte, lidi!"
OFF_GIFTS = os.getenv("OVERLAY_OFF_GIFTS", "1").strip().lower() not in ("0", "off", "no", "ne")   # 19. 12.: dary v panelu
# nástup při vypnutí komentářů: velký nápis písmem Anton (OFL, přibalené v collector/fonts), pak hláška výše
COMMENTS_OFF_ALERT = os.getenv("OVERLAY_OFF_ALERT", r"ADÉLA PRÁVĚ\NVYPNULA\NKOMENTÁŘE!")
COMMENTS_ON_ALERT = os.getenv("OVERLAY_ON_ALERT", r"KOMENTÁŘE\NJSOU ZPĚT!")
# 15. 12.: ocel – nápisy v barvě hlavičky komentářů (tmavě modré, bílý obrys jako ražené do kovu) místo žlutých
ALERT_METAL = r"\1c&HA84F1F&\3c&HFFFFFF&\bord3\shad3\4c&H000000&\4a&HB0&" if METAL else ""
OFF_INTRO = 3.5          # s
ALERT_FONT = os.getenv("OVERLAY_ALERT_FONT", "Anton")
ALERT_FS = 84


DELETED_NOTE = "smazáno"   # štítek u komentáře, který během vysílání zmizel (2. 12.)
MUTED_NOTE = "ztlumeno"    # divák ztlumený / zablokovaný (TikTok smaže všechny jeho komentáře); 3. 12.: dřív „umlčen/a“
                           # (lomítko v malém štítku splývalo)


def mark_deleted(events: list[dict]) -> int:
    """Smazané komentáře: TikTok divákům pošle WebcastImDeleteMessage s id zpráv (smazaný komentář) a id uživatelů
    (ztlumený / zablokovaný divák → zmizí všechny jeho komentáře). Sběrač od 2. 12. ukládá událost „delete“
    {mids, uids} a ke komentářům „mid“; starší záznamy mají jen „sys“ (párovat jde jen podle uživatele).
    Komentáři doplní c["del"] = čas smazání (hodiny PC). Vrací počet označených komentářů."""
    by_mid: dict[str, float] = {}
    by_uid: dict[str, list[float]] = {}
    for e in events:
        if e.get("type") == "delete":
            mids, uids = e.get("mids") or [], e.get("uids") or []
        elif e.get("type") == "sys" and e.get("method") == "WebcastImDeleteMessage":
            d = e.get("data") or {}
            mids = d.get("deleteMsgIds") or d.get("delete_msg_ids") or []
            uids = d.get("deleteUserIds") or d.get("delete_user_ids") or []
        else:
            continue
        for m in mids:
            by_mid.setdefault(str(m), e["t"])
        for u in uids:
            by_uid.setdefault(str(u), []).append(e["t"])
    if not by_mid and not by_uid:
        return 0
    n = 0
    for c in events:
        if c.get("type") != "comment":
            continue
        cand = []
        if c.get("mid") and str(c["mid"]) in by_mid:
            cand.append((max(by_mid[str(c["mid"])], c["t"]), "msg"))
        cand += [(t, "user") for t in by_uid.get(str(c.get("uid") or ""), ()) if t >= c["t"] - 2]
        if cand:
            c["del"], c["del_kind"] = min(cand)
            n += 1
    return n


def split_deleted(c: dict, vt, s0: float, s1: float) -> list[tuple[float, float, bool]]:
    """Úsek zobrazení komentáře rozdělí podle chvíle smazání: [(od, do, smazaný?)]."""
    d = c.get("del")
    if d is None:
        return [(s0, s1, False)]
    dv = vt(d)
    if dv <= s0:
        return [(s0, s1, True)]
    if dv >= s1:
        return [(s0, s1, False)]
    return [(s0, dv, False), (dv, s1, True)]


def video_size(path: Path) -> tuple[int, int]:
    """Šířka a výška prvního obrazového proudu (ffprobe)."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=30).stdout
    w, h = (int(x) for x in out.strip().split(",")[:2])
    return w, h


def asset_duration(path: Path) -> float:
    """Délka videa / GIFu v s (ffprobe); obrázek nebo chyba → 0."""
    if path.suffix.lower() in (".png", ".jpg", ".jpeg"):
        return 0.0
    try:
        ffprobe = shutil.which("ffprobe") or "ffprobe"
        out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout
        return float(out.strip() or 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def off_clip(ass: Ass, start: float, end: float, px: int, pw: int, top: int, bottom: int):
    """Vypnuté komentáře (2. 12.): klip Adél (komenty.mp4 v _assety) přehraje jednou v panelu komentářů pod nápisem,
    se zaoblenými rohy a stínem. Vrací konec klipu, nebo None bez klipu."""
    files = (ass.assets or {}).get("off")
    if not files or end - start < 1.5:
        return None
    pick = files[0]
    size, dur = asset_size(pick), asset_duration(pick)
    if not size:
        return None
    c_end = min(start + (dur or 6.0), end)
    if c_end - start < 1.0:
        return None
    bw, bh = pw - 60, bottom - top - 8
    k = min(bw / size[0], bh / size[1])
    dw, dh = even(size[0] * k), even(size[1] * k)
    x, y = px + (pw - dw) // 2, top
    ass.shape(start, c_end, x, y + 6, rrect(dw, dh, 16), "&H000000&", "&HB0&" if _L else "&H50&", layer=1,
              extra=r"\blur10\fad(250,200)")
    ass.asset_spans.setdefault(pick, []).append((start, c_end, x, y, dw, dh))
    return c_end


def build_comments(ass: Ass, comments: list[dict], vt, video_end: float, header: int = 0,
                   off: list[tuple[float, float]] | None = None) -> None:
    """Panel „Komentáře“ vpravo od videa (jako na webu): avatar s iniciálou, jméno šedě, text tmavě (světlé) / bíle (tmavé).
    Nový komentář přibude dole, ostatní se posunou nahoru; co přeteče nad hlavičku panelu, zmizí."""
    px, py, pw, ph = ass.geo.panel
    forever = video_end + 60
    draw_panel(ass, ass.geo.panel, "Komentáře", forever)
    top, bottom = py + 70 - HEAD_D + header, py + ph - 16         # oblast seznamu (header = místo pro lištu k rekordu)
    clip = rf"\clip({px},{top},{px + pw},{py + ph - 4})"

    off = off or []
    # vypnuté komentáře: seznam zmizí a uprostřed panelu je hláška; po zapnutí se začíná znovu (jen nové)
    off_msg = r"\N".join(wrap(COMMENTS_OFF_TEXT, 28, pw - 60, 5))
    cx, cy = px + pw // 2, (top + bottom) // 2
    shake = (r"\fscx20\fscy20\frz-8\fad(80,350)\t(0,260,\fscx118\fscy118\frz3)\t(260,420,\fscx100\fscy100\frz0)"
             r"\t(700,760,\frz-4)\t(760,820,\frz4)\t(820,880,\frz-3)\t(880,940,\frz0)")
    off_meta: list[tuple[float, float, float, int]] = []   # 19. 12.: (od, do, kdy hláška, výška hlášky nahoře) – dary pod ní
    for a, b in off:
        has_gifts = OFF_GIFTS and any(c.get("type") == "notice" and c.get("hl") == "gold" and a <= c["t"] < b
                                      for c in comments)
        # s klipem (komenty.mp4 v _assety, 2. 12.): nápis nahoře v panelu, pod ním klip, po klipu hláška
        fs_top = ALERT_FS - 24
        clip_top = top + 24 + round(fs_top * 1.0 * (COMMENTS_OFF_ALERT.count(r"\N") + 1))
        at_start = vt(a) < 2.0                           # 19. 12.: vypnuté už od začátku → bez „PRÁVĚ VYPNULA“ a klipu
        clip = None if at_start else off_clip(ass, vt(a) + 0.5, vt(b), px, pw, clip_top, bottom)
        if at_start:
            t_msg = vt(a)
        elif clip:
            c_end = clip
            ass.add(vt(a), c_end, "Alert", rf"{{\an8\pos({cx},{top + 14})\fs{fs_top}{ALERT_METAL}{shake}\fad(80,300)}}"
                                           + COMMENTS_OFF_ALERT, 4)
            t_msg = c_end
        else:
            intro = min(OFF_INTRO, max(vt(b) - vt(a) - 1.0, 0.0))
            if intro >= 1.5:                             # nástup: velký nápis, naskočí, zatřese se a zmizí
                ass.add(vt(a), vt(a) + intro, "Alert", rf"{{\an5\pos({cx},{cy}){ALERT_METAL}{shake}}}" + COMMENTS_OFF_ALERT, 4)
            t_msg = vt(a) + intro
        if has_gifts:                                    # hláška nahoře, pod ní zlaté kartičky darů
            msg_h = 24 + round(28 * 1.2) * (off_msg.count(r"\N") + 1) + 18
            ass.add(t_msg, vt(b) - (0.2 if vt(b) - vt(a) > 5 else 0), "Text", rf"{{\an8\pos({cx},{top + 20})\fs28\c{P_TEXT}\fad(300,0)}}" + off_msg, 1)
            off_meta.append((a, b, t_msg, msg_h))
        else:
            ass.add(t_msg, vt(b), "Text", rf"{{\an5\pos({cx},{cy})\fs28\c{P_TEXT}\fad(300,0)}}" + off_msg, 1)
        if vt(b) - vt(a) > 5:                            # komentáře jsou zpět (krátce, než přijde první nový)
            # 20. 12.: s kartičkami darů nahoře místo hlášky o vypnutí (uprostřed by byla pod kartičkami)
            pos = rf"\an8\pos({cx},{top + 16})\fs{ALERT_FS - 24}" if has_gifts else rf"\an5\pos({cx},{cy})\fs{ALERT_FS - 14}"
            ass.add(vt(b) - 0.2, vt(b) + 2.2, "Alert",
                    rf"{{{pos}{ALERT_METAL}\fscx40\fscy40\fad(80,300)"
                    rf"\t(0,220,\fscx112\fscy112)\t(220,380,\fscx100\fscy100)}}{COMMENTS_ON_ALERT}", 4)
    keep = {(a, b) for a, b, _, _ in off_meta}
    comments = [c for c in comments if not any(a <= c["t"] < b for a, b in off)
                or (c.get("type") == "notice" and c.get("hl") == "gold"
                    and any(a <= c["t"] < b for a, b in keep))]
    first = vt(comments[0]["t"]) if comments else forever
    if off and off[0][0] < (comments[0]["t"] if comments else float("inf")):
        first = min(first, vt(off[0][0]))
    if not PLAIN:
        ass.add(0, first, "Text", rf"{{\an5\pos({px + pw // 2},{(top + bottom) // 2})\fs26\c{P_FAINT}}}"
                                  "Zatím žádné komentáře", 1)
    if not comments:
        return

    def seg_start(t: float) -> float:                    # konec posledního vypnutí před časem t
        inside = [a for a, b in off if a <= t < b]      # 19. 12.: dar během vypnutí – seznam začíná vypnutím
        if inside:
            return inside[0]
        # 20. 12.: po zapnutí zlaté kartičky darů z vypnutí neskončí naráz – nové komentáře je vytlačí nahoru
        return max(((a if (a, b) in keep else b) for a, b in off if b <= t), default=float("-inf"))

    if os.getenv("OVERLAY_RICH_COMMENTS", "1").strip().lower() not in ("0", "off", "no", "ne"):
        try:
            ass.score_ext = header                       # 15. 12.: přehled ztlumených smí nahoru místo štítku
            build_comments_rich(ass, comments, vt, video_end, top, bottom, off, seg_start, off_meta)
            return
        except Exception as ex:                          # chybí písmo / Pillow → původní titulky (bez emoji)
            print(f"Komentáře jako obrázky nejdou ({type(ex).__name__}: {ex}) – kreslím je titulky bez emoji.")
            ass.cm = None
    comments = [c for c in comments if c.get("type") != "notice"]
    if not comments:
        return

    fs_n, fs_t, av, pad, gap = 23, 28, 48, 8, 10      # písmo o málo menší (dřív 24 / 30) – vejde se víc komentářů
    emotes = fetch_emotes([u for c in comments for u in (c.get("emotes") or [])])
    line_h, name_h = round(fs_t * 1.04), round(fs_n * 1.15)   # řádkování, jak ho kreslí libass
    ax = px + 22                                         # avatar
    tx = ax + av + 14                                    # jméno a text
    max_text_w = px + pw - 24 - tx

    def row(c: dict) -> dict:
        who = name_of(c)
        emo = [(u, emotes[u]) for u in (c.get("emotes") or []) if u in emotes]
        if c.get("emotes") and not clean(c.get("text"), 220):
            lines = [] if emo else ["[nálepka]"]
        else:
            lines = wrap(clean(c.get("text"), 220) or "(emoji)", fs_t, max_text_w, max_lines=4)
        h = max(pad + name_h + line_h * len(lines) + (EMO_H + 4 if emo else 0) + pad, av + 2 * pad)
        col = AVATAR_COLORS[sum(map(ord, str(c.get("user") or who))) % len(AVATAR_COLORS)]
        return {"who": who, "lines": lines, "h": h, "col": col, "emo": emo}

    rows = [row(c) for c in comments]
    for i, e in enumerate(comments):
        start = vt(e["t"])
        end = vt(comments[i + 1]["t"]) if i + 1 < len(comments) else vt(video_end)
        nxt_off = min((a for a, _ in off if a > e["t"]), default=None)
        if nxt_off is not None:
            end = min(end, vt(nxt_off))                 # při vypnutí komentářů seznam zmizí
        if end - start < 0.02:
            continue
        seg = seg_start(e["t"])
        shift = rows[i]["h"] + gap                      # o kolik se starší posunou nahoru
        y = bottom
        for depth, j in enumerate(range(i, max(-1, i - 30), -1)):   # odspodu: nejnovější první
            if comments[j]["t"] < seg:
                break                                   # komentáře z doby před vypnutím už se neukazují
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
            for a0, a1, gone in split_deleted(e if depth == 0 else comments[j], vt, start, r_end):
                mv = (rf"\move({tx},{y + pad - 2 + dy},{tx},{y + pad - 2},0,180)" if a0 == start
                      else rf"\pos({tx},{y + pad - 2})")
                kind = (e if depth == 0 else comments[j]).get("del_kind")
                note = rf" {{\fs{fs_n - 4}\c&H4A3AE0&}}· {MUTED_NOTE if kind == 'user' else DELETED_NOTE}" if gone else ""
                ass.add(a0, a1, "Text", rf"{{\an7{mv}{clip}{fx if a0 == start else ''}"
                                        rf"\b1\fs{fs_n}\c{P_NAME}}}{r['who']}{note}\N{{\b0\fs{fs_t}"
                                        rf"\c{P_FAINT if gone else P_TEXT}{chr(92) + 's1' if gone else ''}}}{body}", 3)
            if r["emo"] and y >= top:                    # nálepky: obrázky přes titulky (posun o půl přejezdu textu)
                ex_ = tx
                for u, im in r["emo"]:
                    ass.fx.image(start + 0.09, r_end + 0.09, ex_, y + pad + name_h + line_h * len(r["lines"]),
                                 ("em", u), lambda im=im: im, 2)
                    ex_ += im.width + 8
            y -= gap



AVATAR_DIRS: list[Path] = []     # složky s profilovkami komentujících (<uid>.jpg) – vedle souboru událostí / ze zipu
BADGE_H = 22                     # px – výška odznaků TikToku u jména


def setup_avatar_dirs(events_path: Path) -> None:
    """Profilovky komentujících: složka avatars/ vedle souboru událostí (sběrač na Raspberry) a zip
    <záznam>.avatars.zip vedle něj (úloha v GitHub Actions) – rozbalí se do dočasné složky."""
    d = events_path.parent / "avatars"
    if d.is_dir():
        AVATAR_DIRS.append(d)
    z = events_path.with_name(events_path.name.replace(".events.jsonl", ".avatars.zip"))
    if z.exists():
        import zipfile
        dest = Path(tempfile.mkdtemp(prefix="avatars_"))
        try:
            with zipfile.ZipFile(z) as zf:
                for n in zf.namelist():
                    if re.fullmatch(r"\d+\.jpg", Path(n).name):       # jen <uid>.jpg, nic jiného nerozbalovat
                        (dest / Path(n).name).write_bytes(zf.read(n))
            AVATAR_DIRS.insert(0, dest)
        except Exception as ex:
            print(f"Zip s profilovkami nejde přečíst: {ex}")


def fetch_url_images(urls: list[str], label: str) -> dict:
    """Obrázky z adres (odznaky, profilovky z událostí) → PIL RGBA; co nejde stáhnout, se vynechá."""
    urls = sorted({u for u in urls if u})
    if not urls or os.getenv("OVERLAY_AVATARS", "1").strip().lower() in ("0", "off", "no", "ne"):
        return {}
    import httpx
    from PIL import Image
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO

    def get(u: str):
        try:
            im = Image.open(BytesIO(httpx.get(u, timeout=15, follow_redirects=True).content))
            im.seek(0)
            return u, im.convert("RGBA")
        except Exception:
            return u, None

    with ThreadPoolExecutor(8) as ex:
        out = {u: im for u, im in ex.map(get, urls) if im is not None}
    print(f"{label}: {len(out)} z {len(urls)} staženo.")
    return out


def comment_photos(ass: Ass, uids: list[str]) -> dict:
    """Fotky komentujících: soubor <uid>.jpg (sběrač je stahuje během vysílání) → bucket dárců → adresa z události
    „user“ (platí jen pár dní). Bez fotky zůstane barevné kolečko s iniciálou."""
    from PIL import Image
    out: dict = {}
    for uid in uids:
        for d in AVATAR_DIRS:
            f = d / f"{uid}.jpg"
            if f.exists():
                try:
                    out[uid] = Image.open(f).convert("RGBA")
                    break
                except Exception:
                    pass
        if uid not in out and uid in ass.avatars:
            out[uid] = ass.avatars[uid]
    missing = {uid: ass.users[uid]["av"] for uid in uids if uid not in out and (ass.users.get(uid) or {}).get("av")}
    got = fetch_url_images(list(missing.values()), "Profilovky komentujících z adres")
    for uid, u in missing.items():
        if u in got:
            out[uid] = got[u]
    print(f"Profilovky u komentářů: {len(out)} z {len(uids)}.")
    return out


def title_of(ass: Ass, key: str, t: float) -> int | None:
    """Pořadí v celkovém top 3 (1 = RICO, 2 = PONGO, 3 = CHARLEY) v čase t."""
    rank = None
    for ts, keys in ass.title_steps:
        if ts > t:
            break
        rank = keys.index(key) + 1 if key in keys else None
    return rank


def pill(text: str, bg: tuple, fg: tuple, h: int):
    """Štítek se zaoblenými rohy (RICO / PONGO / CHARLEY)."""
    from PIL import Image, ImageDraw
    f = rich_font(h * 0.62, True)
    w = round(f.width(text)) + 14
    big = 4
    im = Image.new("RGBA", (w * big, h * big), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle((0, 0, w * big - 1, h * big - 1), radius=6 * big, fill=bg + (255,))
    im = im.resize((w, h), Image.LANCZOS)
    f.draw(im, 7, round(h / 2 + f.ascent * 0.36), text, fg + (255,))
    return im

DEL_HEAD = os.getenv("OVERLAY_DEL_HEAD", "header").strip().lower()
XMAS_CHAIN = os.getenv("OVERLAY_XMAS_CHAIN", "1").strip().lower() not in ("0", "off", "no")   # 16. 12.: věnec mezi panely
XMAS_VIDEO_SNOW = os.getenv("OVERLAY_XMAS_VIDEO_SNOW", "1").strip().lower() not in ("0", "off", "no")
XMAS_SNOW_BAR = int(os.getenv("OVERLAY_XMAS_SNOW_BAR", "12"))   # o kolik px níž pruh duelu pod sněhem
XMAS_ELF = os.getenv("OVERLAY_XMAS_ELF", "1").strip().lower() not in ("0", "off", "no")      # 16. 12.: skřítek na věnci
XMAS_ELF_SCALE = float(os.getenv("OVERLAY_XMAS_ELF_SCALE", "1.4") or 1.4)
XMAS_SNOWMAN = float(os.getenv("OVERLAY_XMAS_ELF_SNOWMAN", "300") or 0)   # 16. 12.: sněhulák zhruba každých N s (0 = vyp.)
XMAS_ELF_GAP = float(os.getenv("OVERLAY_XMAS_ELF_GAP", "60") or 0)   # 17. 12.: všech 5 scén dokola, mezi nimi ~N s (0 = starý plán)
XMAS_CHAIN_SAG = float(os.getenv("OVERLAY_XMAS_CHAIN_SAG", "70") or 70)                    # prověšení uprostřed (px)
DEL_HIDE_SCORE = os.getenv("OVERLAY_DEL_HIDE_SCORE", "1").strip().lower() not in ("0", "off", "no")   # 15. 12.
DEL_MERGE = os.getenv("OVERLAY_DEL_MERGE", "1").strip().lower() not in ("0", "off", "no")   # stejné texty → 1 řádek   # smazané/ztlumené: header (červená hlavička) / bar


def red_header(ass: Ass, t0: float, t1: float, title: str) -> None:
    """10. 12.: hlavička panelu komentářů na chvíli zčervená (stejný tvar a 3D jako modrá) s popisem, pak se vrátí."""
    px, py, pw, _ = ass.geo.panel
    x, y, w, h = px + 2, py + 2, pw - 4, HEAD_H
    top, bot = (246, 104, 112), (224, 58, 74)
    fade = r"\fad(220,260)"
    n = 12
    for i in range(n):
        ya, yb = y + h * i / n, y + h * (i + 1) / n + 1
        ass.shape(t0, t1, x, y, rrect(w, h + 20, 14), _ass_col(_mix(top, bot, i / (n - 1))), layer=3,
                  extra=rf"{fade}\clip({x:.0f},{ya:.1f},{x + w:.0f},{yb:.1f})")
    if METAL:                                            # 15. 12. (Jakub): ocel – červený elox s broušením
        metal_stripes(ass, t0, t1, x, y, w, h, 14, 3, fade, seed=11)
    ass.shape(t0, t1, x + 10, y + 1, rect(w - 20, 1), "&HFFFFFF&", "&H70&", layer=3, extra=fade)
    ass.shape(t0, t1, x, y + h, rect(w, 2), "&H2C2CA8&", layer=3, extra=fade)                   # tmavší hrana
    ass.add(t0, t1, "Text", rf"{{\an4\pos({px + 24},{py + 2 + HEAD_H // 2})\b1\fs{HEAD_FS}\c&HFFFFFF&\shad1\4c&H202080&\4a&H80&"
                            rf"{fade}}}{title}", 4)


def build_comments_rich(ass: Ass, comments: list[dict], vt, video_end: float, top: int, bottom: int,
                        off: list[tuple[float, float]], seg_start, off_meta: list | None = None) -> None:
    """Panel komentářů jako obrázky (vrstva ass.cm): přezdívky a text s emoji a ozdobnými písmy jako na TikToku,
    profilovka, odznaky TikToku a štítek RICO / PONGO / CHARLEY. Nový komentář přijede zespodu, starší se posunou."""
    from PIL import Image
    px, py, pw, ph = ass.geo.panel
    box_h = py + ph - 4 - top
    ext = max(0, getattr(ass, "score_ext", 0) - 4) if DEL_HIDE_SCORE and getattr(ass, "score_lines", None) else 0
    ass.cm = Pics((px, top - ext, pw, box_h + ext), "cm")   # ext: místo štítku (jen pro přehled ztlumených)
    fs_n, fs_t, av, pad, gap = 23, 28, 48, 8, 10
    if GALERIE:                                          # 14. 12.: bubliny potřebují víc vzduchu, mezery menší
        pad, gap = 13, 6
    f_name, f_text = rich_font(fs_n, True), rich_font(fs_t)
    line_h, name_h = round(fs_t * 1.04), round(fs_n * 1.15)
    ax, tx = 22, 22 + av + 14                            # vůči levému okraji panelu
    max_text_w = pw - 24 - tx
    c_name, c_text = ass_rgb(P_NAME) + (255,), ass_rgb(P_TEXT) + (255,)

    # kdo je kdo: uid z komentáře, jinak podle @jména z darů / událostí „user“ / celkového žebříčku
    by_user = {**ass.alltime_ids}
    for e in ass.users.values():
        if e.get("user"):
            by_user[e["user"]] = e["uid"]
    key_of = lambda c: str(c.get("uid") or by_user.get(c.get("user") or "") or "")
    uids = sorted({k for c in comments if (k := key_of(c))})
    photos = comment_photos(ass, uids)
    emotes = fetch_emotes([u for c in comments for u in (c.get("emotes") or [])])
    badge_urls = [b["img"] for u in ass.users.values() for b in (u.get("badges") or []) if b.get("img")]
    badge_imgs = {u: im.resize((max(1, round(im.width * BADGE_H / im.height)), BADGE_H), Image.LANCZOS)
                  for u, im in fetch_url_images(badge_urls, "Odznaky TikToku").items() if im.height}

    f_note = rich_font(24, True)
    note_bg = ass_rgb("&HF3F0FF&" if _L else "&H3A2A3A&") + (255,)
    note_fg = ass_rgb("&H8A2BC0&" if _L else "&HD6A8FF&") + (255,)
    gold_bg = (255, 240, 196, 255) if _L else (74, 58, 18, 255)   # 3. 12.: dar s animací – zlatý řádek
    gold_fg = (146, 92, 0, 255) if _L else (255, 214, 64, 255)
    gold_edge = (232, 178, 36, 255)

    gift_card = GIFT_NOTE == "card" and STYLED   # 10. 12.: zlaté oznámení daru jako vystouplá kartička
    f_gn_b, f_gn_r, f_gn_s = rich_font(22, True), rich_font(22), rich_font(18, True)
    f_ev = rich_font(21, True)

    def row(c: dict) -> dict:
        if gift_card and c.get("type") == "notice" and c.get("hl") == "gold" and c.get("who"):
            return {"c": c, "notice": True, "gcard": True, "h": 74}
        if gift_card and c.get("type") == "notice" and not c.get("hl"):   # ostatní události: fialová kartička
            lines = f_ev.wrap(c["text"], pw - 28 - 12 - 40 - 12 - 14, 2)
            return {"c": c, "notice": True, "ecard": True, "lines": lines, "h": 30 + 26 * len(lines) + 12}
        if c.get("type") == "notice":
            lines = f_note.wrap(f"{c['icon']} {c['text']}", pw - 64, 2)
            return {"c": c, "notice": True, "lines": lines, "h": 16 + round(24 * 1.15) * len(lines) + 4}
        uid = key_of(c)
        who = (c.get("nick") or "").strip() or ("@" + c["user"] if c.get("user") else "?")
        emo = [emotes[u] for u in (c.get("emotes") or []) if u in emotes]
        text = (c.get("text") or "").strip()
        if c.get("emotes") and not text:
            lines = [] if emo else ["[nálepka]"]
        else:
            lines = f_text.wrap(text, max_text_w, 4) or ["[nálepka]"]
        h = max(pad + name_h + line_h * len(lines) + (EMO_H + 4 if emo else 0) + pad, av + 2 * pad)
        return {"c": c, "uid": uid, "who": who, "lines": lines, "emo": emo, "h": h,
                "rank": title_of(ass, uid, c["t"]) if uid else None}

    c_gone = ass_rgb(P_FAINT) + (255,)
    del_pill = pill(DELETED_NOTE.upper(), ass_rgb("&H4A3AE0&"), (255, 255, 255), BADGE_H)   # červená #E03A4A
    mute_pill = pill(MUTED_NOTE.upper(), ass_rgb("&H4A3AE0&"), (255, 255, 255), BADGE_H)

    def render(r: dict, gone: bool = False):
        im = Image.new("RGBA", (pw, r["h"]), (0, 0, 0, 0))
        if r.get("ecard"):                               # událost (efekt, pauza, karta, příchod…): fialová kartička
            from PIL import ImageDraw, ImageFilter
            c, S, h = r["c"], 2, r["h"]
            x0_, x1_, y0_, y1_ = 14, pw - 14, 3, h - 9
            big = Image.new("RGBA", (pw * S, h * S), (0, 0, 0, 0))
            shd = Image.new("L", big.size, 0)
            ImageDraw.Draw(shd).rounded_rectangle(((x0_ + 4) * S, (y0_ + 4) * S, (x1_ - 4) * S, (y1_ + 2) * S),
                                                  radius=15 * S, fill=50)   # 10. 12.: jemnější stín
            e_top, e_bot, e_edge, e_text = TH["ecard"]
            big.paste((60, 30, 110, 255) if _L else (0, 0, 0, 255), (0, 0), shd.filter(ImageFilter.GaussianBlur(2 * S)))
            ImageDraw.Draw(big).rounded_rectangle((x0_ * S, y0_ * S, x1_ * S, y1_ * S), radius=15 * S,
                                                  fill=e_edge + (255,))   # spodní hrana
            face = _vgrad((x1_ - x0_) * S, (y1_ - y0_ - 2) * S, e_top, e_bot)
            if METAL_CARDS:
                face = brushify(face, 8, 5)
            m = Image.new("L", face.size, 0)
            ImageDraw.Draw(m).rounded_rectangle((0, 0, face.width - 1, face.height - 1), radius=15 * S, fill=255)
            big.paste(face, (x0_ * S, y0_ * S), m)
            hl = Image.new("RGBA", big.size, (0, 0, 0, 0))
            ImageDraw.Draw(hl).rounded_rectangle(((x0_ + 1) * S, (y0_ + 1) * S, (x1_ - 1) * S, (y0_ + 14) * S),
                                                 radius=14 * S, fill=(255, 255, 255, 90 if _L else 18))
            big.alpha_composite(hl)
            im.alpha_composite(big.resize((pw, h), Image.LANCZOS))
            ic_y = y0_ + (y1_ - y0_ - 3) / 2
            rich_font(30).draw(im, x0_ + 14, ic_y + 11, c["icon"], (0, 0, 0, 255))
            tx_ = x0_ + 14 + 40 + 10
            y_ = y0_ + (y1_ - y0_ - 3 - 26 * len(r["lines"])) / 2 + 20
            for line in r["lines"]:
                f_ev.draw(im, tx_, y_, line, e_text + (255,))
                y_ += 26
            return im
        if r.get("gcard"):                               # dar s animací: zlatá vystouplá kartička (ikona + 2 řádky)
            from PIL import ImageDraw, ImageFilter
            c = r["c"]
            S, h = 2, r["h"]
            x0_, x1_, y0_, y1_ = 14, pw - 14, 3, h - 9
            big = Image.new("RGBA", (pw * S, h * S), (0, 0, 0, 0))
            shd = Image.new("L", big.size, 0)
            ImageDraw.Draw(shd).rounded_rectangle(((x0_ + 4) * S, (y0_ + 4) * S, (x1_ - 4) * S, (y1_ + 2) * S), radius=15 * S,
                                                  fill=55)   # 10. 12.: jemnější stín
            g_top, g_bot, g_edge, g_c1, g_c2 = TH["gcard"]
            big.paste((120, 88, 10, 255) if _L else (0, 0, 0, 255), (0, 0), shd.filter(ImageFilter.GaussianBlur(2 * S)))
            dr = ImageDraw.Draw(big)
            dr.rounded_rectangle((x0_ * S, y0_ * S, x1_ * S, y1_ * S), radius=15 * S, fill=g_edge + (255,))  # hrana
            face = _vgrad((x1_ - x0_) * S, (y1_ - y0_ - 2) * S, g_top, g_bot)
            if METAL_CARDS:
                face = brushify(face, 9, 3)
            m = Image.new("L", face.size, 0)
            ImageDraw.Draw(m).rounded_rectangle((0, 0, face.width - 1, face.height - 1), radius=15 * S, fill=255)
            big.paste(face, (x0_ * S, y0_ * S), m)
            hl = Image.new("RGBA", big.size, (0, 0, 0, 0))   # jemný lesk na horní hraně
            ImageDraw.Draw(hl).rounded_rectangle(((x0_ + 1) * S, (y0_ + 1) * S, (x1_ - 1) * S, (y0_ + 16) * S),
                                                 radius=14 * S, fill=(255, 255, 255, 70 if _L else 16))
            big.alpha_composite(hl)
            im.alpha_composite(big.resize((pw, h), Image.LANCZOS))
            isz, ix = 44, x0_ + 12                       # obrázek daru (jinak 🎁)
            iy = y0_ + (y1_ - y0_ - 3 - isz) // 2
            gimg = getattr(ass, "gift_imgs", {}).get(c.get("gift_id") or "")
            if gimg is not None:
                im.alpha_composite(fit_image(gimg, isz), (ix, iy))
            else:
                rich_font(34).draw(im, ix + 2, iy + isz * 0.8, "🎁", (0, 0, 0, 255))
            tx_, tmax = ix + isz + 12, x1_ - 12
            col, col2 = g_c1 + (255,), g_c2 + (255,)
            gift_txt = c["gift"] + (f" ×{c['cnt']}" if c.get("cnt", 1) > 1 else "")
            who_ = c["who"]
            mid = " poslal(a) "
            room = tmax - tx_ - f_gn_r.width(mid)
            while f_gn_b.width(who_) + f_gn_b.width(gift_txt) > room and len(gift_txt) > 6:   # nejdřív zkrátit dar
                gift_txt = gift_txt[:-2].rstrip() + "…"
            while f_gn_b.width(who_) + f_gn_b.width(gift_txt) > room and len(who_) > 4:
                who_ = who_[:-2].rstrip() + "…"
            b1 = y0_ + 27
            x_ = tx_ + f_gn_b.draw(im, tx_, b1, who_, col)
            x_ += f_gn_r.draw(im, x_, b1, mid, col)
            f_gn_b.draw(im, x_, b1, gift_txt, col)
            f_gn_s.draw(im, tx_, b1 + 24, f"{num(c['total'])} {coins_word(c['total'])} {kc(c['total'])}", col2)
            return im
        if r.get("notice"):                              # událost TikToku: zvýrazněný pruh přes šířku panelu
            from PIL import ImageDraw
            big = Image.new("RGBA", (pw * 2, r["h"] * 2), (0, 0, 0, 0))
            gold = r["c"].get("hl") == "gold"
            ImageDraw.Draw(big).rounded_rectangle((36, 4, pw * 2 - 37, r["h"] * 2 - 5), radius=24,
                                                  fill=gold_bg if gold else note_bg,
                                                  outline=gold_edge if gold else None, width=4 if gold else 0)
            im.alpha_composite(big.resize((pw, r["h"]), Image.LANCZOS))
            y = 8
            for line in r["lines"]:
                f_note.draw(im, 32, y + round(24 * 1.15 * 0.8), line, gold_fg if gold else note_fg)
                y += round(24 * 1.15)
            return im
        photo = photos.get(r["uid"])
        if photo is not None:
            im.alpha_composite(round_avatar(photo, av), (ax, pad))
        else:
            from PIL import ImageDraw
            col = ass_rgb(AVATAR_COLORS[sum(map(ord, str(r["c"].get("user") or r["who"]))) % len(AVATAR_COLORS)])
            big = Image.new("RGBA", (av * 4, av * 4), (0, 0, 0, 0))
            ImageDraw.Draw(big).ellipse((0, 0, av * 4 - 1, av * 4 - 1), fill=col + (255,))
            im.alpha_composite(big.resize((av, av), Image.LANCZOS), (ax, pad))
            ini = initial(clean(r["who"]) or "?")
            fi = rich_font(22, True)
            fi.draw(im, ax + (av - fi.width(ini)) / 2, pad + av / 2 + fi.ascent * 0.36, ini, (255, 255, 255, 255))
        # jméno + štítek + odznaky TikToku (co se nevejde, zkrátí se jméno)
        extras = [(mute_pill if r["c"].get("del_kind") == "user" else del_pill)] if gone else []   # štítek za jménem
        if r["rank"]:
            bg, fg = MEDALS[r["rank"]]
            extras.append(pill(TITLES[r["rank"]], ass_rgb(bg), ass_rgb(fg), BADGE_H))
        for b in (ass.users.get(r["uid"]) or {}).get("badges") or []:
            if b.get("img") in badge_imgs:
                extras.append(badge_imgs[b["img"]])
        extras_w = sum(e.width + 6 for e in extras)
        name = r["who"]
        while len(name) > 2 and f_name.width(name) > max_text_w - extras_w:
            name = name[:-2].rstrip() + "…"
        if GALERIE:                                      # 14. 12.: komentář v bublině (jako na webu), roh u profilovky
            from PIL import ImageDraw
            cont = max([f_name.width(name) + 8 + extras_w] + [f_text.width(l) for l in r["lines"]]
                       + [sum(e.width + 8 for e in r["emo"]) - 8 if r["emo"] else 0])
            bx0, by0 = tx - 13, pad - 9
            bx1, by1 = min(pw - 12, tx + cont + 15), r["h"] - pad + 7
            S_ = 2
            bub = Image.new("RGBA", (round(bx1 - bx0) * S_, round(by1 - by0) * S_), (0, 0, 0, 0))
            ImageDraw.Draw(bub).rounded_rectangle((0, 0, bub.width - 1, bub.height - 1), radius=15 * S_,
                                                  fill=(255, 255, 255, 15), outline=(255, 255, 255, 22), width=S_,
                                                  corners=(False, True, True, True))
            im.alpha_composite(bub.resize((round(bx1 - bx0), round(by1 - by0)), Image.LANCZOS), (round(bx0), round(by0)))
        base = pad - 2 + round(name_h * 0.8)
        x = tx + f_name.draw(im, tx, base, name, c_name) + 8
        for e in extras:
            if x + e.width > pw - 12:
                break
            im.alpha_composite(e, (round(x), base - round(f_name.ascent * 0.8) - (BADGE_H - round(f_name.ascent * 0.8)) // 2))
            x += e.width + 6
        y = pad - 2 + name_h
        for line in r["lines"]:
            base_t = y + round(line_h * 0.8)
            wl = f_text.draw(im, tx, base_t, line, c_gone if gone else c_text)
            if gone:                                     # přeškrtnutí
                from PIL import ImageDraw
                ly = base_t - round(fs_t * 0.3)
                ImageDraw.Draw(im).line((tx - 2, ly, tx + round(wl or f_text.width(line)) + 2, ly), fill=c_gone, width=2)
            y += line_h
        ex_ = tx
        for e in r["emo"]:
            if ex_ + e.width <= pw - 12:
                im.alpha_composite(e, (ex_, y + 4))
            ex_ += e.width + 8
        return im

    cache: dict[int, object] = {}

    def render_cached(r: dict, gone: bool = False):
        k = (id(r), gone)
        if k not in cache:
            cache[k] = render(r, gone)
        return cache[k]

    rows = [row(c) for c in comments]
    steps = [(0.0, 1.0), (0.08, 0.35), (0.16, 0.0)]                 # podíl zbývajícího posunu
    off_meta = off_meta or []

    def in_off(t: float):                                # 19. 12.: dar během vypnutých komentářů → (kdy hláška, výška)
        return next(((tm, mh) for a, b, tm, mh in off_meta if a <= t < b), None)

    starts = []
    for e in comments:
        m_ = in_off(e["t"])
        starts.append(max(vt(e["t"]), m_[0]) if m_ else vt(e["t"]))   # kartičky až po klipu / nástupu hlášky
    for i, e in enumerate(comments):
        start = starts[i]
        end = starts[i + 1] if i + 1 < len(comments) else vt(video_end)
        nxt_off = min((a for a, _ in off if a > e["t"]), default=None)
        if nxt_off is not None:
            end = min(end, vt(nxt_off))
        if end - start < 0.02:
            continue
        seg = seg_start(e["t"])
        m_ = in_off(e["t"])
        if not m_:                                       # 20. 12.: chvíli po zapnutí je nahoře „KOMENTÁŘE JSOU ZPĚT!“
            m_ = next(((tm, mh) for a, b, tm, mh in off_meta if b <= e["t"] and start < vt(b) + 2.4), None)
        lim = m_[1] if m_ else 0                         # pod hláškou nahoře
        shift = rows[i]["h"] + gap
        y = bottom - top                                 # vůči horní hraně vrstvy
        for depth, j in enumerate(range(i, max(-1, i - 30), -1)):
            if comments[j]["t"] < seg:
                break
            r = rows[j]
            y -= r["h"]
            if y + shift < 0:
                break                                    # nebyl vidět ani před posunem
            dy0 = 14 if depth == 0 else shift
            for k, (dt, part) in enumerate(steps):
                s0 = start + dt
                s1 = min(start + steps[k + 1][0], end) if k + 1 < len(steps) else end
                yy = round(y + dy0 * part)
                if s1 <= s0 or yy < lim or yy + r["h"] > box_h:
                    continue                             # mimo panel (nahoře mizí, dole ještě nepřijel)
                alpha = (0.4, 0.8, 1.0)[k] if depth == 0 else 1.0
                for a0, a1, gone in split_deleted(comments[j], vt, s0, s1):
                    ass.cm.image(a0, a1, px, top + yy, ("cm", j, alpha, gone),
                                 lambda r=r, alpha=alpha, gone=gone: _faded(render_cached(r, gone), alpha))
            y -= gap

    # 3. 12.: „Smazané komentáře“ – jakmile se smazaných nasbírá na celou obrazovku panelu, feed se na DEL_SHOW s přepne
    # a ukáže je (přeškrtnuté, SMAZÁNO / ZTLUMENO); další přepnutí nejdřív za DEL_GAP s. Ztlumení smaže všechny komentáře
    # diváka naráz → od ztlumeného jen jeho poslední komentář (nejspíš důvod ztlumení), každý divák jen jednou
    f_head = rich_font(26, True)
    red_head = DEL_HEAD == "header" and STYLED   # 10. 12.: místo pruhu se zčervená hlavička panelu
    head_h = 0 if red_head else 52
    room = box_h - head_h - gap + ext
    last_of: dict[str, int] = {}
    dels = []
    for j, c in enumerate(comments):
        if c.get("del") is None or c.get("type") == "notice":
            continue
        if c.get("del_kind") == "user":
            u = key_of(c) or str(c.get("user") or "")
            if u not in last_of or comments[last_of[u]]["t"] < c["t"]:
                last_of[u] = j
        else:
            dels.append((c["del"], j))
    dels = sorted(dels + [(comments[j]["del"], j) for j in last_of.values()])
    # 10. 12.: stejný text od více lidí (řetězovka „kopírujte“) → jeden řádek: „a, b a N další“ + text ×N
    merged: dict[int, dict] = {}
    if DEL_MERGE:
        groups: dict[str, list[int]] = {}
        for _, j in dels:
            key = re.sub(r"\W+", "", "".join(ch for ch in unicodedata.normalize("NFKD", (comments[j].get("text") or "").lower())
                                              if not unicodedata.combining(ch)))   # bez diakritiky: kopirujte = kopírujte
            if len(key) >= 3:
                groups.setdefault(key, []).append(j)
        drop = set()
        for js in groups.values():
            if len(js) < 2:
                continue
            js = sorted(js, key=lambda q: comments[q]["t"])
            names = [rows[q]["who"] for q in js]
            who = ", ".join(names[:2]) + (f" a {len(names) - 2} další" if len(names) > 2 else "")
            c2 = {**comments[js[0]], "nick": who, "text": f"{(comments[js[0]].get('text') or '').strip()}  ×{len(js)}"}
            merged[js[0]] = row(c2)
            drop.update(js[1:])
        dels = [(td, j) for td, j in dels if j not in drop]
    rw = lambda q: merged.get(q) or rows[q]                # řádek pro přehled (sloučený nebo původní)
    ass.muted = [{"who": rows[j]["who"], "text": (comments[j].get("text") or "").strip(), "t": comments[j]["t"],
                  "img": photos.get(rows[j]["uid"]) if rows[j].get("uid") else None}
                 for j in sorted(last_of.values(), key=lambda q: comments[q]["t"])]   # karta na miniatuře
    pending: list[int] = []
    last = -1e18
    windows: list[tuple[float, float, list[int]]] = []
    for td, j in dels:
        pending.append(j)
        while True:
            def fill(cap):
                used_, fit_ = 0, []
                for jj in sorted(pending, key=lambda q: comments[q]["t"]):
                    if used_ + rw(jj)["h"] + gap > cap:
                        break
                    used_ += rw(jj)["h"] + gap
                    fit_.append(jj)
                return used_, fit_
            # 15. 12.: kdy se přehled ukáže, rozhoduje původní výška (bez místa štítku) – časy zůstanou stejné;
            # místo štítku se jen využije pro další čekající smazané komentáře
            used, fit = fill(room - ext)
            full = len(fit) < len(pending) or used + 60 > room - ext  # obrazovka plná (další by se nevešel)
            if not (full and fit):
                break
            if ext:
                used, fit = fill(room)
            t0 = max(td, last + DEL_GAP)
            w0, w1 = vt(t0) + 0.6, vt(t0) + 0.6 + DEL_SHOW
            if w1 > vt(video_end) or any(a_ < t0 + 0.6 + DEL_SHOW and t0 < b_ for a_, b_ in off):
                break
            windows.append((w0, w1, fit))
            last = t0 + 0.6 + DEL_SHOW
            pending = [q for q in pending if q not in fit]
    if windows:
        ass.cm.cut([(w0, w1) for w0, w1, _ in windows])
        if ext:                                          # 15. 12. (Jakub): štítek Aktuálně vybráno na tu chvíli zmizí
            ass.cut_lines(*ass.score_lines, [(w0, w1) for w0, w1, _ in windows])
            if ass.tl is not None:
                ass.tl.cut([(w0, w1) for w0, w1, _ in windows])
        from PIL import ImageDraw

        def head_img(n: int):
            im = Image.new("RGBA", (pw, head_h), (0, 0, 0, 0))
            big = Image.new("RGBA", (pw * 2, head_h * 2), (0, 0, 0, 0))
            ImageDraw.Draw(big).rounded_rectangle((36, 8, pw * 2 - 37, head_h * 2 - 9), radius=30, fill=ass_rgb("&H4A3AE0&") + (255,))
            im.alpha_composite(big.resize((pw, head_h), Image.LANCZOS))
            label = f"🔇 Ztlumeno · {n}"
            f_head.draw(im, (pw - f_head.width(label)) / 2, head_h / 2 + f_head.ascent * 0.36, label, (255, 255, 255, 255))
            return im
        for w0, w1, fit in windows:
            if red_head:                                   # červená hlavička panelu místo pruhu v seznamu
                kinds = {comments[q].get("del_kind") == "user" for q in fit}
                label = ("Ztlumené komentáře" if kinds == {True} else
                         "Smazané komentáře" if kinds == {False} else "Smazané a ztlumené")
                red_header(ass, w0, w1, f"{label} · {len(fit)}")
            fade = [(0.0, 0.4), (0.08, 0.8), (0.16, 1.0)]
            for k, (dt, al) in enumerate(fade):                # krátké rozsvícení na začátku
                a0 = w0 + dt
                a1 = w0 + fade[k + 1][0] if k + 1 < len(fade) else w1
                if not red_head:
                    ass.cm.image(a0, a1, px, top - ext, ("delh", len(fit), al), lambda n=len(fit), al=al: _faded(head_img(n), al))
                yy = head_h + gap
                for jj in fit:
                    r = rw(jj)
                    ass.cm.image(a0, a1, px, top - ext + yy, ("cmd" if jj in merged else "cm", jj, al, True),
                                 lambda r=r, al=al: _faded(render_cached(r, True), al))
                    yy += r["h"] + gap
        print(f"Ztlumeno / smazáno: {len(dels)} komentářů (od ztlumených jen poslední), přepnutí panelu {len(windows)}× "
              f"({', '.join(str(len(f)) for _, _, f in windows)})")
        if os.getenv("OVERLAY_DEBUG"):
            print("  přepnutí (s výstupu): " + ", ".join(f"{w0:.0f}" for w0, _, _ in windows))



def _grey(im):
    """Šedá verze obrázku (ikonky na časové ose, ke kterým se ve videu ještě nedošlo)."""
    out = im.convert("LA").convert("RGBA")
    out.putalpha(im.getchannel("A"))
    return out


def _faded(im, alpha: float):
    if alpha >= 0.999:
        return im
    out = im.copy()
    a = out.getchannel("A").point(lambda v: round(v * alpha))
    out.putalpha(a)
    return out


PLAIN = os.getenv("OVERLAY_PLAIN", "0") == "1"   # 17. 12.: vlastní video bez dat – jen celkové top 3, bez štítku
                                                  # „Aktuálně vybráno“ a bez nápisů „Zatím žádné dary / komentáře“
SCORE_H = 112            # px – blok „Vybráno / rekord / duely“ pod hlavičkou panelu komentářů


def cz(n: int, one: str, few: str, many: str) -> str:
    """České tvary podle počtu: 1 dárce, 2–4 dárci, 5+ dárců."""
    return one if n == 1 else few if 2 <= n <= 4 else many


def coins_word(n: int) -> str:
    """1 coin, 2–4 coiny, 5+ coinů (dřív „mince“)."""
    return cz(int(n), "coin", "coiny", "coinů")


def fmt_day(iso: str | None) -> str:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone()
        return f"{d.day}. {d.month}."
    except (ValueError, TypeError):
        return ""


SCORE_STYLE = os.getenv("OVERLAY_SCORE_STYLE", "card").strip().lower()   # 9. 12. (Jakub vybral card): classic / clean (uklizená osa) /
# card (uklizená osa + kartička, písmo Inter, velká částka s mincí, pruh s přechodem – podle návrhu A) /
# tiles (bez osy – dlaždice „do konce“, „duely“, „největší dar“)
C_WIN, C_LOSS, C_DRAW = "&H5EC522&", "&H4444EF&", "&HAFA59C&"   # #22C55E, #EF4444, #9CA5AF


GIFT_NOTE = os.getenv("OVERLAY_GIFT_NOTE", "card").strip().lower()   # zlaté oznámení daru v chatu (Jakub 10. 12.: card): classic / card
SCORE_FN = r"\fnInter"                                   # písmo bloku „card“ (collector/fonts, OFL)


_INTER_PIL: dict = {}


def inter_w(text: str, fs: float, file: str = "Inter-Regular.otf") -> float:
    """Šířka textu v Interu tak, jak ho vykreslí libass (velikost fs = výška řádku → em = fs / 1,21)."""
    try:
        from PIL import ImageFont
        key = (file, round(fs * 10))
        if key not in _INTER_PIL:
            _INTER_PIL[key] = ImageFont.truetype(str(Path(__file__).with_name("fonts") / file), max(1, round(fs / 1.21 * 4)))
        return _INTER_PIL[key].getlength(text) / 4
    except Exception:
        return text_w(text, fs)


def coin_img(size: int = 24):
    """Zlatá mince (kulička s leskem) jako v návrhu."""
    from PIL import Image, ImageDraw
    S = 6
    big = Image.new("RGBA", (size * S, size * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.ellipse((0, 0, size * S - 1, size * S - 1), fill=(199, 138, 0, 255))
    for i in range(12):                                  # radiální přechod od světla vlevo nahoře
        k = i / 11
        r = (size * S / 2 - 3) * (1 - k * 0.85)
        cx, cy = size * S * (0.5 - 0.15 * k), size * S * (0.5 - 0.15 * k)
        col = tuple(round(a + (b - a) * k) for a, b in zip((240, 180, 0), (255, 229, 138)))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col + (255,))
    return big.resize((size, size), Image.LANCZOS)


def score_tiles(ass: Ass, gifts: list[dict], vt, x0: int, x1: int, y: int, forever: float, out0: float,
                span: float, a: float, b: float) -> None:
    """Varianta „tiles“: tři dlaždice pod součtem – do konce vysílání, duely (výhry zeleně : prohry červeně),
    největší dar vysílání."""
    gap, th = 10, 50
    tw_ = (x1 - x0 - 2 * gap) / 3
    xs = [x0 + i * (tw_ + gap) for i in range(3)]
    viewers = getattr(ass, "viewers", None) or []        # 15. 12.: diváci místo „do konce“ (sběrač od 15. 12.)
    labels = ["diváci" if viewers else "do konce", "duely", "největší dar"]
    dk_ = SCORE_PLATE == "displej"
    for i, (x, lab) in enumerate(zip(xs, labels)):
        if SCORE_TILES == "elox":                        # 15. 12.: dlaždice jako elox hlaviček (zlatá / modrá / zlatá)
            base_ = [(70, 120, 220), (SCORE_MID if SCORE_PLATE.startswith("ocel") else (150, 158, 172)), (222, 176, 60)][i]   # do konce modrá, duely ocel, dar zlatá
            tint = _mix(base_, (255, 255, 255), 0.62)
            ass.shape(-1, forever, x, y + 2, rrect(tw_, th, 10), _ass_col(_mix(tint, (60, 66, 78), 0.3)), layer=2)
            ass.shape(-1, forever, x, y, rrect(tw_, th, 10), _ass_col(tint), layer=2)
            ass.shape(-1, forever, x + 8, y + 1, rect(tw_ - 16, 1.5), "&HFFFFFF&", "&H30&", layer=2)
            lab_c = _ass_col(_mix(base_, (30, 30, 40), 0.45))
        elif SCORE_TILES == "akcent":                    # 15. 12.: světlé dlaždice s barevnou linkou nahoře a popiskem
            base_ = [(70, 120, 220), (150, 158, 172), (222, 176, 60)][i]
            ass.shape(-1, forever, x, y, rrect(tw_, th, 10), "&HE4DED8&", layer=2)
            ass.shape(-1, forever, x, y + 1.5, rrect(tw_, th - 1.5, 10), "&HF6F3F0&", layer=2)
            ass.shape(-1, forever, x + 10, y + 1.5, rect(tw_ - 20, 3), _ass_col(base_), layer=2)
            lab_c = _ass_col(_mix(base_, (30, 30, 40), 0.3))
        elif dk_:
            ass.shape(-1, forever, x, y, rrect(tw_, th, 10), "&H1E1A18&", "&H40&", layer=2)
            ass.shape(-1, forever, x, y + th - 1, rect(tw_, 1), "&H70665E&", "&H60&", layer=2)
            lab_c = "&HA8A29C&"
        else:                                            # zapuštěné do štítku: o kousek tmavší, stín nahoře
            ass.shape(-1, forever, x, y, rrect(tw_, th, 10), "&HE4DED8&", layer=2)
            ass.shape(-1, forever, x, y + 1.5, rrect(tw_, th - 1.5, 10), "&HF6F3F0&", layer=2)
            lab_c = P_FAINT
        ass.add(-1, forever, "Text", rf"{{\an8\pos({round(x + tw_ / 2)},{y + 6})\fs15\c{lab_c}{SCORE_FN}}}{lab}", 3)
    cx = [round(x + tw_ / 2) for x in xs]
    vy = y + th - 13
    if viewers:                                          # aktuální počet diváků (mění se nejvýš po 20 s)
        steps_v = [(-1.0, None)] + [(vt(t), n) for t, n in viewers]
        for i, (t, n) in enumerate(steps_v):
            t1 = steps_v[i + 1][0] if i + 1 < len(steps_v) else forever
            if t1 - max(t, -1.0) < 0.02:
                continue
            txt = num(n) if n else "–"
            ass.add(max(t, -1.0), t1, "Text", rf"{{\an2\pos({cx[0]},{vy + 8})\b1\fs21\c{'&HF0ECE8&' if dk_ else P_STRONG}}}{txt}", 3)
    m0 = max(0, int((a - out0) // 60))
    m1 = int((b - out0) // 60) + 1 if not viewers else -1
    for m in range(m0, m1 + 1):                          # do konce (po minutách)
        t0_, t1_ = out0 + m * 60, out0 + (m + 1) * 60
        left = span - m * 60
        if t1_ <= a or left < 0:
            continue
        txt = fmt_left(left) if left >= 60 else "konec"
        ass.add(max(t0_, a), min(t1_, forever), "Text", rf"{{\an2\pos({cx[0]},{vy + 8})\b1\fs21\c{'&HF0ECE8&' if dk_ else P_STRONG}}}{txt}", 3)
    wins = losses = 0                                    # duely
    marks: list[tuple[float, int, int]] = [(-1.0, 0, 0)]
    for d in ass.battle_results:
        if d["won"] is True:
            wins += 1
        elif d["won"] is False:
            losses += 1
        else:
            continue
        marks.append((vt(d["finish"]), wins, losses))
    for i, (t, w_, l_) in enumerate(marks):
        t1 = marks[i + 1][0] if i + 1 < len(marks) else forever
        if t1 - t >= 0.02:
            ass.add(t, t1, "Text", rf"{{\an2\pos({cx[1]},{vy + 8})\b1\fs22\c{C_WIN}}}{w_}{{\c{P_FAINT}}} : "
                                   rf"{{\c{C_LOSS}}}{l_}", 3)
    best = 0                                             # největší dar
    steps: list[tuple[float, int]] = [(-1.0, 0)]
    for e in gifts:
        if e.get("streak"):
            continue
        c = int(e.get("unit") or 0) * max(int(e.get("count") or 1), 1)
        if c > best:
            best = c
            steps.append((vt(e["t"]) + GIFT_LAG, best))
    for i, (t, v) in enumerate(steps):
        t1 = steps[i + 1][0] if i + 1 < len(steps) else forever
        if t1 - t >= 0.02:
            ass.add(max(t, -1.0), t1, "Text", rf"{{\an2\pos({cx[2]},{vy + 8})\b1\fs21\c{P_GOLD}}}"
                                              + (rf"{num(v)}{{\b0\fs15\c{P_MUTED}}} coinů" if v else "–"), 3)


SCORE_PLATE = os.getenv("OVERLAY_SCORE_PLATE", "stribro").strip().lower()   # 11. 12.: stribro (výchozí) / zlato / off
PLATE_STOPS = {   # okraj, přechod plochy odshora (mírný „horizont“ pod středem)
    "stribro": ("#CDD3DC", [(0.0, "#FFFFFF"), (0.42, "#F6F7F9"), (0.58, "#EBEEF2"), (1.0, "#F8F9FB")]),   # 11. 12.: decentnější
    "zlato": ("#C29235", [(0.0, "#FFF6DA"), (0.40, "#F8E3A6"), (0.56, "#EDCD7C"), (1.0, "#FAEBC0")]),
    # 15. 12. návrhy k oceli: linka = stříbro + zlato-modrá linka dole (jako rámeček D), elox = stříbro jemně
    # zabarvené zleva zlatě → vpravo modře s okrajem v přechodu, displej = tmavý grafit se zlatou částkou
    "linka": ("#CDD3DC", [(0.0, "#FFFFFF"), (0.42, "#F6F7F9"), (0.58, "#EBEEF2"), (1.0, "#F8F9FB")]),
    "elox": ("#CDD3DC", [(0.0, "#FFFFFF"), (0.42, "#F6F7F9"), (0.58, "#EBEEF2"), (1.0, "#F8F9FB")]),
    # 15. 12. (Jakub, podle starší verze): šedá ocel – nahoře světlá, dolů tmavší šedá (jako panel, ne bílá)
    "ocel": ("#8E96A2", [(0.0, "#E4E7EC"), (0.40, "#D2D6DC"), (0.58, "#BEC3CA"), (1.0, "#B4B9C0")]),
    "ocel-svetla": ("#A2AAB6", [(0.0, "#EEF0F3"), (0.42, "#E0E3E8"), (0.58, "#D2D6DC"), (1.0, "#CACED5")]),
    "displej": ("#7A828E", [(0.0, "#454B55"), (0.44, "#30343C"), (0.56, "#262A31"), (1.0, "#2E323A")]),
}
SCORE_MID = (205, 210, 220)                              # 15. 12.: dlaždice „duely“ na šedém štítku (ať nesplývá)
GOLD_BLUE = lambda k: _mix((222, 176, 60), (70, 120, 220), k * k * (3 - 2 * k))   # zlato → modrá (jako hlavičky)
SCORE_TILES = os.getenv("OVERLAY_SCORE_TILES", "svetle").strip().lower()   # dlaždice bez osy: svetle / elox / akcent


def build_scoreboard(ass: Ass, gifts: list[dict], vt, video_end: float) -> None:
    """Pod hlavičkou panelu komentářů: kolik se zatím vybralo, časová osa vysílání (postupně se plní, objevují
    se na ní duely a velké dary) a skóre duelů. Překonaný rekord vysílání → „NOVÝ REKORD“ uprostřed videa."""
    px, py, pw, _ = ass.geo.panel
    forever = vt(video_end) + OUTRO_LEN + 60
    rec = (ass.stats.get("record") or {}) if ass.stats else {}
    record = int(rec.get("diamonds") or 0)
    y0 = py + 70 - HEAD_D
    card = SCORE_STYLE in ("card", "tiles")             # 15. 12.: dlaždice taky na štítku
    x0, x1 = (px + 30, px + pw - 30) if card else (px + 24, px + pw - 24)
    bar_y, bar_h, bar_w = y0 + 58, 10, x1 - x0         # níž pod součtem – ikonky nad osou nesmí sahat k textu
    if card:
        bar_y, bar_h = y0 + 56, 12
    ass.bar_rect = (x0, bar_y, bar_w, bar_h)
    if card:                                             # vystouplá kartička (stín, spodní hrana, bílá)
        cxp, cyp, cw, ch = px + 14, y0 + 4, pw - 28, SCORE_H - 12
        if GALERIE or WOOD or (METAL and os.getenv("OVERLAY_METAL_PLATE", "") == "kov"):   # 15. 12.: ocel má
            # štítek jako dnešní ostrá výroba (Jakub), broušená cedulka jen s OVERLAY_METAL_PLATE=kov
            ass.chrome["score"] = (cxp, cyp, cw, ch)     # 15. 12.: ocel – kovová cedulka (metal_base)
        elif GLASS:                                      # sklo: světlejší průsvitná kartička se světlým okrajem
            ass.shape(-1, forever, cxp, cyp, rrect(cw, ch - 1, 16), "&HFFFFFF&" if _L else _th("card", "&H221E1E&"),
                      "&H60&" if _L else "&H30&", layer=1)
            ass.shape(-1, forever, cxp, cyp, rrect(cw, ch - 1, 16), "&HFFFFFF&", "&HFF&", layer=1,
                      extra=r"\bord1.2\3c&HFFFFFF&\3a" + ("&H10&" if _L else "&HB8&"))
        elif WEBLOOK:                                    # 15. 12.: štítek jako hlavička webu (karta GALERIE HANBY):
            # tmavý přechod shora, tenký zlatý rámeček uvnitř, zlatá linka dole s přechodem do ztracena
            ass.shape(-1, forever, cxp + 2, cyp + 4, rrect(cw - 4, ch, 14), "&H000000&", "&HA0&", layer=1, extra=r"\blur6")
            ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 14), "&H332A26&", layer=1)                 # okraj #262a33
            fx_, fy_, fw_, fh_ = cxp + 1, cyp + 1, cw - 2, ch - 2
            n_ = 20
            for i in range(n_):                          # #262a36 → #14161c (radial-gradient webu, shora)
                col = _mix(tuple(c + WEB_LIFT for c in (40, 44, 57)), tuple(c + WEB_LIFT for c in (29, 32, 40)),
                           min(1.0, (i + 0.5) / n_ / 0.8))
                ya, yb = fy_ + fh_ * i / n_, fy_ + fh_ * (i + 1) / n_ + 1
                ass.shape(-1, forever, fx_, fy_, rrect(fw_, fh_, 13), _ass_col(col), layer=1,
                          extra=rf"\clip({fx_:.0f},{ya:.2f},{fx_ + fw_:.0f},{yb:.2f})")
            wp = os.getenv("OVERLAY_WEB_PLATE", "ramecek").strip().lower()
            if wp == "linka":                            # zlatá linka jako spodní okraj karty (bez rámečku)
                ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 14), "&H000000&", "&HFF&", layer=1,
                          extra=r"\bord1\3c&H41342F&")  # okraj o kousek světlejší (#2f3441)
                gold_line(ass, -1, forever, cxp + 6, cyp + ch - 3, cw - 12, 3)
            elif wp == "ramecek":                        # tenký zlatý okraj celé karty
                ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 14), "&H000000&", "&HFF&", layer=1,
                          extra=r"\bord1.5\3c&H30C2F2&\3a&H80&")
            else:                                        # hero: rámeček uvnitř se stejným odsazením + linka u spodního okraje
                ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 14), "&H000000&", "&HFF&", layer=1,
                          extra=r"\bord1\3c&H41342F&")
                ass.shape(-1, forever, cxp + 6, cyp + 6, rrect(cw - 12, ch - 15, 9), "&H000000&", "&HFF&", layer=1,
                          extra=r"\bord1\3c&H30C2F2&\3a&H90&")
                gold_line(ass, -1, forever, cxp + 6, cyp + ch - 4, cw - 12, 3)
        elif SCORE_PLATE in PLATE_STOPS:                 # 11. 12. (návrh): kovový štítek (stříbro / zlato)
            rim, stops = (TH.get("plate") if STYLED and SCORE_PLATE == "stribro" else None) or PLATE_STOPS[SCORE_PLATE]
            ass.shape(-1, forever, cxp + 2, cyp + 3, rrect(cw - 4, ch, 16), PANEL_SHADOW, "&HD8&", layer=1, extra=r"\blur4")
            if SCORE_PLATE == "elox":                    # okraj v přechodu zlato → modrá
                for i in range(24):
                    xa, xb = round(cxp + cw * i / 24), round(cxp + cw * (i + 1) / 24)
                    ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 16), _ass_col(_mix(GOLD_BLUE((i + 0.5) / 24),
                              (255, 255, 255), 0.25)), layer=1, extra=rf"\clip({xa},{cyp - 2},{xb},{cyp + ch + 2})")
            else:
                ass.shape(-1, forever, cxp, cyp, rrect(cw, ch, 16), _ass_col(_hex_rgb(rim)), layer=1)    # kovový okraj
            fx_, fy_, fw_, fh_ = cxp + 1.5, cyp + 1.5, cw - 3, ch - 4
            n_ = 26
            for i in range(n_):
                f = (i + 0.5) / n_
                for (a_, ca), (b_, cb) in zip(stops, stops[1:]):
                    if f <= b_:
                        col = _mix(_hex_rgb(ca), _hex_rgb(cb), (f - a_) / (b_ - a_))
                        break
                ya, yb = fy_ + fh_ * i / n_, fy_ + fh_ * (i + 1) / n_ + 1
                ass.shape(-1, forever, fx_, fy_, rrect(fw_, fh_, 14.5), _ass_col(col), layer=1,
                          extra=rf"\clip({fx_:.0f},{ya:.2f},{fx_ + fw_:.0f},{yb:.2f})")
            if SCORE_PLATE == "elox":                    # jemné zabarvení plochy zleva zlatě → vpravo modře
                for i in range(24):
                    xa, xb = round(fx_ + fw_ * i / 24), round(fx_ + fw_ * (i + 1) / 24)   # bez překryvu (jinak švy)
                    c_ = _mix((255, 214, 120), (130, 170, 245), (i + 0.5) / 24)
                    ass.shape(-1, forever, fx_, fy_, rrect(fw_, fh_, 14.5), _ass_col(c_), "&HD0&", layer=1,
                              extra=rf"\clip({xa},{fy_ - 1:.0f},{xb},{fy_ + fh_ + 1:.0f})")
            if SCORE_PLATE == "linka":                   # zlato-modrá linka dole (jako rámeček videa D)
                lx, lw = fx_ + 16, fw_ - 32
                for i in range(40):
                    xa, xb = lx + lw * i / 40, lx + lw * (i + 1) / 40
                    ass.shape(-1, forever, xa, fy_ + fh_ - 7, rect(xb - xa + 0.6, 2.5),
                              _ass_col(GOLD_BLUE((i + 0.5) / 40)), layer=1)
            ass.shape(-1, forever, fx_ + 12, fy_ + 1, rect(fw_ - 24, 1.5), "&HFFFFFF&",
                      "&H90&" if SCORE_PLATE == "displej" else ("&H10&" if _L else "&HC0&"), layer=1)   # lesk
        else:
            ass.shape(-1, forever, cxp + 2, cyp + 3, rrect(cw - 4, ch, 16), PANEL_SHADOW, "&HD8&", layer=1, extra=r"\blur4")   # 10. 12.: jemnější
            ass.shape(-1, forever, cxp, cyp + 2, rrect(cw, ch, 16), _th("card_edge", "&HEEE4DF&"), layer=1)   # hrana
            ass.shape(-1, forever, cxp, cyp, rrect(cw, ch - 1, 16), _th("card", "&HFFFFFF&"), layer=1)
    else:
        ass.shape(0, forever, px + 2, y0 + SCORE_H - 6, rect(pw - 4, 2), P_LINE, layer=1)
    # průběžný součet (dokončené série)
    points: list[tuple[float, int]] = [(float("-inf"), 0)]
    total = 0
    big: list[tuple[float, int]] = []
    for e in gifts:
        if e.get("streak"):
            continue
        coins = int(e.get("unit") or 0) * max(int(e.get("count") or 1), 1)
        if coins > 0:
            total += coins
            points.append((vt(e["t"]) + GIFT_LAG, total))
            if coins >= BIG_GIFT:
                big.append((e["t"] + GIFT_LAG, coins))
    broke_at = next((t for t, v in points if record and v > record), None)
    if broke_at is not None and broke_at > -1e8:
        ass.moments.append({"kind": "record", "t": broke_at, "record": record, "prio": 3})
    end_all = vt(video_end)
    coin_at: list[tuple] = []                            # card: kde je mince za částkou (mění se s šířkou Kč)
    for i, (t, v) in enumerate(points):
        s0 = max(t, -1.0)
        s1 = points[i + 1][0] if i + 1 < len(points) else end_all + OUTRO_LEN + 60
        if s1 - s0 < 0.02:
            continue
        if card:                                         # Inter: popisek, velká zlatá částka, mince, ≈ Kč
            kc_txt = "≈ " + kc(v).replace("≈", "").strip()
            kc_w = inter_w(kc_txt, 19)
            ax_ = x1 - kc_w - 8 - 20 - 6
            dk_ = SCORE_PLATE == "displej" and not (GALERIE or WOOD or WEBLOOK or GLASS)
            lab_c = "&HD2CCC6&" if dk_ else ('&H906A6A&' if THEME == 'light' else P_MUTED)
            num_c = "&H30C8F6&" if dk_ else ('&H004C7A&' if SCORE_PLATE == 'zlato' else P_GOLD)
            kc_c = "&HA8A29C&" if dk_ else ('&HA8938A&' if THEME == 'light' else P_MUTED)
            ass.add(s0, s1, "Text", rf"{{\an4\pos({x0},{y0 + 28})\b600\fs23\c{lab_c}{SCORE_FN}}}Aktuálně vybráno", 2)
            ass.add(s0, s1, "Text", rf"{{\an6\pos({round(ax_)},{y0 + 26})\b1\fs32\c{num_c}}}{num(v)}", 2)   # číslo původním písmem (Jakub 9. 12.)
            ass.add(s0, s1, "Text", rf"{{\an6\pos({x1},{y0 + 29})\b0\fs19\c{kc_c}{SCORE_FN}}}{kc_txt}", 2)
            coin_at.append((s0, s1, x1 - kc_w - 8 - 20, y0 + 27 - 10))
            continue
        ass.add(s0, s1, "Text", rf"{{\an4\pos({x0},{y0 + 22})\fs22\c{P_MUTED}}}Aktuálně vybráno", 2)
        ass.add(s0, s1, "Text", rf"{{\an6\pos({x1},{y0 + 22})\b1\fs30\c{P_GOLD}}}{num(v)}"
                                rf"{{\b0\fs20\c{P_MUTED}}} {coins_word(v)} · {kc(v)}", 2)

    # časová osa celého vysílání (i když se vyrábí jen jeden díl): od začátku po poslední událost
    s_start, s_end = ass.stream_span if ass.stream_span else (video_end - 1, video_end)
    span = max(s_end - s_start, 1.0)
    out0 = vt(s_start)                                   # výstupní čas, kdy by osa byla na nule
    xt = lambda t: x0 + bar_w * min(max((t - s_start) / span, 0.0), 1.0)
    a, b = max(0.0, -1.0), end_all                       # kreslí se po celou délku výstupu
    if SCORE_STYLE == "tiles":                           # bez osy: dlaždice
        ass.bar_rect = None
        ass.tl = Pics((x0 - 26, y0 + 8, bar_w + 52, 40), "tl")
        for s0_, s1_, cx_, cy_ in coin_at:               # zlatá mince za částkou
            ass.tl.image(s0_, s1_, cx_, cy_, ("coin", 20), lambda: coin_img(20), 5)
        score_tiles(ass, gifts, vt, x0, x1, y0 + 46, forever, out0, span, a, b)
        return
    clean = SCORE_STYLE in ("clean", "card")
    if SCORE_STYLE == "clean":                           # uklizená osa: silnější pruh
        bar_y, bar_h = bar_y - 2, 12
        ass.bar_rect = (x0, bar_y, bar_w, bar_h)
    track = ({"stribro": "&HE6E0DB&", "linka": "&HE6E0DB&", "ocel": "&HD8D2CE&", "ocel-svetla": "&HE2DCD8&", "elox": "&HE6E0DB&", "zlato": "&HDCF4FF&",
              "displej": "&H40393A&"}.get(SCORE_PLATE, "&HF2EAE7&") if THEME == "light" and DIM >= 0.999
             else P_TRACK) if card else P_TRACK
    ass.shape(-1, forever, x0, bar_y, rrect(bar_w, bar_h, bar_h / 2), track, layer=2)
    if card and SCORE_PLATE in PLATE_STOPS:              # štítek: dráha mírně zapuštěná (stín nahoře)
        ass.shape(-1, forever, x0, bar_y, rrect(bar_w, bar_h, bar_h / 2), "&H000000&", "&HF0&", layer=2,
                  extra=rf"\clip({x0},{bar_y},{x0 + bar_w},{bar_y + 2})")
    # výplň podle času ve vysílání: po 2 px (animovaný \clip libass kreslí chybně); nejvýš ~šířka/2 řádků
    c0 = xt(s_start + (a - out0))
    c1 = xt(s_start + (b - out0))
    steps = max(1, int((c1 - c0) // 2))
    if card:                                             # výplň s přechodem #FF3969 → #FF7A59: proužky po 4 px se
        steps = -1                                       # objevují, jak výplň roste, + kulatá hlava (2 řádky na proužek)
        def gcol(x):
            k_ = min(max((x - x0) / bar_w, 0.0), 1.0)
            r_, g_, b_ = (round(a_ + (z_ - a_) * k_) for a_, z_ in zip((255, 57, 105), (255, 122, 89)))
            return f"&H{b_:02X}{g_:02X}{r_:02X}&"
        sw = 4
        n_sl = int(bar_w // sw)
        reach = lambda xb: a + (xb - c0) / max(c1 - c0, 1e-6) * (b - a)   # kdy výplň dosáhne x
        ass.shape(-1, forever, x0, bar_y, rrect(bar_h, bar_h, bar_h / 2), gcol(x0), layer=3)   # zaoblený začátek
        prev_t = None
        for k in range(n_sl):
            xa, xb = x0 + k * sw, x0 + (k + 1) * sw
            if xb > c1 + 0.01:
                break
            t_on = -1.0 if xb <= c0 else reach(xb)
            ass.shape(t_on, forever, xa + bar_h / 2 if k == 0 else xa, bar_y, rect(sw + 1, bar_h), gcol(xa), layer=3)
            nxt = x0 + (k + 2) * sw
            t_off = forever if nxt > c1 + 0.01 else (-1.0 if nxt <= c0 else reach(nxt))
            if t_off - t_on >= 0.02:                     # kulatá hlava výplně
                ass.shape(max(t_on, -1.0), t_off, xb - bar_h / 2, bar_y, rrect(bar_h, bar_h, bar_h / 2), gcol(xb), layer=3)
    for k in range(steps + 1):
        cx = c0 + (c1 - c0) * k / steps
        t_from = a + (b - a) * k / steps
        t_to = a + (b - a) * (k + 1) / steps if k < steps else forever
        w = cx - x0
        if w >= 1:
            ass.shape(t_from, t_to, x0, bar_y, rrect(max(w, bar_h), bar_h, bar_h / 2), "&H552CFE&", layer=3)
    # ikonky na ose (obrázky, vrstva ass.tl): velký dar 🎁, duel ⚔️ → po konci 🏆 výhra / ❌ prohra / 🤝 remíza
    try:
        icon_px = 26
        tl_top = min(bar_y - icon_px - 2, y0 + 8) if card else bar_y - icon_px - 2
        ass.tl = Pics((x0 - icon_px, tl_top, bar_w + 2 * icon_px, bar_y + bar_h + 8 - tl_top), "tl")
        for s0_, s1_, cx_, cy_ in coin_at:               # card: zlatá mince za částkou
            ass.tl.image(s0_, s1_, cx_, cy_, ("coin", 20), lambda: coin_img(20), 5)

        def icon(ch: str, size: int):
            from PIL import Image
            f = rich_font(size / ASS_PX / 1.08)
            im = Image.new("RGBA", (size + 8, size + 8), (0, 0, 0, 0))
            f.draw(im, 2, round(size * 0.9), ch, (0, 0, 0, 255))
            bb = im.getbbox()
            return im.crop(bb) if bb else im

        icons: dict[tuple, object] = {}
        placed_g: list[float] = []

        def put(t_from: float, t_to: float, t_axis: float, ch: str, size: int, z: int, alpha: float = 1.0) -> None:
            if t_to - t_from < 0.02:
                return
            if (ch, size) not in icons:
                icons[(ch, size)] = icon(ch, size)
            im = icons[(ch, size)]
            ass.tl.image(t_from, t_to, xt(t_axis) - im.width / 2, bar_y + bar_h / 2 - im.height * 0.62,
                         ("ic", ch, size, alpha), lambda im=im, alpha=alpha: _faded(_grey(im) if alpha < 1 else im, alpha), z)

        # vše je na ose od začátku (jako kapitoly): co ještě nebylo, je poloprůhledné; výsledek duelu až po konci
        early = -1.0
        if clean:                                        # jen co už proběhlo; výsledek duelu = barevná tečka na ose
            for d in ass.battle_results:
                mid = d["finish"]
                put(vt(d["start"]), vt(d["finish"]), mid, "⚔️", 14, 3)
                col = C_WIN if d["won"] is True else ("&H1C1CB9&" if d["won"] is False else C_DRAW)   # prohra tmavě
                r_ = 7                                   # červená (#B91C1C) – na růžové výplni osy musí být vidět
                cxd, cyd = xt(mid), bar_y + bar_h / 2
                ass.shape(vt(d["finish"]), forever, cxd - r_ - 2, cyd - r_ - 2, rrect(2 * r_ + 4, 2 * r_ + 4, r_ + 2),
                          "&HFFFFFF&", layer=5)
                ass.shape(vt(d["finish"]), forever, cxd - r_, cyd - r_, rrect(2 * r_, 2 * r_, r_), col, layer=5)
            last_x = -999.0
            for t, coins in sorted(big, key=lambda g: -g[1]):   # větší dary mají přednost, překryvy vynechat
                xg = xt(t)
                if any(abs(xg - q) < 18 for q in placed_g):
                    continue
                placed_g.append(xg)
                put(vt(t), forever, t, "🎁", 20 if coins < 1000 else 24, 4)
            raise StopIteration
        for d in ass.battle_results:
            res = "🏆" if d["won"] is True else ("❌" if d["won"] is False else "🤝")
            mid = d["finish"]                            # na konci duelu: čára k ikonce dojede přesně s výsledkem
            put(early, vt(d["start"]), mid, "⚔️", 14, 3, 0.55)   # duely menší než dary (2. 12.)
            put(vt(d["start"]), vt(d["finish"]), mid, "⚔️", 14, 3)
            put(vt(d["finish"]), forever, mid, res, 14, 3)
        for t, coins in big:
            size = 20 if coins < 1000 else 24
            put(early, vt(t), t, "🎁", size, 4, 0.55)       # 3. 12.: dárky přes ikonky duelu (z 4 > 3)
            put(vt(t), forever, t, "🎁", size, 4)
    except StopIteration:                                # uklizená osa hotová
        pass
    except Exception as ex:                              # bez písma s emoji: zlaté tečky (titulky)
        print(f"Ikonky na časové ose nejdou ({type(ex).__name__}: {ex}) – kreslím tečky.")
        ass.tl = None
        for t, coins in big:
            r = 7 if coins < 1000 else 9
            ass.shape(vt(t), forever, xt(t) - r, bar_y + bar_h / 2 - r, rrect(2 * r, 2 * r, r), P_GOLD, layer=6)
    # kolik do konce vysílání zbývá (po minutách; poslední minutu a po konci nic) – 2. 12. místo „0:10 z 0:40“
    m0 = max(0, int((a - out0) // 60))
    m1 = int((b - out0) // 60) + 1
    for m in range(m0, m1 + 1):
        t0_, t1_ = out0 + m * 60, out0 + (m + 1) * 60
        left = span - m * 60
        if t1_ <= a or left < 60:
            continue
        ass.add(max(t0_, a), min(t1_, forever), "Text",
                (rf"{{\an4\pos({x0},{bar_y + bar_h + 20})\fs20\c{'&HA8938A&' if THEME == 'light' else P_FAINT}{SCORE_FN}}}" if card else
                 rf"{{\an4\pos({x0},{bar_y + bar_h + 22})\fs20\c{P_MUTED}}}") + f"do konce zbývá {fmt_left(left)}", 2)
    # skóre duelů (výhry : prohry) od konce každého duelu
    wins = losses = 0
    marks: list[tuple[float, str]] = []
    for b in ass.battle_results:
        if b["won"] is True:
            wins += 1
        elif b["won"] is False:
            losses += 1
        else:
            continue
        marks.append((vt(b["finish"]), f"duely {{\\c{C_WIN}}}{wins}{{\\c{P_FAINT}}} : {{\\c{C_LOSS}}}{losses}"
                      if clean else f"duely {wins} : {losses}"))
    for i, (t, txt) in enumerate(marks):
        s1 = marks[i + 1][0] if i + 1 < len(marks) else forever
        pos_ = rf"\an6\pos({x1},{bar_y + bar_h + 20})\b1\fs20\c{'&H503327&' if THEME == 'light' else P_STRONG}{SCORE_FN}" if card else \
            rf"\an6\pos({x1},{bar_y + bar_h + 20})\b1\fs20\c{P_STRONG}"
        ass.add(t, s1, "Text", "{" + pos_ + "}" + txt, 2)


def fmt_hm(sec: float) -> str:
    """Délka jako 0:42 / 1:05 (hodiny:minuty)."""
    m = int(max(sec, 0) // 60)
    return f"{m // 60}:{m % 60:02d}"


def fmt_left(sec: float) -> str:
    """Zbývající čas: „35 min“ / „1 h 5 min“ / „2 h“ (celé minuty dolů)."""
    m = int(max(sec, 0) // 60)
    h, m = divmod(m, 60)
    if not h:
        return f"{m} min"
    return f"{h} h {m} min" if m else f"{h} h"


def take_slot(ass: Ass, want: float, dur: float, max_delay: float) -> float | None:
    """Volné místo pro oznámení uprostřed (nepřekrývají se); None = moc dlouho by čekalo."""
    t = want
    for s0, s1 in sorted(ass.slots):
        if t + dur <= s0 or t >= s1:
            continue
        t = s1 + 0.3
    for s0, s1 in sorted(ass.slots):                     # po posunu ještě jednou (řazené intervaly)
        if t < s1 and t + dur > s0:
            t = s1 + 0.3
    if t - want > max_delay:
        return None
    ass.slots.append((t, t + dur))
    return t


def build_epic_gift(ass: Ass, m: dict, start: float, end: float, gimg, photo, anim: dict | None = None) -> None:
    """2. 12.: velkolepé oznámení daru od EPIC_GIFT coinů – zlatá záře, otáčející se paprsky, třpytky, velký obrázek
    daru („naskočí“ a jemně pulzuje), pod ním dárce, název daru a částka. Náhrada za animace TikToku (ty jsou jen
    v aplikaci, ve videu z vysílání nejsou)."""
    import random
    u = ass.u
    (rx, ry, rw, rh), cropped = ass.geo.at(start)
    cx = rx + rw // 2
    gs = round(min(rw * 0.62, rh * 0.34))                # velikost obrázku daru
    cy = round(ry + rh * 0.37)                           # střed obrázku
    fade = r"\fad(250,450)"
    if anim is not None:                                 # 3. 12.: originální animace TikToku místo vlastní záře
        x, y, dw, dh, _vis = anim_place(ass, start, anim["cfg"])
        ass.anim_spans.append((anim["mp4"], anim["cfg"], start, start + anim["dur"], x, y, dw, dh))
        epic_text(ass, m, start, end, cx, cy + round(gs * 0.40), photo, fade, t_text=0.6)
        return
    vclip = rf"\clip({rx},{ry},{rx + rw},{ry + rh})"      # záře a paprsky jen v obraze, ne přes panely
    # tmavší závoj, ať záře vynikne
    ass.shape(start, end, rx, ry, rect(rw, rh), "&H000000&", "&H90&", layer=6, extra=fade)
    # 1) slunce: zářivá koule vyroste uprostřed (0–0,5 s), pak pulzuje
    T_RAYS, T_GIFT, T_TEXT = 500, 1000, 2000             # ms od začátku: paprsky, dar, text
    for r_mul, col, alpha, blur in ((1.0, GOLD, "&H78&", 0.45), (0.42, "&H9CF0FF&", "&H10&", 0.35),
                                    (0.22, "&HE8FBFF&", "&H00&", 0.3)):
        rr = round(gs * r_mul)
        ass.add(start, end, "Shape", rf"{{\an5\pos({cx},{cy})\p1\bord0\shad0\c{col}\1a{alpha}\blur{round(rr * blur)}"
                                     rf"{fade}{vclip}\fscx0\fscy0\t(0,450,0.6,\fscx115\fscy115)\t(450,650,\fscx100\fscy100)"
                                     rf"\t(900,1700,\fscx108\fscy108)\t(1700,2600,\fscx100\fscy100)"
                                     rf"\t(2600,3500,\fscx108\fscy108)\t(3500,4400,\fscx100\fscy100)}}"
                                     rf"{rrect(2 * rr, 2 * rr, rr)}", 6)
    # 2) paprsky vyjedou ze slunce (rostou ze středu) a pomalu se otáčí – dvě vrstvy proti sobě, štíhlé paprsky
    # různé délky, zúžené do ztracena se zaobleným koncem a hodně rozmazané (ne tuctové hranaté klíny)
    import math
    R = round(gs * 1.1)

    def rays(n: int, lens: list[float], wid: float, phase: float) -> str:
        out = []
        for i in range(n):
            a = 2 * math.pi * i / n + phase
            L = R * lens[i % len(lens)]
            w = wid * (0.7 + 0.3 * ((i * 7) % 5) / 4)
            bx1, by1 = R + L * 0.08 * math.cos(a - w * 3), R + L * 0.08 * math.sin(a - w * 3)
            bx2, by2 = R + L * 0.08 * math.cos(a + w * 3), R + L * 0.08 * math.sin(a + w * 3)
            tx, ty_ = R + L * math.cos(a), R + L * math.sin(a)
            c1x, c1y = R + L * 0.95 * math.cos(a - w * 0.5), R + L * 0.95 * math.sin(a - w * 0.5)
            c2x, c2y = R + L * 0.95 * math.cos(a + w * 0.5), R + L * 0.95 * math.sin(a + w * 0.5)
            out.append(f"m {bx1:.0f} {by1:.0f} l {c1x:.0f} {c1y:.0f} b {tx:.0f} {ty_:.0f} {tx:.0f} {ty_:.0f} "
                       f"{c2x:.0f} {c2y:.0f} l {bx2:.0f} {by2:.0f}")
        # rohové body 0,0 a 2R,2R (nulová plocha) → rámeček kresby je přesně 0…2R a \an5 drží střed na slunci
        return f"m 0 0 l 1 0 l 0 1 m {2 * R} {2 * R} l {2 * R - 1} {2 * R} l {2 * R} {2 * R - 1} " + " ".join(out)

    total_ms = round((end - start) * 1000)
    for drawing, alpha, blur, turn in ((rays(18, [1.0, 0.62, 0.85], 0.05, 0.0), "&HB0&", 10, -40),
                                       (rays(12, [0.55, 0.75], 0.07, 0.13), "&H98&", 6, 30)):
        ass.add(start, end, "Shape", rf"{{\an5\pos({cx},{cy})\org({cx},{cy})\p1\bord0\shad0\c&HB4F4FF&\1a{alpha}"
                                     rf"\blur{round(blur * u)}{fade}{vclip}\fscx0\fscy0"
                                     rf"\t({T_RAYS},{T_RAYS + 700},0.5,\fscx100\fscy100)"
                                     rf"\t(0,{total_ms},\frz{turn})}}{drawing}", 6)
    # 3) dar se vynoří ze slunce do popředí: z malého a průhledného přes 112 % na 100 %, pak jemně „dýchá“
    g0 = T_GIFT / 1000
    G_DUR, G_N = 2.4, 30                                 # vynoření: 2,4 s, plynule, bez „vystřelení“
    steps = []
    for i in range(G_N):
        x = i / (G_N - 1)
        ease = x * x * (3 - 2 * x)                     # plynulý rozjezd i dojezd (dřív ease-out = rychlý začátek)
        steps.append((g0 + G_DUR * x, 0.1 + 0.94 * ease, min(1.0, 0.1 + 0.9 * x ** 0.7)))
    steps.append((g0 + G_DUR + 0.25, 1.0, 1.0))
    t, k = g0 + G_DUR + 0.25, 1
    while t + 0.6 < end - start - 0.4:
        steps.append((t + 0.6, 1.04 if k else 1.0, 1.0))
        t += 0.6
        k ^= 1
    for i, (dt, sc, al) in enumerate(steps):
        s0 = start + dt
        s1 = start + steps[i + 1][0] if i + 1 < len(steps) else end - 0.3
        sz = max(8, round(gs * sc))
        ass.fx.image(s0, s1, cx - sz / 2, cy - sz / 2, ("epic", str(m.get("gift_id")), sz, al),
                     lambda g=gimg, sz=sz, al=al: _faded(fit_image(g, sz), al), z=3)
    # třpytky kolem
    rnd = random.Random(int(start * 10))
    star = "m 0 -14 b 2 -3 3 -2 14 0 b 3 2 2 3 0 14 b -2 3 -3 2 -14 0 b -3 -2 -2 -3 0 -14"
    for i in range(10):
        a = rnd.uniform(0, 2 * math.pi)
        dist = rnd.uniform(0.55, 0.85) * gs
        sx, sy = cx + dist * math.cos(a), cy + dist * math.sin(a)
        d0 = rnd.randint(150, 1800)
        sc = rnd.randint(60, 130)
        ass.add(start, end, "Shape", rf"{{\an5\pos({sx:.0f},{sy:.0f})\p1\bord0\shad0\c&HFFFFFF&\blur1"
                                     rf"\fscx{sc}\fscy{sc}\alpha&HFF&\t({d0},{d0 + 220},\alpha&H00&)"
                                     rf"\t({d0 + 500},{d0 + 1100},\alpha&HFF&)\t({d0 + 1500},{d0 + 1700},\alpha&H30&)"
                                     rf"\t({d0 + 2100},{d0 + 2600},\alpha&HFF&){fade}}}{star}", 9)
    epic_text(ass, m, start, end, cx, cy + round(gs * 0.40), photo, fade, t_text=T_TEXT / 1000)


def epic_text(ass: Ass, m: dict, start: float, end: float, cx: int, ty: int, photo, fade: str, t_text: float) -> None:
    """Dárce (fotka) + „poslal(a)“, název daru a částka – pod velkým darem (vlastní efekt) i pod animací TikToku."""
    u = ass.u
    T_TEXT = t_text * 1000
    av = round(56 * u)
    who_fs, gift_fs, sub_fs = round(36 * u), round(58 * u), round(26 * u)
    if photo is not None:
        ass.fx.avatar(start + T_TEXT / 1000, end - 0.3, cx - av // 2, ty, str(m.get("uid")), photo, av, z=3,
                      ring=((255, 213, 74), max(2, round(av * 0.06))), pop=True)
        ty += av + round(6 * u)
    pop = r"\fscx70\fscy70\t(100,350,\fscx106\fscy106)\t(350,500,\fscx100\fscy100)"
    ass.add(start + T_TEXT / 1000, end, "Shadowed", rf"{{\an8\pos({cx},{ty})\b1\fs{who_fs}{fade}{pop}}}{m['who']}"
                                           rf"{{\b0\fs{sub_fs}\c&HDDDDDD&}}  poslal(a)", 9)
    ass.add(start + T_TEXT / 1000 + 0.12, end, "Text", rf"{{\an8\pos({cx},{ty + round(who_fs * 1.15)})\fn{ALERT_FONT}\fs{gift_fs}\fsp2"
                                       rf"\c{GOLD}\bord{round(3 * u)}\3c&H202020&\shad{round(3 * u)}\4a&H60&{fade}{pop}}}"
                                       rf"{m['gift'].upper()}{' ×' + str(m['count']) if m['count'] > 1 else ''}", 9)
    ass.add(start + T_TEXT / 1000 + 0.25, end, "Shadowed", rf"{{\an8\pos({cx},{ty + round(who_fs * 1.15 + gift_fs * 1.25)})\b1"
                                          rf"\fs{sub_fs + 4}{fade}}}{num(m['total'])} {coins_word(m['total'])}"
                                          rf"{{\b0\c&HCCCCCC&}}  {kc(m['total'])}", 9)


TITLE_CARD = os.getenv("OVERLAY_TITLE_CARD", "1").strip().lower() in ("1", "on", "ano")   # 10. 12.: slavnostní karta (Jakub schválil)
TITLE_HOLD = 7.0                                           # s – nový RICO / PONGO / CHARLEY
TITLE_RGB = {1: (255, 205, 60), 2: (214, 222, 232), 3: (226, 150, 92)}   # zlato / stříbro / bronz


def build_title_card(ass: Ass, m: dict, start: float, end: float) -> None:
    """10. 12.: velká slavnostní karta, když se někdo stane novým RICO / PONGO / CHARLEY (celkové top 3):
    ztmavené video, otáčející se paprsky v barvě medaile, tmavá karta s kovovým okrajem „naskočí“, nahoře korunka,
    velká profilovka se zlatým kroužkem, „NOVÝ“ + titul písmem Anton, jméno, celková částka, koho sesadil(a);
    přes to padají konfety. Všechno jen v obraze videa (panely s obrázky by konfety překryly)."""
    import math
    import random
    u = ass.u
    rank = m["rank"]
    rgb = TITLE_RGB[rank]
    col = _ass_col(rgb)
    light = _ass_col(_mix(rgb, (255, 255, 255), 0.55))
    dark = _ass_col(_mix(rgb, (0, 0, 0), 0.55))
    (rx, ry, rw, rh), _ = ass.geo.at(start)
    cx, cy = rx + rw // 2, ry + round(rh * 0.5)
    clip = rf"\clip({rx},{ry},{rx + rw},{ry + rh})"
    total = round((end - start) * 1000)
    fade = r"\fad(300,500)"
    cw, ch = round(min(rw * 0.86, 660 * u)), round(min(rh * 0.86, 640 * u))
    pop = r"\fscx40\fscy40\t(300,620,0.6,\fscx106\fscy106)\t(620,800,\fscx100\fscy100)"
    L = 10                                                # základní vrstva (nad vším ostatním v titulcích)
    # 1) závoj přes video
    ass.shape(start, end, rx, ry, rect(rw, rh), "&H000000&", "&H58&", layer=L, extra=fade)
    # 2) paprsky v barvě medaile, pomalu se točí (dvě vrstvy proti sobě)
    R = round(max(rw, rh) * 0.75)

    def rays(n: int, wid: float, phase: float) -> str:
        out = [f"m 0 0 l 1 0 l 0 1 m {2 * R} {2 * R} l {2 * R - 1} {2 * R} l {2 * R} {2 * R - 1}"]
        for i in range(n):
            a = 2 * math.pi * i / n + phase
            a1, a2 = a - wid, a + wid
            out.append(f"m {R} {R} l {R + R * math.cos(a1):.0f} {R + R * math.sin(a1):.0f} "
                       f"l {R + R * math.cos(a2):.0f} {R + R * math.sin(a2):.0f}")
        return " ".join(out)

    for drw, alpha, turn in ((rays(16, 0.07, 0.0), "&HC8&", 25), (rays(10, 0.05, 0.2), "&HB8&", -18)):
        ass.add(start, end, "Shape", rf"{{\an5\pos({cx},{cy})\org({cx},{cy})\p1\bord0\shad0\c{light}\1a{alpha}"
                                     rf"\blur{round(14 * u)}{fade}{clip}\fscx0\fscy0\t(150,700,0.5,\fscx100\fscy100)"
                                     rf"\t(0,{total},\frz{turn})}}{drw}", L)
    # 3) karta: záře, kovový okraj, tmavá výplň, světlo nahoře
    def card(dx: float, dy: float, w: float, h: float, r: float, c: str, a: str = "&H00&", extra: str = "", lay: int = L + 1):
        ass.add(start, end, "Shape", rf"{{\an5\pos({cx + dx:.0f},{cy + dy:.0f})\p1\bord0\shad0\c{c}\1a{a}{fade}{pop}"
                                     rf"{extra}}}{rrect(w, h, r)}", lay)
    card(0, round(10 * u), cw + 30 * u, ch + 30 * u, 44 * u, col, "&H70&", rf"\blur{round(22 * u)}")   # záře
    card(0, 0, cw + 8 * u, ch + 8 * u, 38 * u, light)                                              # okraj světlý
    card(0, round(3 * u), cw + 6 * u, ch + 4 * u, 37 * u, dark)                                    # okraj dole tmavý
    card(0, 0, cw, ch, 34 * u, "&H2E1218&")                                                        # výplň #18122E
    card(0, round(-ch * 0.22), cw * 0.9, ch * 0.45, 30 * u, "&H6B2F45&", "&H70&", rf"\blur{round(40 * u)}")  # světlo
    # 4) obsah (pozice relativně ke středu karty)
    top = cy - ch // 2
    av = round(ch * 0.30)
    av_y = top + round(ch * 0.15)
    crown = emoji_img("👑", round(av * 0.62))
    if crown is not None:
        ass.fx.image(start + 0.55, end - 0.4, cx - crown.width // 2, av_y - round(av * 0.48), ("emo", "👑", crown.width),
                     lambda c=crown: c, z=3)
    photo = ass.avatars.get(str(m.get("uid") or ""))
    acol = AVATAR_COLORS[sum(map(ord, str(m.get("uid") or m["who"]))) % len(AVATAR_COLORS)]
    ass.add(start + 0.55, end, "Shape", rf"{{\an7\pos({cx - av // 2 - round(5 * u)},{av_y - round(5 * u)})\p1\bord0\shad0"
                                        rf"\c{col}\fad(200,500)}}{rrect(av + 10 * u, av + 10 * u, av / 2 + 5 * u)}", L + 2)
    ass.add(start + 0.55, end, "Shape", rf"{{\an7\pos({cx - av // 2},{av_y})\p1\bord0\shad0\c{acol}\fad(200,500)}}"
                                        rf"{rrect(av, av, av / 2)}", L + 2)
    ass.add(start + 0.55, end, "Text", rf"{{\an5\pos({cx},{av_y + av // 2})\b1\fs{round(av * 0.45)}\fad(200,500)}}"
                                       rf"{initial(m['who'])}", L + 3)
    if photo is not None:
        ass.fx.avatar(start + 0.6, end - 0.4, cx - av // 2, av_y, str(m["uid"]), photo, av, z=2,
                      ring=(rgb, max(4, round(av * 0.045))), pop=True)
    ty = av_y + av + round(ch * 0.05)
    t_in = r"\fad(250,500)\fscx70\fscy70\t(0,250,\fscx104\fscy104)\t(250,400,\fscx100\fscy100)"
    ass.add(start + 0.9, end, "Text", rf"{{\an8\pos({cx},{ty})\b1\fs{round(26 * u)}\fsp{round(8 * u)}\c&HFFFFFF&\1a&H30&"
                                      rf"{t_in}}}NOVÝ", L + 3)
    tfs = round(ch * 0.24)
    ass.add(start + 1.0, end, "Text", rf"{{\an8\pos({cx},{ty + round(30 * u)})\fn{ALERT_FONT}\fs{tfs}\fsp{round(6 * u)}"
                                      rf"\c{col}\1a&H40&\bord0\blur{round(10 * u)}{t_in}}}{TITLES[rank]}", L + 3)   # záře titulu
    ass.add(start + 1.0, end, "Text", rf"{{\an8\pos({cx},{ty + round(30 * u)})\fn{ALERT_FONT}\fs{tfs}\fsp{round(6 * u)}"
                                      rf"\c{light}\3c{dark}\bord{max(2, round(3 * u))}\shad0{t_in}"
                                      rf"\t(1200,1500,\c&HFFFFFF&)\t(1500,1900,\c{light})}}{TITLES[rank]}", L + 4)
    ny = ty + round(30 * u) + round(tfs * 1.12)
    who = clean(m["who"], 26)
    ass.add(start + 1.3, end, "Text", rf"{{\an8\pos({cx},{ny})\b1\fs{round(40 * u)}\c&HFFFFFF&{t_in}}}{who}", L + 3)
    sub = f"celkem {num(m['coins'])} {coins_word(m['coins'])} {kc(m['coins'])}"
    ass.add(start + 1.5, end, "Text", rf"{{\an8\pos({cx},{ny + round(52 * u)})\fs{round(24 * u)}\c{light}\fad(250,500)}}{sub}",
            L + 3)
    if m.get("prev"):
        ass.add(start + 1.8, end, "Text", rf"{{\an8\pos({cx},{ny + round(86 * u)})\fs{round(20 * u)}\c&HC8B8B4&"
                                          rf"\fad(250,500)}}sesadil(a) z trůnu: {clean(m['prev'], 24)}", L + 3)
    # 5) konfety padají přes celé video
    rnd = random.Random(f"{m['uid']}{start}")
    cols = [col, light, "&H6B3BFF&", "&HC3C81F&", "&HFFFFFF&", "&H4AD5FF&"]
    for i in range(70):
        x0 = rx + rnd.uniform(0.02, 0.98) * rw
        drift = rnd.uniform(-60, 60) * u
        t0 = round(rnd.uniform(400, 2200))
        dur = round(rnd.uniform(2600, 4600))
        w_, h_ = rnd.uniform(7, 12) * u, rnd.uniform(12, 20) * u
        shp = rect(w_, h_) if i % 3 else rrect(w_, w_, w_ / 2)
        ass.add(start, end, "Shape", rf"{{\an5\move({x0:.0f},{ry - 30 * u:.0f},{x0 + drift:.0f},{ry + rh + 30 * u:.0f},{t0},{t0 + dur})"
                                     rf"\p1\bord0\shad0\c{rnd.choice(cols)}{clip}\fad(0,400)\frz{rnd.randint(0, 360)}"
                                     rf"\t({t0},{t0 + dur},\frz{rnd.choice([-1, 1]) * rnd.randint(360, 900)}\fry{rnd.randint(200, 700)})}}{shp}",
                L + 5)


ANIM_QUEUE = os.getenv("OVERLAY_ANIM_QUEUE", "1").strip().lower() not in ("0", "off", "no")
FACE_HOLD = float(os.getenv("OVERLAY_FACE_HOLD", "0") or 0)   # s – jak dlouho hraje efekt na obličeji (0 = podle ceny)
ANIM_GAP = 0.3                                             # s – pauza mezi dvěma animacemi darů ve frontě


def build_center(ass: Ass, video_end: float) -> None:
    """Oznámení uprostřed videa: velký dar (fotka dárce + obrázek daru), nový RICO / PONGO / CHARLEY, nový rekord.
    Nepřekrývají se – co se nevejde, počká (tituly a rekord až 30 s, dary 10 s)."""
    u = ass.u
    order = {"gift": 0, "title": 1, "record": 2}           # dar napřed, titul (který způsobil) až po něm
    anim_free = -1e9                                       # kdy skončí právě hrající animace daru (fronta)
    for m in sorted(ass.moments, key=lambda m: (round(m["t"], 1), order[m["kind"]])):
        anim = ass.anims.get(str(m.get("gift_id") or "")) if m["kind"] == "gift" else None
        # 4. 12.: při vypnutých komentářích zlatý řádek v chatu není vidět → kdo poslal a za kolik ukáže oznámení
        quiet = m["kind"] == "gift" and any(a <= m["t"] < b for a, b in ass.quiet)
        if m["kind"] == "gift" and str(m.get("gift_id") or "") in ass.face_gifts and (not quiet or OFF_GIFTS):   # efekt v obraze → chat
            # 19. 12.: při vypnutých komentářích je dar zlatou kartičkou v panelu (OFF_GIFTS) → bez oznámení uprostřed
            # 15. 12. (Jakub): efekt na obličeji hraje přímo v obraze – karta nového titulu počká, až skončí. Délku
            # TikTok neposílá → odhad podle ceny (drahé efekty hrají déle), OVERLAY_FACE_HOLD přepíše
            anim_free = max(anim_free, m["t"] + (FACE_HOLD if FACE_HOLD > 0 else
                                                  (9.0 if (m.get("total") or 0) >= 1000 else 7.0 if (m.get("total") or 0) >= 300 else 5.0)))
            if m["t"] <= video_end:
                # 16. 12.: efekt naskočí v obraze až ~3–4 s po bublině a hraje jen chvíli (Meow 16. 12.: +3 až +4,5 s) –
                # thumbs.py snímek najde v okně (největší změna obrazu Adél proti stavu před darem)
                ass.thumbs.append({"t": round(m["t"] + 3.5, 2), "kind": "gift", "score": m.get("total") or 0,
                                   "face": True, "ref": -4.0, "win": [-2.0, 4.5]})   # vůči t (díly se posouvají jen v t)
                ass.chapters.append({"t": m["t"], "title": f"{m['gift']} x{m['count']} od @{m['who']}"
                                     f" ({num(m['total'])} {coins_word(m['total'])})", "prio": m["prio"],
                                 "coins": m.get("total") or 0})
            continue
        if anim is not None:                             # 3. 12.: originální animace TikToku v Adélině okně, bez
            s0 = m["t"]                                  # oznámení uprostřed (kdo poslal = zlatý řádek v chatu)
            if ANIM_QUEUE:                               # 10. 12.: jako TikTok – animace jdou po sobě, ne přes sebe
                s0 = max(s0, anim_free + ANIM_GAP)
            if s0 > video_end:
                continue
            anim_free = s0 + anim["dur"]
            x, y, dw, dh, vis = anim_place(ass, s0, anim["cfg"])
            ass.anim_spans.append((anim["mp4"], {**anim["cfg"], "vis": vis}, s0, s0 + anim["dur"], x, y, dw, dh))
            ass.thumbs.append({"t": round(s0 + min(2.0, anim["dur"] / 2), 2), "kind": "gift", "score": m.get("total") or 0})
            # 19. 12. (Jakub): ani při vypnutých komentářích už po animaci není oznámení uprostřed – kdo poslal,
            # ukazuje bublina vlevo dole
            ass.chapters.append({"t": s0, "title": f"{m['gift']} x{m['count']} od @{m['who']}"
                                 f" ({num(m['total'])} {coins_word(m['total'])})", "prio": m["prio"],
                                 "coins": m.get("total") or 0})
            continue
        epic = m["kind"] == "gift" and anim is None and m.get("total", 0) >= EPIC_GIFT \
            and ass.gift_imgs.get(str(m.get("gift_id") or "")) is not None
        dur = EPIC_HOLD if epic else (TITLE_HOLD if m["kind"] == "title" and TITLE_CARD
                                      else CENTER_HOLD + (0.5 if m["kind"] != "gift" else 0.0))
        t_ = m["t"]
        if m["kind"] in ("title", "record") and anim_free > t_:   # 15. 12. (Jakub): nejdřív dohraje animace daru
            t_ = anim_free + 0.4                         # (např. dar, který titul způsobil), karta až po ní
        start = take_slot(ass, t_, dur, 10.0 if m["kind"] == "gift" else 30.0)
        if start is None or start > video_end:
            continue
        end = start + dur
        if m["kind"] in ("gift", "record") and anim is None:   # snímek pro miniaturu: oznámení už je celé vidět
            ass.thumbs.append({"t": round(start + (EPIC_THUMB if epic else 1.2), 2), "kind": m["kind"],
                               "score": m.get("total") or m.get("record") or 0})
        if m["kind"] == "title" and TITLE_CARD:
            build_title_card(ass, m, start, end)
            ass.thumbs.append({"t": round(start + 2.6, 2), "kind": "title", "score": m.get("coins") or 0})
            ass.chapters.append({"t": start, "title": f"@{m['who']} je nový {TITLES[m['rank']]}", "prio": m["prio"]})
            continue
        if epic:
            build_epic_gift(ass, m, start, end, ass.gift_imgs[str(m["gift_id"])], ass.avatars.get(str(m.get("uid") or "")))
            ass.chapters.append({"t": start, "title": f"{m['gift']} x{m['count']} od @{m['who']}"
                                 f" ({num(m['total'])} {coins_word(m['total'])})", "prio": m["prio"],
                                 "coins": m.get("total") or 0})
            continue
        (rx, ry, rw, rh), cropped = ass.geo.at(start)
        cx, anchor = rx + rw // 2, round(ry + rh * (0.46 if cropped else 0.40))
        photo_sz = round(min(150 * u, rh * 0.26))
        photo = ass.avatars.get(str(m.get("uid") or ""))
        pop = r"\fscx60\fscy60\t(0,250,\fscx110\fscy110)\t(250,450,\fscx100\fscy100)"
        text_y = anchor + round(6 * u)
        if m["kind"] in ("gift", "title"):              # kolečko s iniciálou (pod fotkou) + fotka
            px0, py0 = cx - photo_sz // 2, anchor - photo_sz - round(8 * u)
            col = AVATAR_COLORS[sum(map(ord, str(m.get("uid") or m["who"]))) % len(AVATAR_COLORS)]
            ass.shape(start, end, px0, py0, rrect(photo_sz, photo_sz, photo_sz / 2), col, layer=7,
                      extra=r"\fad(150,300)")
            ass.add(start, end, "Text", rf"{{\an5\pos({cx},{py0 + photo_sz // 2})\b1\fs{round(photo_sz * 0.45)}"
                                        rf"\fad(150,300)}}{initial(m['who'])}", 8)
            ring = (255, 213, 74) if m["kind"] == "title" else None
            if photo is not None:
                ass.fx.avatar(start, end - 0.3, px0, py0, str(m["uid"]), photo, photo_sz, z=1,
                              ring=(ring, max(3, round(photo_sz * 0.04))) if ring else None, pop=True)
            gimg = ass.gift_imgs.get(str(m.get("gift_id") or "")) if m["kind"] == "gift" else None
            if gimg is not None:                         # obrázek daru vpravo dole přes fotku
                gs = round(photo_sz * 0.62)
                ass.fx.image(start + 0.15, end - 0.3, px0 + photo_sz - gs * 0.45, py0 + photo_sz - gs * 0.7,
                             ("gift", str(m["gift_id"]), gs), lambda g=gimg, gs=gs: fit_image(g, gs), z=2)
        if m["kind"] == "gift":
            text = (rf"{{\an8\pos({cx},{text_y})\fad(200,400){pop}}}{m['who']}\N{{\c{GOLD}}}{m['gift']} x{m['count']}"
                    rf"{{\fs{round(26*u)}\c&HFFFFFF&}}\N{num(m['total'])} {coins_word(m['total'])} {kc(m['total'])}")
            ass.add(start, end, "Big", text, layer=8)
        elif m["kind"] == "title":
            ttl = TITLES[m["rank"]]
            bg, fg = MEDALS[m["rank"]]
            text = (rf"{{\an8\pos({cx},{text_y})\fad(200,400){pop}}}{m['who']}\N{{\fs{round(30*u)}\c&HFFFFFF&}}je nový"
                    rf"\N{{\fs{round(64*u)}\c{bg}}}{ttl}")
            ass.add(start, end, "Big", text, layer=8)
            ass.chapters.append({"t": start, "title": f"@{m['who']} je nový {ttl}", "prio": m["prio"]})
        elif m["kind"] == "record":
            text = (rf"{{\an5\pos({cx},{anchor})\fad(200,400){pop}}}{{\c{GOLD}\fs{round(64*u)}}}NOVÝ REKORD!"
                    rf"\N{{\fs{round(28*u)}\c&HFFFFFF&}}nejvíc coinů za jedno vysílání"
                    rf"\N{{\fs{round(24*u)}\c&HAAAAAA&}}dřív {num(m['record'])}")
            ass.add(start, end, "Big", text, layer=8)
            ass.chapters.append({"t": start, "title": "Nový rekord vysílání!", "prio": 3})
        if m["kind"] == "gift":
            ass.chapters.append({"t": start, "title": f"{m['gift']} x{m['count']} od @{m['who']}"
                                 f" ({num(m['total'])} {coins_word(m['total'])})", "prio": m["prio"],
                                 "coins": m.get("total") or 0})


def find_assets() -> dict[str, list[Path]]:
    """Obrázky / GIFy / krátká videa pro konec duelu v OVERLAY_ASSETS (výchozí collector/assets; na GitHubu je
    render_job stáhne z <cíl>/_assety na Drivu): vyhra.*, vyhra1.*, vyhra2.* … (stejně prohra*, remiza*).
    Když je jich víc, po každém duelu se vybere náhodně."""
    folder = Path(os.getenv("OVERLAY_ASSETS") or Path(__file__).resolve().with_name("assets"))
    out: dict[str, list[Path]] = {}
    if not folder.is_dir():
        return out
    for res, name in ASSET_NAMES.items():
        pat = re.compile(rf"^{name}[ _\-]*\d*$", re.I)
        files = sorted(f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in ASSET_EXT
                       and pat.match(unicodedata.normalize("NFC", f.stem)) and f.stat().st_size > 0)
        if files:
            out[res] = files
    return out


def asset_size(path: Path) -> tuple[int, int] | None:
    """Rozměr obrázku / GIFu (PIL) nebo videa (ffprobe)."""
    if path.suffix.lower() in (".gif", ".png", ".jpg", ".jpeg"):
        try:
            from PIL import Image
            with Image.open(path) as im:
                return im.size
        except Exception:
            return None
    try:
        ffprobe = shutil.which("ffprobe") or "ffprobe"
        out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                              "-of", "json", str(path)], capture_output=True, text=True, timeout=30).stdout
        st = json.loads(out)["streams"][0]
        return int(st["width"]), int(st["height"])
    except Exception:
        return None


def build_duel_cards(ass: Ass, vt, video_end: float) -> None:
    """Po konci duelu na RESULT_PIC s místo žebříčku karta s výsledkem a obrázkem / GIFem Adél
    (vyhra / prohra / remiza v OVERLAY_ASSETS). Bez obrázků se nic nemění."""
    if not ass.assets or not ass.geo.board:
        return
    px, py, pw, ph = ass.geo.board
    windows = []
    import random
    rng = random.Random(int(ass.battle_results[0]["start"]) if ass.battle_results else 0)   # stejné při opakování
    decks: dict[str, list[Path]] = {}                    # zamíchaný balíček – opakuje se až po vystřídání všech
    for i, b in enumerate(ass.battle_results):
        res = {True: "win", False: "lose", None: "draw"}[b["won"]]
        if res not in ass.assets or not b.get("finish"):
            continue
        if b.get("cut"):                                 # 2. 12.: předčasně ukončený duel (výpadek) – bez karty a klipu
            continue
        s0 = vt(b["finish"]) + 0.6
        if not decks.get(res):
            decks[res] = rng.sample(ass.assets[res], len(ass.assets[res]))
        pick = decks[res].pop()
        size = asset_size(pick)
        # 2. 12.: karta trvá celou délku vybraného videa / GIFu (dřív pevně RESULT_PIC = 10 s → delší se uřízly,
        # kratší se pustily znovu); obrázek bez délky RESULT_PIC. Zkrátí ji jen další duel nebo konec videa.
        length = (asset_duration(pick) or RESULT_PIC) + 0.3
        nxt = ass.battle_results[i + 1]["start"] if i + 1 < len(ass.battle_results) else None
        s1 = min(s0 + length, vt(nxt) if nxt else s0 + length, vt(video_end))
        if s1 - s0 < 2 or not size:
            continue
        windows.append((s0, s1))
        cap = {"win": "VÝHRA!", "lose": "PROHRA", "draw": "REMÍZA"}[res]
        fade = r"\fad(250,250)"
        # 2. 12.: přepracovaná karta – barevná hlavička s výsledkem (písmo Anton, odlesk), skóre ve dvou sloupcích
        # se jmény, obrázek se zaoblenými rohy a stínem, patička s vysíláním
        accent, deep = {"win": ("&H00B8FF&", "&H0086E0&"), "lose": ("&H805A3D&", "&H62412B&"),
                        "draw": ("&H988F8A&", "&H79706B&")}[res]          # #FFB800 / #3D5A80 / #8A8F98
        cx, hb = px + pw // 2, 196                       # střed, výška hlavičky
        ass.shape(s0, s1, px, py + 8, rrect(pw, ph, 22), "&H000000&", "&HC0&" if _L else "&H60&", layer=9,
                  extra=r"\blur14" + fade)               # měkký stín pod kartou
        clip = rf"\clip({px},{py},{px + pw},{py + hb})"
        if METAL:                                        # 15. 12.: karta jako deska z broušeného hliníku, hlavička
            # eloxovaná (výhra zlatá jako hlavička dárců, prohra modrá jako komentáře, remíza ocelová)
            tint = {"win": (255, 228, 160), "lose": (190, 212, 255), "draw": (214, 218, 224)}[res]
            ink = {"win": "&H005A8A&", "lose": "&HA84F1F&", "draw": "&H584F4A&"}[res]   # #8A5A00 / #1F4FA8 / #4A4F58
            body = (METAL_PANEL - 3, METAL_PANEL, METAL_PANEL + 4)
            ass.shape(s0, s1, px, py, rrect(pw, ph, 22), "&H7E746E&", layer=10, extra=fade)          # obrys
            ass.shape(s0, s1, px + 1, py + 1, rrect(pw - 2, ph - 2, 21), _ass_col(body), layer=10, extra=fade)
            ass.shape(s0, s1, px, py, rrect(pw, hb + 40, 22), _ass_col(tint), layer=10, extra=clip + fade)
            metal_stripes(ass, s0, s1, px, py, pw, ph, 22, 10, fade, int(b["finish"]))   # broušení
            ass.shape(s0, s1, px, py + hb - 3, rect(pw, 3), _ass_col(tuple(round(t * 0.62) for t in tint)),
                      layer=10, extra=fade)              # spodní hrana hlavičky
            ass.shape(s0, s1, px + 14, py + 2, rect(pw - 28, 1), "&HFFFFFF&", "&H50&", layer=10, extra=fade)   # lesk
            accent, deep = ink, ink
        else:
            ass.shape(s0, s1, px, py, rrect(pw, ph, 22), P_BORDER, layer=10, extra=fade)
            ass.shape(s0, s1, px + 1, py + 1, rrect(pw - 2, ph - 2, 21), P_FILL, layer=10, extra=fade)
            ass.shape(s0, s1, px, py, rrect(pw, hb + 40, 22), accent, layer=10, extra=clip + fade)
            steps = 12                                   # přechod do tmavší barvy dole (pruhy s rostoucím krytím)
            for k in range(steps):
                ass.shape(s0, s1, px, py + round(hb * k / steps), rect(pw, hb - round(hb * k / steps)), deep,
                          f"&H{255 - round(150 / steps):02X}&", layer=10, extra=clip + fade)
        sheen = f"m 0 0 l 70 0 l 10 {hb} l -60 {hb}"      # odlesk přejede přes hlavičku
        ass.add(s0, s0 + 1.4, "Shape", rf"{{\an7\move({px - 140},{py},{px + pw + 80},{py},250,1100)\p1\bord0\shad0"
                                       rf"\c&HFFFFFF&\1a&H90&\blur6{clip}}}{sheen}", 10)
        lab_c, cap_c, cap_sh = ("&HFFFFFF&", "&HFFFFFF&", rf"\shad3\4c{deep}\4a&H40&") if not METAL else \
            (ink, ink, r"\shad2\4c&HFFFFFF&\4a&H40&")     # ocel: ražené tmavé písmo s bílým odleskem
        ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{py + 44})\b1\fs17\fsp4\c{lab_c}\1a&H38&{fade}}}VÝSLEDEK DUELU", 11)
        ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{py + 108})\fn{ALERT_FONT}\fs92\fsp3\c{cap_c}"
                                rf"{cap_sh}{fade}\fscx60\fscy60\t(0,250,\fscx108\fscy108)"
                                rf"\t(250,450,\fscx100\fscy100)}}{cap}", 11)
        if res == "win":                                 # třpytky kolem nápisu
            star = "m 0 -14 b 2 -3 3 -2 14 0 b 3 2 2 3 0 14 b -2 3 -3 2 -14 0 b -3 -2 -2 -3 0 -14"
            for k, (dx, dy, sc) in enumerate(((-170, -38, 100), (168, -30, 70), (-150, 40, 60), (176, 44, 90), (128, -62, 50))):
                d0 = 300 + 220 * k
                ass.add(s0, s1, "Shape", rf"{{\an7\pos({cx + dx},{py + 118 + dy})\p1\bord0\shad0"
                                         rf"\c{'&H2AA6E8&' if METAL else '&HFFFFFF&'}"
                                         rf"\fscx{sc}\fscy{sc}\alpha&HFF&\t({d0},{d0 + 250},\alpha&H00&)"
                                         rf"\t({d0 + 600},{d0 + 1200},\alpha&H70&){fade}}}{star}", 11)
        # skóre: Adél | VS | soupeř
        mine, other = b["final"]
        y0 = py + hb
        cols = ((px + round(pw * 0.26), "ADÉLA", mine, "&H552CFE&"),
                (px + round(pw * 0.74), "@" + clean(b.get("opp") or "soupeř", 28), other, "&HF6B34F&"))
        best = max(mine, other)
        for x, label, val, col in cols:
            while text_w(label, 17, True) > pw * 0.42 and len(label) > 4:
                label = label[:-2] + "…" if not label.endswith("…") else label[:-2] + "…"
            ass.add(s0, s1, "Text", rf"{{\an5\pos({x},{y0 + 34})\b1\fs17\c{P_MUTED}{fade}}}{label}", 11)
            ass.add(s0, s1, "Text", rf"{{\an5\pos({x},{y0 + 82})\b1\fs52\c{col}{fade}}}{num(val)}", 11)
            if val == best and mine != other:            # vítěz má pod číslem proužek
                ass.shape(s0, s1, x - 30, y0 + 114, rrect(60, 5, 2.5), col, layer=11, extra=fade)
        ass.shape(s0, s1, cx - 21, y0 + 61, rrect(42, 42, 21), P_LINE, layer=11, extra=fade)
        ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{y0 + 82})\b1\fs16\c{P_MUTED}{fade}}}VS", 12)
        ass.shape(s0, s1, px + 24, y0 + 140, rect(pw - 48, 2), P_LINE, layer=11, extra=fade)
        # patička
        foot = " · ".join(x for x in ("Shopaholic Adel", live_label(ass, short=True)) if x)
        ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{py + ph - 30})\b1\fs16\fsp2\c{P_FAINT}{fade}}}{foot}", 11)
        if b.get("cut"):                                 # předčasný konec: vlastní řádek nad patičkou (nevejde se vedle)
            ass.add(s0, s1, "Text", rf"{{\an5\pos({cx},{py + ph - 54})\b1\fs16\fsp1\c{accent}{fade}}}"
                                    "Duel ukončen předčasně", 11)
        bx, by, bw, bh = px + 28, py + 196 + 168, pw - 56, ph - 196 - 168 - 74
        k = min(bw / size[0], bh / size[1])
        dw, dh = even(size[0] * k), even(size[1] * k)
        ix, iy = bx + (bw - dw) // 2, by + (bh - dh) // 2
        ass.shape(s0, s1, ix, iy + 6, rrect(dw, dh, 16), "&H000000&", "&HB0&" if _L else "&H50&", layer=11,
                  extra=r"\blur10" + fade)               # stín pod obrázkem
        ass.asset_spans.setdefault(pick, []).append((s0 + 0.15, s1 - 0.15, ix, iy, dw, dh))
    if ass.pics:
        ass.pics.cut(windows)                            # profilovky žebříčku pod kartou schovat
    if ass.xm_l:
        ass.xm_l.cut(windows, only="xcap")               # sněhová čepice přes kartu ne (věnec kolem zůstává)


def live_label(ass: Ass, short: bool = False) -> str:
    """„2. 12. 2026 · LIVE č. 2“ – datum a kolikáté vysílání toho dne (3. 12.: pořadí od začátku nikoho nezajímá).
    short = datum bez roku (patička karty duelu)."""
    st = ass.stamp
    when = (f"{st.day}. {st.month}." + ("" if short else f" {st.year}")) if st else ""
    no = (ass.stats or {}).get("day_no")
    return " · ".join(x for x in (when, f"LIVE č. {no}" if no else "") if x)


_XCHAIN = {}


def xmas_chain_img(geo: "Geo"):
    """16. 12.: prověšený věnec mezi panely (jeden obrázek přes celý snímek, kreslí se jednou)."""
    key = (geo.cw, geo.ch, geo.board, geo.panel)
    if key not in _XCHAIN:
        _XCHAIN[key] = xmas.chain(geo.cw, geo.ch, geo.board[0] + geo.board[2] - 6, geo.panel[0] + 6,
                                  geo.board[1] + 10, XMAS_CHAIN_SAG)
    return _XCHAIN[key]


def build_xmas_decor(ass: Ass, until: float) -> None:
    """9. 12.: vánoční výzdoba panelů (xmas.py) – věnce kolem žebříčku i komentářů, mašle, baňky, sněhové čepice
    pod nadpisy, vločky v mezerách, časová osa jako lízátko. Dvě obrázkové vrstvy (vlevo / vpravo od videa),
    každá jeden stav po celé video – závěrečná karta je vyřízne."""
    geo = ass.geo
    margin = 30
    col0, col1 = geo.col
    try:
        ass.xm_l = Pics((0, 0, col0, geo.ch), "xml")
        ass.xm_r = Pics((col1, 0, geo.cw - col1, geo.ch), "xmr")
        if XMAS_VIDEO_SNOW:                              # 16. 12. (Jakub): sníh i na horní hraně okna vysílání
            ass.xm_v = Pics((col0, 0, col1 - col0, geo.ch), "xmv")
            caps: dict = {}

            def cap_img(w_: int):
                if w_ not in caps:
                    c = xmas.Canvas(w_ + 12, 40, seed=w_)
                    c.snow_cap(0, w_ + 12, 16, 11)
                    caps[w_] = c.image(shadow=0.25)
                return caps[w_]
            for s_, e_, (vx, vy, vw, vh) in geo.spans(until):
                if e_ - s_ > 0.05:
                    ass.xm_v.image(max(s_, -1.0), e_, vx - 6, max(0, vy - 14), ("xsn", vw), lambda w_=vw: cap_img(w_))
        if XMAS_CHAIN and geo.board and geo.panel:      # 16. 12. (Jakub): u jednoduchého vysílání věnec přes obraz
            hh = round(geo.board[1] + 10 + XMAS_CHAIN_SAG + 14 * 4)
            ass.xm_c = Pics((col0, 0, col1 - col0, hh), "xmc")
            for s_, e_, (vx, vy, vw, vh) in geo.spans(until):
                if vh > vw * 1.3 and e_ - s_ > 0.05:     # celé video na výšku (ne výřez duelu / co-hostu)
                    ass.xm_c.image(max(s_, -1.0), e_, col0, 0, ("xch", 0),
                                   lambda: xmas_chain_img(geo).crop((col0, 0, col1, hh)))
        avoid = [geo.board, geo.panel, (col0, 0, col1 - col0, geo.ch)]
        flakes = xmas.flakes_layer(geo.cw, geo.ch, avoid)
        ass.xm_l.image(-1, until, 0, 0, ("xfl", 0), lambda: flakes.crop((0, 0, col0, geo.ch)))
        ass.xm_r.image(-1, until, col1, 0, ("xfl", 1), lambda: flakes.crop((col1, 0, geo.cw, geo.ch)))
        bx, by, bw, bh = geo.board
        ass.xm_l.image(-1, until, bx - margin, by - margin, ("xfr", 0),
                       lambda: xmas.panel_frame(geo.board, margin, seed=7), z=1)
        board_caps = [by + 68 - HEAD_D] + ass.board_lines
        for y in board_caps:                             # sněhové čepice zvlášť (pod kartou duelu se schovají)
            c = xmas.Canvas(bw - 8, 30, seed=5 + y)
            c.snow_cap(0, bw - 8, 18, 8)
            img = c.image(shadow=0.25)
            ass.xm_l.image(-1, until, bx + 4, y - 18, ("xcap", y), lambda img=img: img, z=2)
        px, py, pw, ph = geo.panel
        ass.xm_r.image(-1, until, px - margin, py - margin, ("xfr", 1),
                       lambda: xmas.panel_frame(geo.panel, margin, seed=8), z=1)
        c = xmas.Canvas(pw - 8, 30, seed=9)
        c.snow_cap(0, pw - 8, 18, 8)
        cap_r = c.image(shadow=0.25)
        ass.xm_r.image(-1, until, px + 4, py + 68 - HEAD_D - 18, ("xcapr", 0), lambda: cap_r, z=2)
        if ass.bar_rect:                                 # lízátko: bílé šikmé pruhy přes celou osu (na šedé skoro
            x0, y0, w, h = ass.bar_rect                  # nevidět, na červené výplni červeno-bílé); ikonky nad tím
            from PIL import Image, ImageDraw
            st = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d = ImageDraw.Draw(st)
            for x in range(-h * 2, w + h * 2, 16):
                d.polygon([(x, h), (x + 8, h), (x + 8 + h, 0), (x + h, 0)], fill=(255, 255, 255, 170))
            m = Image.new("L", (w, h), 0)
            ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, h - 1], radius=h // 2, fill=255)
            st.putalpha(Image.composite(st.split()[3], Image.new("L", (w, h), 0), m))
            ass.xm_r.image(-1, until, x0, y0, ("xbar", 0), lambda: st, z=3)
    except Exception as ex:                              # bez Pillow → bez výzdoby, video se vyrobí dál
        print(f"Vánoční výzdoba nejde ({type(ex).__name__}: {ex})")
        ass.xm_l = ass.xm_r = None


INTRO_STYLE = os.getenv("OVERLAY_INTRO", "sklo").strip().lower()   # 10. 12.: card (tmavá karta) / sklo (matné sklo) / classic (pruh)


def build_intro_card(ass: Ass) -> None:
    """10. 12.: úvod jako slavnostní karta přes střed obrazu – ztmavení celého snímku, tmavě modrá karta se zlatým
    okrajem a stínem, světelný odlesk přes kartu, štítek LIVE s blikající tečkou, nadpis GALERIE HANBY (Anton),
    zlatá linka, Shopaholic Adel, datum a odkaz na web; kolem stoupají zlaté jiskry."""
    import random as _r
    (rx, ry, rw, rh), _ = ass.geo.at(0.5)
    cw_, ch_ = ass.geo.cw, ass.geo.ch
    k = ch_ / 1080                                       # návrh pro výstup 1920×1080
    cx, cy = rx + rw // 2, ry + round(rh * 0.46)
    W, H, R = round(760 * k), round(430 * k), round(30 * k)
    x0, y0 = cx - W // 2, cy - H // 2
    s0, s1 = 0.3, 0.3 + INTRO_LEN
    fad = r"\fad(350,550)"
    ms = lambda t: round(t * 1000)
    # ztmavení celého snímku (panely na začátku stejně prázdné)
    ass.shape(s0, s1, 0, 0, rect(cw_, ch_), "&H1A0E0A&", "&H60&", layer=12, extra=r"\fad(300,600)")
    # stín a karta: svislý přechod #23345A → #0F1728 (pruhy s \clip jako u hlaviček)
    ass.shape(s0, s1, x0 + 6 * k, y0 + 22 * k, rrect(W - 12 * k, H, R), "&H000000&", "&H70&", layer=12,
              extra=r"\blur20" + fad)
    glass = INTRO_STYLE == "sklo"
    if glass:                                            # matné sklo: pod kartou rozmazané video (ffmpeg, viz
        ass.geo.blurs = getattr(ass.geo, "blurs", []) + [(x0, y0, W, H, R, s0, s1)]   # compose_graph), přes něj bílá
        ass.shape(s0, s1, x0, y0, rrect(W, H, R), "&HFFFFFF&", "&H6C&", layer=12, extra=fad)
        ass.shape(s0, s1, x0, y0, rrect(W, H, R), "&HFFFFFF&", "&HFF&", layer=13,
                  extra=rf"\bord{2 * k:.1f}\3c&HFFFFFF&\3a&H30&{fad}")
    else:
        top, bot = (0x23, 0x34, 0x5A), (0x0F, 0x17, 0x28)
        n = 14
        for i in range(n):
            ya, yb = y0 + H * i / n, y0 + H * (i + 1) / n + 1
            ass.shape(s0, s1, x0, y0, rrect(W, H, R), _ass_col(_mix(top, bot, i / (n - 1))), layer=12,
                      extra=rf"{fad}\clip({x0},{ya:.1f},{x0 + W},{yb:.1f})")
        # zlatý okraj (obrys)
        ass.shape(s0, s1, x0, y0, rrect(W, H, R), "&HFFFFFF&", "&HFF&", layer=13,
                  extra=rf"\bord{2.2 * k:.1f}\3c&H4AC8F2&\3a&H10&{fad}")
    c_title = "&H4A2A1B&" if glass else "&HFFFFFF&"     # sklo: tmavě modrý text, tmavší zlatá
    c_gold = "&H4A2A1B&" if glass else GOLD             # sklo: Shopaholic Adel a web tmavě modře (zlatá nebyla čitelná)
    c_date = "&H6B5A4A&" if glass else "&HE6DCD2&"
    # jemná světlá linka nahoře uvnitř
    ass.shape(s0, s1, x0 + R, y0 + 3 * k, rect(W - 2 * R, max(1, round(1.5 * k))), "&HFFFFFF&", "&HC8&", layer=13,
              extra=fad)
    # světelný odlesk přejede kartou (šikmý pruh, jen uvnitř karty)
    sw, t_sw = round(120 * k), 0.75
    ass.add(s0 + t_sw, s0 + t_sw + 1.0, "Shape",
            rf"{{\an7\move({x0 - sw * 2},{y0},{x0 + W + sw},{y0},0,1000)\p1\bord0\shad0\c&HFFFFFF&\1a&HC8&"
            rf"\blur{10 * k:.0f}\clip({x0},{y0},{x0 + W},{y0 + H})}}m {sw * 0.6:.0f} 0 l {sw * 1.6:.0f} 0 "
            rf"l {sw:.0f} {H} l 0 {H}", 14)
    # štítek LIVE (červená pilulka, blikající bílá tečka) + datum / kolikáté vysílání
    lab = live_label(ass)
    parts_ = [x.strip() for x in lab.split("·")] if lab else []
    when = next((x for x in parts_ if not x.upper().startswith("LIVE")), "")
    num = next((x[4:].strip() for x in parts_ if x.upper().startswith("LIVE")), "")
    pill_t = "LIVE" + (f"  {num}" if num else "")
    pf = round(22 * k)
    pw_ = inter_w(pill_t, pf, "Inter-ExtraBold.otf") + round(52 * k)
    ph_ = round(38 * k)
    py_ = y0 + round(42 * k)
    ass.shape(s0 + 0.15, s1, cx - pw_ / 2, py_, rrect(pw_, ph_, ph_ / 2), "&H5539FF&", layer=13, extra=fad)
    dot = round(5 * k)
    ass.add(s0 + 0.15, s1, "Shape", rf"{{\an7\pos({cx - pw_ / 2 + 15 * k:.0f},{py_ + ph_ / 2 - dot:.0f})\p1\bord0\shad0"
                                    rf"\c&HFFFFFF&{fad}"
                                    + "".join(rf"\t({q * 700},{q * 700 + 350},\1a&HB0&)\t({q * 700 + 350},{q * 700 + 700},\1a&H00&)"
                                              for q in range(7))
                                    + rf"}}{rrect(2 * dot, 2 * dot, dot)}", 14)
    ass.add(s0 + 0.15, s1, "Text", rf"{{\an4\pos({cx - pw_ / 2 + 30 * k:.0f},{py_ + ph_ / 2:.0f})\fnInter\b800\fs{pf}"
                                   rf"\fsp1\c&HFFFFFF&\bord0\shad0{fad}}}{pill_t}", 14)
    # nadpis: najede zespodu a zaostří
    ty = y0 + round(160 * k)
    ass.add(s0 + 0.2, s1, "Text", rf"{{\an5\move({cx},{ty + 26 * k:.0f},{cx},{ty},0,450)\fn{ALERT_FONT}\fs{round(96 * k)}"
                                  rf"\fsp{4 * k:.0f}\c{c_title}\bord0\shad{0 if glass else 3 * k:.0f}\4c&H000000&\4a&H70&"
                                  rf"\blur3\t(0,450,\blur0){fad}}}GALERIE HANBY", 14)
    # zlatá linka roste od středu, uprostřed kosočtverec
    ly = y0 + round(232 * k)
    lw_ = round(300 * k)
    for side in (-1, 1):
        an = 6 if side < 0 else 4
        ass.add(s0 + 0.55, s1, "Shape", rf"{{\an{an}\pos({cx + side * 14 * k:.0f},{ly})\p1\bord0\shad0\c&H4AC8F2&"
                                        rf"\fscx0\t(0,500,\fscx100){fad}}}m 0 0 l {lw_ // 2} 0 l {lw_ // 2} {max(2, round(2 * k))} "
                                        rf"l 0 {max(2, round(2 * k))}", 14)
    d_ = round(7 * k)
    ass.add(s0 + 0.55, s1, "Shape", rf"{{\an5\pos({cx},{ly + 1})\p1\bord0\shad0\c&H4AC8F2&\frz45{fad}}}"
                                    rf"m 0 0 l {d_} 0 l {d_} {d_} l 0 {d_}", 14)
    # Shopaholic Adel, datum, web
    ass.add(s0 + 0.7, s1, "Text", rf"{{\an5\pos({cx},{ly + round(44 * k)})\fnInter\b700\fs{round(38 * k)}"
                                  rf"\c{c_gold}\bord0\shad0{fad}}}Shopaholic Adel", 14)
    if when:
        ass.add(s0 + 0.85, s1, "Text", rf"{{\an5\pos({cx},{ly + round(88 * k)})\fnInter\fs{round(25 * k)}"
                                       rf"\c{c_date}\bord0\shad0{fad}}}{when}", 14)
    site = clean(WATERMARK, 60)
    if site:
        sf = round(22 * k)
        sw2 = inter_w(site, sf, "Inter-SemiBold.otf") + round(40 * k)
        sy = y0 + H - round(46 * k)
        ass.shape(s0 + 1.0, s1, cx - sw2 / 2, sy - round(18 * k), rrect(sw2, round(36 * k), round(18 * k)),
                  "&H4AC8F2&", "&HD8&", layer=13, extra=rf"\bord{1.2 * k:.1f}\3c&H4AC8F2&\3a&H60&{fad}")
        ass.add(s0 + 1.0, s1, "Text", rf"{{\an5\pos({cx},{sy})\fnInter\b600\fs{sf}\c{c_gold}\bord0\shad0{fad}}}{site}", 14)
    # zlaté jiskry stoupají kolem karty
    rnd = _r.Random(11)
    for _ in range(34):
        t0_ = s0 + rnd.uniform(0.2, INTRO_LEN - 1.4)
        dur = rnd.uniform(1.2, 2.2)
        side = rnd.choice((-1, 1))
        x = cx + side * rnd.uniform(W * 0.30, W * 0.62)
        y = cy + rnd.uniform(-H * 0.35, H * 0.55)
        r_ = rnd.uniform(2.0, 4.5) * k
        a_ = rnd.choice(("&H20&", "&H40&", "&H60&"))
        ass.add(t0_, t0_ + dur, "Shape", rf"{{\an5\move({x:.0f},{y:.0f},{x + rnd.uniform(-20, 20) * k:.0f},"
                                         rf"{y - rnd.uniform(90, 170) * k:.0f})\p1\bord0\shad0\c&H7AE0FF&\1a{a_}"
                                         rf"\blur{r_ * 0.6:.1f}\fad(250,500)}}{rrect(2 * r_, 2 * r_, r_)}", 13)
    if ass.xmas:                                         # vánočně: nápis nad kartou, výzdoba panelů až po úvodu
        for xm in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c):
            if xm:
                xm.cut([(-10.0, s1 - 0.25)])
        ass.add(s0 + 0.2, s1, "Shadowed", rf"{{\an5\pos({cx},{y0 - round(34 * k)})\fn{ALERT_FONT}\fs{round(40 * k)}\fsp3"
                                          rf"\c&H3C3CE6&\fad(400,500)}}VESELÉ VÁNOCE", 14)


def build_intro_glass(ass: Ass) -> None:
    """10. 12.: úvod ve stejném stylu jako skleněný závěr – celý snímek rozmazaný s tmavým nádechem, uprostřed štítek
    LIVE, velký nadpis GALERIE HANBY (Anton), zlatá linka, Shopaholic Adel, skleněná pilulka s datem, odkaz na web
    zlatě; kolem stoupají zlaté jiskry. Karta je ve zvláštních titulcích nad rozmazáním (outro.ass)."""
    import random as _r
    cw_, ch_ = ass.geo.cw, ass.geo.ch
    cx, cy = cw_ // 2, ch_ // 2
    s0, s1 = 0.3, 0.3 + INTRO_LEN
    NAVY = "&H4A2A1B&"
    ass.geo.blurs = getattr(ass.geo, "blurs", []) + [(0, 0, cw_, ch_, 0, s0, s1 + 0.3, True)]
    for layer in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c, ass.pics, ass.tl, ass.cm, ass.gb):   # obrázky by ležely přes rozmazání
        if layer is not None and hasattr(layer, "cut"):
            layer.cut([(-10.0, s1 - 0.2)])
    main_lines, ass.lines = ass.lines, []
    try:
        fad = r"\fad(350,550)"
        ass.shape(s0, s1, 0, 0, rect(cw_, ch_), "&H2A1A10&", "&H58&", layer=20, extra=r"\fad(400,600)")
        if METAL:                                        # 15. 12.: ocel – deska z broušeného hliníku pod nápisy
            metal_plate_ass(ass, s0, s1, cx - 520, cy - 235, 1040, 560, 30, 21, fad, 17)
        T_TITLE = r"\c&H38302B&\bord0\shad2\4c&HFFFFFF&\4a&H30&" if METAL else \
            r"\c&HFFFFFF&\bord0\shad4\4c&H000000&\4a&H80&"
        T_SUB = r"\c&H005A8A&\bord0\shad1\4c&HFFFFFF&\4a&H60&" if METAL else r"\c&HFFFFFF&\bord0\shad1\4a&HA0&"
        T_SITE = r"\c&H005A8A&\bord0\shad1\4c&HFFFFFF&\4a&H60&" if METAL else r"\c&H6BD6FF&\bord0\shad1\4a&HA0&"
        # štítek LIVE (červená pilulka, blikající tečka)
        lab = live_label(ass)
        parts_ = [x.strip() for x in lab.split("·")] if lab else []
        when = next((x for x in parts_ if not x.upper().startswith("LIVE")), "")
        num_ = next((x[4:].strip() for x in parts_ if x.upper().startswith("LIVE")), "")
        pill_t = "LIVE" + (f"  {num_}" if num_ else "")
        pf, ph_ = 24, 44
        pw_ = inter_w(pill_t, pf, "Inter-ExtraBold.otf") + 3 * len(pill_t) + 60
        py_ = cy - 190
        ass.shape(s0 + 0.1, s1, cx - pw_ / 2, py_, rrect(pw_, ph_, ph_ / 2), "&H5539FF&", layer=21, extra=fad)
        dot = 6
        ass.add(s0 + 0.1, s1, "Shape", rf"{{\an7\pos({cx - pw_ / 2 + 18:.0f},{py_ + ph_ / 2 - dot:.0f})\p1\bord0\shad0"
                                       rf"\c&HFFFFFF&{fad}"
                                       + "".join(rf"\t({q * 700},{q * 700 + 350},\1a&HB0&)\t({q * 700 + 350},{q * 700 + 700},\1a&H00&)"
                                                 for q in range(7))
                                       + rf"}}{rrect(2 * dot, 2 * dot, dot)}", 22)
        ass.add(s0 + 0.1, s1, "Text", rf"{{\an4\pos({cx - pw_ / 2 + 36:.0f},{py_ + ph_ / 2:.0f})\fnInter\b800\fs{pf}"
                                      rf"\fsp3\c&HFFFFFF&\bord0\shad0{fad}}}{pill_t}", 22)
        # nadpis
        ty = cy - 70
        ass.add(s0 + 0.2, s1, "Text", rf"{{\an5\move({cx},{ty + 30},{cx},{ty},0,500)\fn{ALERT_FONT}\fs140\fsp6"
                                      rf"{T_TITLE}\blur4\t(0,500,\blur0){fad}}}GALERIE HANBY", 22)
        # zlatá linka s kosočtvercem
        ly = cy + 22
        for side in (-1, 1):
            an = 6 if side < 0 else 4
            ass.add(s0 + 0.55, s1, "Shape", rf"{{\an{an}\pos({cx + side * 16},{ly})\p1\bord0\shad0\c&H4AC8F2&"
                                            rf"\fscx0\t(0,500,\fscx100){fad}}}m 0 0 l 200 0 l 200 3 l 0 3", 22)
        ass.add(s0 + 0.55, s1, "Shape", rf"{{\an5\pos({cx},{ly + 1})\p1\bord0\shad0\c&H4AC8F2&\frz45{fad}}}"
                                        rf"m 0 0 l 9 0 l 9 9 l 0 9", 22)
        ass.add(s0 + 0.7, s1, "Text", rf"{{\an5\pos({cx},{ly + 56})\fnInter\b700\fs46{T_SUB}"
                                      rf"{fad}}}Shopaholic Adel", 22)
        # skleněná pilulka s datem
        if when:
            df = 28
            dw = inter_w(when, df, "Inter-Bold.otf") + 64
            dy = ly + 104
            ass.shape(s0 + 0.85, s1, cx - dw / 2 + 3, dy + 8, rrect(dw - 6, 52, 26), "&H000000&", "&HA0&", layer=21,
                      extra=r"\blur10" + fad)
            ass.shape(s0 + 0.85, s1, cx - dw / 2, dy, rrect(dw, 52, 26), "&HFFFFFF&", "&H50&", layer=21, extra=fad)
            ass.shape(s0 + 0.85, s1, cx - dw / 2, dy, rrect(dw, 52, 26), "&HFFFFFF&", "&HFF&", layer=21,
                      extra=r"\bord1.6\3c&HFFFFFF&\3a&H20&" + fad)
            ass.add(s0 + 0.85, s1, "Text", rf"{{\an5\pos({cx},{dy + 26})\fnInter\b700\fs{df}\c{NAVY}\bord0\shad0{fad}}}{when}", 22)
        site = clean(WATERMARK, 60)
        if site:
            ass.add(s0 + 1.0, s1, "Text", rf"{{\an5\pos({cx},{ly + 222})\fnInter\b800\fs34{T_SITE}"
                                          rf"{fad}}}{site}", 22)
        # zlaté jiskry
        rnd = _r.Random(11)
        for _ in range(40):
            t0_ = s0 + rnd.uniform(0.2, INTRO_LEN - 1.4)
            dur = rnd.uniform(1.3, 2.3)
            x = cx + rnd.choice((-1, 1)) * rnd.uniform(260, 620)
            y = cy + rnd.uniform(-220, 260)
            r_ = rnd.uniform(2.0, 4.5)
            a_ = rnd.choice(("&H20&", "&H40&", "&H60&"))
            ass.add(t0_, t0_ + dur, "Shape", rf"{{\an5\move({x:.0f},{y:.0f},{x + rnd.uniform(-20, 20):.0f},"
                                             rf"{y - rnd.uniform(90, 170):.0f})\p1\bord0\shad0\c&H7AE0FF&\1a{a_}"
                                             rf"\blur{r_ * 0.6:.1f}\fad(250,500)}}{rrect(2 * r_, 2 * r_, r_)}", 21)
        if ass.xmas:
            ty_ = (cy - 235 - 36) if METAL else (py_ - 48)  # 16. 12.: u oceli nad deskou (jinak přes její horní hranu)
            st_ = (r"\fs58\fsp5\c&H3A2FE8&\bord2.2\3c&HFFFFFF&\3a&H20&\shad3\4c&H000000&\4a&H60&" if METAL
                   else r"\fs44\fsp4\c&H5050F0&\bord0\shad2\4a&H80&")   # 16. 12.: u oceli výraznější
            ass.add(s0 + 0.2, s1, "Text", rf"{{\an5\pos({cx},{ty_ - (8 if METAL else 0)})\fn{ALERT_FONT}{st_}"
                                          rf"{fad}}}VESELÉ VÁNOCE", 22)
    finally:
        ass.post_lines, ass.lines = getattr(ass, "post_lines", []) + ass.lines, main_lines


def build_intro(ass: Ass, stamp: datetime | None) -> None:
    """První díl: na začátku titulek přes video (název, Adél, datum)."""
    if INTRO_STYLE == "sklo":
        build_intro_glass(ass)
        return
    if INTRO_STYLE == "card":
        build_intro_card(ass)
        return
    (rx, ry, rw, rh), _ = ass.geo.at(0.5)
    u = ass.u
    cx, cy = rx + rw // 2, ry + round(rh * 0.42)
    s0, s1 = 0.3, 0.3 + INTRO_LEN
    # černý pruh přes celou šířku výstupu (i přes panely), dole stejný okraj jako nahoře (2. 12.)
    ass.shape(s0, s1, 0, cy - round(150 * u), rect(ass.geo.cw, round(360 * u)), "&H000000&", "&H58&", layer=12,
              extra=r"\fad(300,500)")
    sub = live_label(ass) or "LIVE"
    ass.add(s0, s1, "Big", rf"{{\an5\pos({cx},{cy - round(40 * u)})\fs{round(78*u)}\fad(300,500)"
                           rf"\fscx70\fscy70\t(0,350,\fscx100\fscy100)}}GALERIE HANBY", 13)
    ass.add(s0, s1, "Shadowed", rf"{{\an5\pos({cx},{cy + round(30 * u)})\b1\fs{round(36*u)}\c{GOLD}\fad(400,500)}}"
                                "Shopaholic Adel", 13)
    ass.add(s0, s1, "Shadowed", rf"{{\an5\pos({cx},{cy + round(80 * u)})\fs{round(28*u)}\fad(500,500)}}{sub}", 13)
    site = clean(WATERMARK, 60)
    if site:                                             # odkaz na web hned v úvodu
        ass.add(s0 + 0.3, s1, "Shadowed", rf"{{\an5\pos({cx},{cy + round(124 * u)})\b1\fs{round(30*u)}\c{GOLD}\fad(500,500)}}{site}", 13)
    if ass.xmas:                                         # 9. 12.: věnce podél pruhu a „Veselé Vánoce“
        for xm in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c):                  # výzdoba panelů by ležela přes pruh → naskočí až po úvodu
            if xm:
                xm.cut([(-10.0, s1 - 0.25)])
        ass.add(s0 + 0.2, s1, "Shadowed", rf"{{\an5\pos({cx},{cy - round(108 * u)})\fn{ALERT_FONT}\fs{round(34*u)}\fsp3"
                                          rf"\c&H3C3CE6&\fad(400,500)}}VESELÉ VÁNOCE", 13)
        try:
            top_y, bot_y = cy - round(150 * u), cy + round(210 * u)
            th = max(10, round(16 * u))
            g_top = xmas.strip(ass.geo.cw, thick=th, baubles=9, seed=21)
            g_bot = xmas.strip(ass.geo.cw, thick=th, bows=False, seed=22)
            ass.fx.image(s0 + 0.15, s1 - 0.3, 0, top_y - round(th * 1.5), ("xin", 0), lambda: g_top, z=4)
            ass.fx.image(s0 + 0.15, s1 - 0.3, 0, bot_y - round(th * 1.5), ("xin", 1), lambda: g_bot, z=4)
        except Exception as ex:
            print(f"Vánoční úvod bez věnců ({type(ex).__name__}: {ex})")


OUTRO_STYLE = os.getenv("OVERLAY_OUTRO", "sklo").strip().lower()   # 10. 12.: classic (tmavá) / sklo (matné sklo)


def build_outro_glass(ass: Ass, start: float, end: float) -> None:
    """10. 12.: závěrečná karta jako matné sklo – rozmazaný poslední snímek (celý obraz) s tmavým nádechem, přes něj
    nadpis, tři skleněné karty top dárců (1. vyšší uprostřed, barevný pruh medaile nahoře), skleněné dlaždice
    se součty, rekord, odkaz na web a YouTube. Text na skle tmavě modrý (zlatá na skle není čitelná)."""
    cw, ch = ass.geo.cw, ass.geo.ch
    cx = cw // 2
    NAVY, GREYT = "&H4A2A1B&", "&H7A6A5E&"
    ass.geo.blurs = getattr(ass.geo, "blurs", []) + [(0, 0, cw, ch, 0, start, None, True)]   # přes panely, do konce
    for layer in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c, ass.pics, ass.tl, ass.cm, ass.gb):   # obrázky by ležely přes rozmazání
        if layer is not None and hasattr(layer, "cut"):
            layer.cut([(start + 0.15, start + 10 ** 6)])
    main_lines, ass.lines = ass.lines, []                # karta do zvláštních titulků (outro.ass) nad rozmazáním
    try:
        _outro_glass_body(ass, start, end, cw, ch, cx, NAVY, GREYT)
    finally:
        ass.post_lines, ass.lines = getattr(ass, "post_lines", []) + ass.lines, main_lines


def _outro_glass_body(ass: Ass, start: float, end: float, cw: int, ch: int, cx: int, NAVY: str, GREYT: str) -> None:
    fade = lambda d: rf"\fad({d},400)"
    ass.shape(start, end + 1, 0, 0, rect(cw, ch), "&H2A1A10&", "&H58&", layer=20, extra=r"\fad(500,0)")   # nádech
    ass.add(start, end, "Text", rf"{{\an5\move({cx},120,{cx},100,0,500)\fn{ALERT_FONT}\fs100\fsp5\c&HFFFFFF&\bord0"
                                rf"\shad3\4c&H000000&\4a&H80&{fade(500)}}}GALERIE HANBY", 21)
    sub = " · ".join(x for x in ("Shopaholic Adel", live_label(ass) or "LIVE") if x)
    if ass.xmas:
        sub = r"{\c&H6B6BFF&\b700}Veselé Vánoce{\b400\c&HF0E6DC&} · " + sub
    ass.add(start + 0.15, end, "Text", rf"{{\an5\pos({cx},172)\fnInter\fs30\c&HF0E6DC&\bord0\shad1\4a&HA0&{fade(600)}}}{sub}", 21)

    def glass(t0: float, x: float, y: float, w: float, h: float, r: float, layer: int = 21) -> None:
        if METAL:                                        # 15. 12.: ocel – karty z broušeného hliníku
            metal_plate_ass(ass, t0, end, x, y, w, h, r, layer, fade(300), round(x * 7 + y))
            return
        ass.shape(t0, end, x + 4, y + 14, rrect(w - 8, h, r), "&H000000&", "&HA0&", layer=layer, extra=r"\blur14" + fade(300))
        ass.shape(t0, end, x, y, rrect(w, h, r), "&HFFFFFF&", "&H50&", layer=layer, extra=fade(300))
        ass.shape(t0, end, x, y, rrect(w, h, r), "&HFFFFFF&", "&HFF&", layer=layer,
                  extra=r"\bord1.6\3c&HFFFFFF&\3a&H20&" + fade(300))

    # štítek sekce
    lab = "TOP DÁRCI VYSÍLÁNÍ"
    lw_ = inter_w(lab, 20, "Inter-ExtraBold.otf") + 3 * len(lab) + 56   # + mezery mezi písmeny (\fsp3)
    ass.shape(start + 0.3, end, cx - lw_ / 2, 218, rrect(lw_, 40, 20), "&HFFFFFF&", "&H30&", layer=21, extra=fade(300))
    ass.add(start + 0.3, end, "Text", rf"{{\an5\pos({cx},238)\fnInter\b800\fs20\fsp3\c{NAVY}\bord0\shad0{fade(300)}}}{lab}", 22)
    top = sorted(ass.totals_final.values(), key=lambda d: (-d["coins"], d["first"]))[:3]
    cwid = 330
    slots = {1: (cx, 282, 394, 170), 2: (cx - 370, 322, 354, 140), 3: (cx + 370, 322, 354, 140)}   # střed x, y, výška, fotka
    for rank, d in enumerate(top, 1):
        x, y, h, sz = slots[rank]
        s0 = start + 0.45 + 0.22 * (3 - rank)
        medal_bg, medal_fg = MEDALS[rank]
        glass(s0, x - cwid / 2, y, cwid, h, 26)
        ass.shape(s0, end, x - cwid / 2 + 26, y + 8, rect(cwid - 52, 5), medal_bg, layer=22, extra=fade(300))   # pruh medaile
        ay = y + 34
        ass.shape(s0, end, x - sz / 2 - 6, ay - 6, rrect(sz + 12, sz + 12, (sz + 12) / 2), medal_bg, layer=22, extra=fade(250))
        col = AVATAR_COLORS[sum(map(ord, d["key"])) % len(AVATAR_COLORS)]
        ass.shape(s0, end, x - sz / 2, ay, rrect(sz, sz, sz / 2), col, layer=23, extra=fade(250))
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{ay + sz // 2})\b1\fs{round(sz * 0.42)}\c&HFFFFFF&{fade(250)}}}{initial(d['who'])}", 24)
        photo = ass.avatars.get(d["key"])
        if photo is not None:
            ass.fx.avatar(s0, end - 0.3, x - sz // 2, ay, d["key"], photo, sz, z=3, pop=True)
        if rank == 1 and ass.xmas:
            try:
                hw = round(sz * 0.7)
                hat = xmas.santa_hat(hw)
                ass.fx.image(s0 + 0.25, end - 0.3, x - xmas.HAT_DX * hw, ay + round(sz * 0.06) - xmas.HAT_DY * hw,
                             ("xhat", hw), lambda: hat, z=4)
            except Exception as ex:
                print(f"Čepice Santy nejde ({type(ex).__name__}: {ex})")
        bdg = 46                                          # odznak s pořadím vpravo dole u fotky
        bx_, by_ = x + sz * 0.33, ay + sz * 0.80
        ass.shape(s0 + 0.2, end, bx_ - bdg / 2, by_ - bdg / 2, rrect(bdg, bdg, bdg / 2), medal_bg, layer=25,
                  extra=r"\bord3\3c&HFFFFFF&" + fade(250))
        ass.add(s0 + 0.2, end, "Text", rf"{{\an5\pos({bx_:.0f},{by_:.0f})\fnInter\b800\fs26\c{medal_fg}\bord0\shad0{fade(250)}}}{rank}", 26)
        ny = ay + sz + 44
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{ny})\fnInter\b700\fs32\c{NAVY}\bord0\shad0{fade(250)}}}{clean(d['who'], 18)}", 24)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{ny + 44})\fnInter\b800\fs34\c{NAVY}\bord0\shad0{fade(250)}}}"
                                 rf"{num(d['coins'])} {{\b500\fs24\c{GREYT}}}{coins_word(d['coins'])}", 24)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{ny + 82})\fnInter\fs23\c{GREYT}\bord0\shad0{fade(250)}}}{kc(d['coins'])}", 24)
    total = sum(d["coins"] for d in ass.totals_final.values())
    donors = len(ass.totals_final)
    tiles = [(num(total), coins_word(total) + f" · {kc(total)}"), (num(donors), cz(donors, "dárce", "dárci", "dárců"))]
    if ass.new_ids:
        nn = len(ass.new_ids)
        tiles.append((num(nn), cz(nn, "nováček", "nováčci", "nováčků")))
    w = sum(1 for b in ass.battle_results if b["won"] is True)
    l = sum(1 for b in ass.battle_results if b["won"] is False)
    if w or l:
        tiles.append((f"{w} : {l}", "duely"))
    tw, gap, ty, th = 260, 26, 740, 112
    x0 = cx - (len(tiles) * tw + (len(tiles) - 1) * gap) // 2
    for i, (val, lab) in enumerate(tiles):
        s0 = start + 1.2 + 0.15 * i
        x = x0 + i * (tw + gap)
        glass(s0, x, ty, tw, th, 18)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x + tw // 2},{ty + 44})\fnInter\b800\fs42\c{NAVY}\bord0\shad0{fade(250)}}}{val}", 23)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x + tw // 2},{ty + 86})\fnInter\fs22\c{GREYT}\bord0\shad0{fade(250)}}}{lab}", 23)
    rec = int(((ass.stats or {}).get("record") or {}).get("diamonds") or 0)
    if rec and total > rec:
        line = rf"{{\c&H6BD6FF&\b700}}Nový rekord vysílání!{{\b400\c&HF0E6DC&}} (dřív {num(rec)} {coins_word(rec)})"
    elif rec:
        line = f"Rekord vysílání zůstává {num(rec)} {coins_word(rec)}"
    else:
        line = ""
    if line:
        ass.add(start + 1.8, end, "Text", rf"{{\an5\pos({cx},{ty + th + 34})\fnInter\fs26\c&HF0E6DC&\bord0\shad1\4a&HA0&{fade(250)}}}{line}", 22)
    site = clean(WATERMARK, 60)
    if site:
        ass.add(start + 2.2, end, "Text", rf"{{\an5\pos({cx},{ch - 150})\fnInter\fs28\c&HF0E6DC&\bord0\shad1\4a&HA0&{fade(300)}}}"
                                          rf"Celý žebříček dárců: {{\b800\fs34\c&H6BD6FF&}}{site}", 22)
    if ass.xmas:
        try:
            g = xmas.strip(cw, thick=22, sag=26, baubles=11, seed=31)
            ass.fx.image(start + 0.5, end - 0.2, 0, -8, ("xout", 0), lambda: g, z=2)
        except Exception as ex:
            print(f"Vánoční závěr bez věnce ({type(ex).__name__}: {ex})")
    if YT_NAME:
        subscribe_anim(ass, start + 2.4, end, cx, ch - 82)


def build_outro(ass: Ass, start: float, stamp: datetime | None) -> None:
    """Poslední díl (vždy tmavá karta, i u světlého vzhledu): za koncem videa OUTRO_LEN s závěrečná karta – top 3 vysílání s fotkami, souhrn, odkaz na web."""
    cw, ch = ass.geo.cw, ass.geo.ch
    end = start + OUTRO_LEN
    ass.chapters.append({"t": start, "title": "Závěr – top dárci vysílání", "prio": 4})
    # 2. 12.: obrázkové vrstvy (komentáře, ikonky na ose, profilovky, nálepky) se skládají přes titulky → bez
    # vyříznutí prosvítaly přes závěrečnou kartu; od začátku karty pryč
    # 3. 12.: až po náběhu karty (\fad 500 ms) – dřív zmizely komentáře a profilovky hned na začátku prolínání
    for layer in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c, ass.pics, ass.tl, ass.cm, ass.gb, ass.fx):
        if layer is not None and hasattr(layer, "cut"):
            layer.cut([(start + 0.5, start + 10 ** 6)])
    if OUTRO_STYLE == "sklo":
        build_outro_glass(ass, start, end)
        return
    fade = lambda d: rf"\fad({d},400)"
    ass.shape(start, end + 1, 0, 0, rect(cw, ch), "&H120F0F&", "&H00&", layer=20, extra=r"\fad(500,0)")
    cx = cw // 2
    ass.add(start, end, "Big", rf"{{\an5\pos({cx},120)\fs96\shad0\bord0\c&HFFFFFF&{fade(500)}}}GALERIE HANBY", 21)
    sub = " · ".join(x for x in ("Shopaholic Adel", live_label(ass) or "LIVE") if x)
    if ass.xmas:                                         # 9. 12.: „Veselé Vánoce“ v podtitulku, nadpis výš (čepice)
        sub = rf"{{\c{GOLD}\b1}}Veselé Vánoce{{\b0\c&HAAAAAA&}} · " + sub
    ass.add(start, end, "Text", rf"{{\an5\pos({cx},196)\fs34\c&HAAAAAA&{fade(600)}}}{sub}", 21)
    ass.add(start, end, "Text", rf"{{\an5\pos({cx},{250 if ass.xmas else 282})\b1\fs30\c&HFFFFFF&{fade(700)}}}Top dárci vysílání", 21)
    if ass.xmas:                                         # 9. 12.: věnec nahoře, padající sníh, „Veselé Vánoce“
        import random as _r
        rnd = _r.Random(5)
        for k in range(70):                              # vločky padají přes kartu (pod textem a fotkami)
            x = rnd.uniform(0, cw)
            t_off = rnd.uniform(0, OUTRO_LEN)
            dur = rnd.uniform(6.0, 11.0)
            r = rnd.uniform(2.0, 5.5)
            a0 = rnd.choice(["&H30&", "&H60&", "&H90&"])
            s_ = start + 0.3 + (t_off % 3.0)
            y0 = -20 - (t_off // 3.0) * ch / 4
            ass.add(s_, end, "Shape", rf"{{\an5\move({x:.0f},{y0:.0f},{x + rnd.uniform(-60, 60):.0f},{ch + 30},0,{round(dur * 1000)})"
                                      rf"\p1\bord0\shad0\c&HFFFFFF&\1a{a0}\blur1\fad(300,400)}}{rrect(2 * r, 2 * r, r)}", 20)
        try:
            g = xmas.strip(cw, thick=22, sag=26, baubles=11, seed=31)
            ass.fx.image(start + 0.5, end - 0.2, 0, -8, ("xout", 0), lambda: g, z=2)
        except Exception as ex:
            print(f"Vánoční závěr bez věnce ({type(ex).__name__}: {ex})")
    top = sorted(ass.totals_final.values(), key=lambda d: (-d["coins"], d["first"]))[:3]
    slots = {1: (cx, 330, 190), 2: (cx - 380, 380, 150), 3: (cx + 380, 380, 150)}   # (střed x, y fotky, velikost)
    for rank, d in enumerate(top, 1):
        x, y, sz = slots[rank]
        delay = 0.4 + 0.25 * (3 - rank)
        s0 = start + delay
        medal_bg, medal_fg = MEDALS[rank]
        ass.shape(s0, end, x - sz // 2 - 6, y - 6, rrect(sz + 12, sz + 12, (sz + 12) / 2), medal_bg, layer=21,
                  extra=r"\fad(250,400)")
        col = AVATAR_COLORS[sum(map(ord, d["key"])) % len(AVATAR_COLORS)]
        ass.shape(s0, end, x - sz // 2, y, rrect(sz, sz, sz / 2), col, layer=22, extra=r"\fad(250,400)")
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{y + sz // 2})\b1\fs{round(sz * 0.42)}\fad(250,400)}}{initial(d['who'])}", 23)
        photo = ass.avatars.get(d["key"])
        if photo is not None:
            ass.fx.avatar(s0, end - 0.3, x - sz // 2, y, d["key"], photo, sz, z=3, pop=True)
        if rank == 1 and ass.xmas:                       # čepice Santy na vítězi
            try:
                hw = round(sz * 0.7)                     # menší a níž – nad fotkou je nadpis
                hat = xmas.santa_hat(hw)
                ass.fx.image(s0 + 0.25, end - 0.3, x - xmas.HAT_DX * hw, y + round(sz * 0.06) - xmas.HAT_DY * hw,
                             ("xhat", hw), lambda: hat, z=4)
            except Exception as ex:
                print(f"Čepice Santy nejde ({type(ex).__name__}: {ex})")
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{y + sz + 34})\b1\fs40\c{medal_bg}\fad(250,400)}}{rank}.", 23)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{y + sz + 80})\b1\fs34\c&HFFFFFF&\fad(250,400)}}{clean(d['who'], 22)}", 23)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{y + sz + 120})\b1\fs30\c{GOLD}\fad(250,400)}}{num(d['coins'])} {coins_word(d['coins'])}", 23)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x},{y + sz + 154})\fs24\c&HAAAAAA&\fad(250,400)}}{kc(d['coins'])}", 23)
    total = sum(d["coins"] for d in ass.totals_final.values())
    donors = len(ass.totals_final)
    tiles = [(num(total), coins_word(total) + f" · {kc(total)}"),
             (num(donors), cz(donors, "dárce", "dárci", "dárců"))]
    if ass.new_ids:
        nn = len(ass.new_ids)
        tiles.append((num(nn), cz(nn, "nováček", "nováčci", "nováčků")))
    w = sum(1 for b in ass.battle_results if b["won"] is True)
    l = sum(1 for b in ass.battle_results if b["won"] is False)
    if w or l:
        tiles.append((f"{w} : {l}", "duely"))
    tw, gap, ty = 260, 30, 760
    x0 = cx - (len(tiles) * tw + (len(tiles) - 1) * gap) // 2
    for i, (val, lab) in enumerate(tiles):
        s0 = start + 1.2 + 0.15 * i
        x = x0 + i * (tw + gap)
        ass.shape(s0, end, x, ty, rrect(tw, 120, 16), "&H2A2626&", layer=21, extra=r"\fad(250,400)")
        ass.add(s0, end, "Text", rf"{{\an5\pos({x + tw // 2},{ty + 48})\b1\fs44\c{GOLD}\fad(250,400)}}{val}", 22)
        ass.add(s0, end, "Text", rf"{{\an5\pos({x + tw // 2},{ty + 94})\fs24\c&HAAAAAA&\fad(250,400)}}{lab}", 22)
    rec = int(((ass.stats or {}).get("record") or {}).get("diamonds") or 0)
    if rec and total > rec:
        line = rf"{{\c{GOLD}\b1}}Nový rekord vysílání!{{\b0\c&HAAAAAA&}} (dřív {num(rec)} {coins_word(rec)})"
    elif rec:
        line = f"Rekord vysílání zůstává {num(rec)} {coins_word(rec)}"
    else:
        line = ""
    if line:
        ass.add(start + 1.8, end, "Text", rf"{{\an5\pos({cx},{ty + 156})\fs28\c&HAAAAAA&\fad(250,400)}}{line}", 22)
    site = clean(WATERMARK, 60)
    if site:                                             # odkaz na web a YouTube kanál místo poděkování
        ass.add(start + 2.2, end, "Text", rf"{{\an5\pos({cx},{ch - 116})\fs28\c&HAAAAAA&\fad(300,400)}}"
                                          rf"Celý žebříček dárců: {{\b1\fs36\c{GOLD}}}{site}", 22)
    if YT_NAME:
        subscribe_anim(ass, start + 2.4, end, cx, ch - 50)


BELL = ("m 20 3 b 11 3 8 10 8 17 l 8 26 l 4 31 l 36 31 l 32 26 l 32 17 b 32 10 29 3 20 3 "
        "m 15 33 b 15 38 25 38 25 33")                 # zvoneček 40×40
CURSOR = "m 0 0 l 0 34 l 9 26 l 15 40 l 21 37 l 15 24 l 26 24"   # šipka myši (špička v 0,0)


def subscribe_anim(ass: Ass, s0: float, end: float, cx: int, cy: int) -> None:
    """Závěr: „YouTube: @kanál [ODEBÍRAT] 🔔“ – kurzor klikne na Odebírat (tlačítko zešedne → ODEBÍRÁTE)
    a pak na zvoneček (zhoupne se a vyplní), jak bývá na konci videí na YouTube (3. 12.)."""
    fs, bh = 30, 56
    lw = text_w("YouTube: ", fs) + text_w(clean(YT_NAME, 40), fs, True)
    btw = round(max(text_w("ODEBÍRAT", 26, True), text_w("ODEBÍRÁTE", 26, True)) + 48)
    bell, gap = 44, 22
    total = lw + gap + btw + gap + bell
    x0 = cx - total / 2
    bx, bellx = x0 + lw + gap, x0 + lw + gap + btw + gap
    bcx, bcy = round(bx + btw / 2), cy
    fade = r"\fad(300,400)"
    ass.add(s0, end, "Text", rf"{{\an4\pos({round(x0)},{cy})\fs{fs}\c&HDDDDDD&{fade}}}YouTube: {{\b1}}{clean(YT_NAME, 40)}", 22)
    t_click, t_bell = s0 + 2.4, s0 + 3.6
    press = r"\t(0,90,\fscx92\fscy92)\t(90,200,\fscx100\fscy100)"
    pill = rrect(btw, bh, bh / 2)
    # tlačítko: červené ODEBÍRAT → po kliknutí šedé ODEBÍRÁTE
    ass.add(s0, t_click + 0.1, "Shape", rf"{{\an5\pos({bcx},{bcy})\p1\bord0\shad0\c&H0000FF&\fad(300,0)}}{pill}", 22)
    ass.add(s0, t_click + 0.1, "Text", rf"{{\an5\pos({bcx},{bcy})\b1\fs26\c&HFFFFFF&\fad(300,0)}}ODEBÍRAT", 23)
    ass.add(t_click, t_click + 0.1, "Shape", rf"{{\an5\pos({bcx},{bcy})\p1\bord0\shad0\c&H0000FF&{press}}}{pill}", 24)
    ass.add(t_click, t_click + 0.1, "Text", rf"{{\an5\pos({bcx},{bcy})\b1\fs26\c&HFFFFFF&{press}}}ODEBÍRAT", 25)
    ass.add(t_click + 0.1, end, "Shape", rf"{{\an5\pos({bcx},{bcy})\p1\bord0\shad0\c&H3A3A3A&"
                                        rf"\fscx92\fscy92\t(0,110,\fscx100\fscy100)\fad(0,400)}}{pill}", 22)
    ass.add(t_click + 0.1, end, "Text", rf"{{\an5\pos({bcx},{bcy})\b1\fs26\c&HDDDDDD&\fad(0,400)}}ODEBÍRÁTE", 23)
    # zvoneček: obrys → po kliknutí vyplněný a zhoupne se (otáčení kolem horního úchytu)
    gx, gy = round(bellx + bell / 2), cy
    k = bell / 40
    sc = rf"\fscx{round(100*k)}\fscy{round(100*k)}"
    ass.add(s0, t_bell, "Shape", rf"{{\an5\pos({gx},{gy})\p1{sc}\bord2.2\shad0\1a&HFF&\3c&HDDDDDD&\fad(300,0)}}{BELL}", 22)
    ring = (r"\t(0,90,\frz18)\t(90,190,\frz-15)\t(190,290,\frz11)\t(290,390,\frz-7)\t(390,480,\frz3)"
            r"\t(480,560,\frz0)")
    ass.add(t_bell, end, "Shape", rf"{{\an5\pos({gx},{gy})\org({gx},{gy - round(bell * 0.45)})\p1{sc}\bord0\shad0"
                                  rf"\c&HFFFFFF&{ring}\fad(0,400)}}{BELL}", 22)
    for t, (rx_, ry_) in ((t_click, (bcx, bcy)), (t_bell, (gx, gy))):   # kroužek po kliknutí
        ass.add(t, t + 0.45, "Shape", rf"{{\an5\pos({rx_},{ry_})\p1\bord3\shad0\1a&HFF&\3c&HFFFFFF&\3a&H40&"
                                      rf"\fscx30\fscy30\t(0,450,\fscx100\fscy100\3a&HFF&)}}{circle(40)}", 25)
    # kurzor: přijede zprava zdola na tlačítko, klik, přejede na zvoneček, klik, zmizí
    cur = rf"\p1\bord2\shad0\c&HFFFFFF&\3c&H000000&"
    tip = lambda x, y: (round(x - 4), round(y - 2))          # špička kurzoru kousek vlevo nad středem cíle
    a = (cx + 520, cy + 90)
    b = tip(bcx + btw * 0.18, bcy + 4)
    c = tip(gx + 4, gy + 6)
    m = lambda p, q, d: rf"\move({p[0]},{p[1]},{q[0]},{q[1]},0,{d})"
    ass.add(t_click - 0.9, t_click, "Shape", rf"{{\an7{m(a, b, 800)}{cur}\fad(200,0)}}{CURSOR}", 26)
    ass.add(t_click, t_click + 0.5, "Shape", rf"{{\an7\pos({b[0]},{b[1]}){cur}\t(0,90,\fscx85\fscy85)"
                                             rf"\t(90,180,\fscx100\fscy100)}}{CURSOR}", 26)
    ass.add(t_click + 0.5, t_bell, "Shape", rf"{{\an7{m(b, c, 600)}{cur}}}{CURSOR}", 26)
    ass.add(t_bell, t_bell + 1.2, "Shape", rf"{{\an7\pos({c[0]},{c[1]}){cur}\t(0,90,\fscx85\fscy85)"
                                          rf"\t(90,180,\fscx100\fscy100)\fad(0,400)}}{CURSOR}", 26)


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


def lag_battles(battles: list[dict], lag: float) -> list[dict]:
    """Celý duel o lag s později – ve stejnou chvíli jako dary v obraze (GIFT_LAG): začátek, odpočet, body, výsledek
    i bonusové mise. 8. 12.: posunuté byly jen body a výsledek → odpočet skončil ~9 s před koncem duelu v obraze
    a fialové sčítání s budíkem pak trvalo ~10 s, zatímco body ještě naskakovaly (Jakub)."""
    if not lag:
        return battles
    sh = lambda v: v + lag if isinstance(v, (int, float)) else v
    out = []
    for b in battles:
        b = dict(b, scores=[(t + lag, sc) for t, sc in b["scores"]])
        for k in ("start", "end_at", "finish"):
            b[k] = sh(b.get(k))
        if b.get("mission"):
            m = b["mission"] = dict(b["mission"])
            m["updates"] = [(t + lag, pg) for t, pg in m.get("updates") or []]
            for k in ("preview", "target", "settle", "reward", "reward_end"):
                if k in m:
                    m[k] = sh(m[k])
        out.append(b)
    return out


def parse_battles(events: list[dict]) -> list[dict]:
    """Bitvy z událostí: {id, start, end_at, finish, scores:[(t,{aid:sc})], result} (časy = hodiny PC)."""
    st_offsets = [e["t"] - e["st"] / 1000 for e in events if e.get("st")]
    clock = statistics.median(st_offsets) if st_offsets else 0.0       # rozdíl hodin PC vs. TikTok
    battles: list[dict] = []
    known: dict = {}                                     # 3. 12.: id → bitva (pozdní zpráva staré bitvy po startu nové
    cur: dict | None = None                              # dřív založila duplikát → mise u duplikátu, odpočet přes misi)
    finish_actions = ("FINISH", "LINK_MIC_BATTLE_BATTLE_ACTION_CUT_SHORT")
    for e in events:
        typ, bid = e.get("type"), e.get("battle_id")
        if typ == "battle":
            action = e.get("action", "")
            if action not in ("OPEN", "ACCEPT") + finish_actions:
                continue                                # pozvánky, odmítnutí apod. pruh nezobrazí
            if (cur is None or cur["id"] != bid) and bid in known:
                cur = known[bid]
            elif cur is None or cur["id"] != bid:
                start = e["t"]
                if e.get("start_ms") and action in ("OPEN", "ACCEPT") and clock:
                    start = min(e["t"], e["start_ms"] / 1000 + clock)
                cur = {"id": bid, "start": start, "end_at": None, "finish": None, "scores": [], "result": {},
                       "combo": {}, "combo_end": {}, "anchors": {}}
                battles.append(cur)
                known[bid] = cur
            cur["anchors"].update(e.get("anchors") or {})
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
                cur["outcome"] = {k: str(v.get("result") or "").upper() for k, v in (e.get("result") or {}).items()}
                cur["cut"] = "CUT_SHORT" in action
        elif typ == "score" and e.get("scores"):
            if (cur is None or cur["id"] != bid) and bid in known:
                cur = known[bid]
            elif cur is None or cur["id"] != bid:
                cur = {"id": bid, "start": e["t"], "end_at": None, "finish": None, "scores": [], "result": {},
                       "combo": {}, "combo_end": {}, "anchors": {}}
                battles.append(cur)
                known[bid] = cur
            cur["scores"].append((e["t"], dict(e["scores"])))
    # 3. 12.: bonusové mise v duelu (WebcastLinkmicBattleTaskMessage) – ohlášení, cíl (počet dárců), vyhodnocení,
    # odměna „2× více dárkových bodů“; časy v datech = sekundy serveru TikToku → + posun hodin
    by_id = {b["id"]: b for b in battles}
    for e in events:
        if e.get("method") != "WebcastLinkmicBattleTaskMessage" or not isinstance(e.get("data"), dict):
            continue
        d = e["data"]
        b = by_id.get(d.get("battleId"))
        if b is None:
            continue
        m = b.setdefault("mission", {"updates": []})
        srv = lambda v: float(v) + clock if v not in (None, "", "0") else None
        try:
            if "start" in d:
                cfg = (d["start"] or {}).get("config") or {}
                tc, rc = cfg.get("targetConfig") or {}, cfg.get("rewardConfig") or {}
                m["preview"] = srv(cfg.get("previewStartTimestamp"))
                m["preview_steps"] = [(float(x.get("duration") or 0), ((x.get("prompt") or {}).get("promptKey") or ""),
                                       {el.get("promptField"): el.get("value") for el in (x.get("prompt") or {}).get("elems") or []})
                                      for x in cfg.get("previewConfig") or []]
                m["target"] = srv(tc.get("targetStartTimestamp"))
                m["target_dur"] = float(tc.get("duration") or 0)
                m["goal"] = int(tc.get("progressTarget") or 0)
                m["reward_dur"] = float(rc.get("duration") or 0)
                # 9. 12.: násobek, který TikTok divákům ukazuje („pošli dárky za ×3“), je v ohlášení
                # (pm_mt_live_match_instructions_1 → multi) – rewardConfig ho nemusí mít (dřív pak vždy 2×)
                pre = next((el.get("value") for x in cfg.get("previewConfig") or []
                            if ((x.get("prompt") or {}).get("promptKey") or "").endswith("live_match_instructions_1")
                            for el in (x.get("prompt") or {}).get("elems") or [] if el.get("promptField") == "multi"), None)
                m["multi"] = int(pre or rc.get("rewardMultiple") or 2)
            elif d.get("taskMessageType") == "TASK_UPDATE":
                m["updates"].append((e["t"], int((d.get("taskUpdate") or {}).get("progress") or 0)))
            elif d.get("taskMessageType") == "TASK_SETTLE" and (d.get("taskSettle") or {}).get("result"):
                ts = d["taskSettle"]
                m["settle"], m["result"] = e["t"], str(ts["result"]).upper()
                m["reward"] = srv(ts.get("rewardStartTimestamp"))
            elif d.get("taskMessageType") == "REWARD_SETTLE":
                m["reward_end"] = e["t"]
        except (TypeError, ValueError):
            continue
    # 9. 12.: karty v duelu (WebcastLinkMicBattleItemCard) – komu platí, odkdy a jak dlouho; overlay je ukáže
    # jako štítek s ikonkou a odpočtem pod pruhem (jako aplikace TikToku)
    for e in events:
        if e.get("method") != "WebcastLinkMicBattleItemCard" or not isinstance(e.get("data"), dict):
            continue
        d = e["data"]
        b = by_id.get(d.get("battleId"))
        typ = str(d.get("msgType") or "")
        body = next((v for k, v in d.items() if k.startswith("use") and isinstance(v, dict)), None)
        if b is None or not body:
            continue
        ci = body.get("cardInfo") or {}
        ci = ci.get("common") or ci
        try:
            t0 = float(ci["effectTimeSec"]) + clock if ci.get("effectTimeSec") else e["t"]
            dur = float(ci.get("effectLastDuration") or 0)
        except (TypeError, ValueError):
            continue
        to = str(ci.get("toAnchorIdStr") or ci.get("toAnchorId") or d.get("anchorId") or "")
        pairs = body.get("affectedAnchorPairs") or []
        if typ == "USE_SPECIAL_EFFECT_CARD" and pairs:   # omráčení platí soupeři (cíl), ne tomu, kdo ho poslal
            to = str(pairs[0].get("targetAnchorId") or to)
        urls = ((ci.get("cardImage") or {}).get("urlList") or [])
        b.setdefault("cards", []).append({
            "type": typ, "t": t0, "dur": dur if typ != "USE_EXTRA_TIME_CARD" else 3.0, "to": to,
            "img": urls[0] if urls else None, "mult": ci.get("multiple"), "extra": ci.get("extraDurationSec"),
            "who": (((ci.get("sendUser") or {}).get("user") or {}).get("nickName") or "")})
    # 21. 12.: Adéla ukončí spojení během vítězného kola a připojí dalšího hosta (nové spojení LINKER_CREATE, konec
    # LINKER_FINISH) → panel předchozího duelu skončí s přepnutím obrazu, ne až po 3 min (časy jako dary, bez posunu duelu)
    links = sorted(float(e["t"]) for e in events if e.get("method") == "WebcastLinkLayerMessage"
                   and ((e.get("data") or {}).get("messageType") in ("LINKER_CREATE", "LINKER_FINISH")))
    for b in battles:
        ref = b.get("finish") or b.get("end_at")
        if ref:
            b["link_end"] = next((t for t in links if ref < t < ref + RESULT_HOLD), None)
    # 1. 12.: „solo match“ (Adél + 2 hosté) – TikTok webovému klientovi skóre neposílá („Update to the latest
    # version … to view solo matches“); pruh by celý duel ukazoval 0 : 0 a na konci falešnou remízu → vynechat.
    return [b for b in battles if any(v for _, sc in b["scores"] for v in sc.values()) or any(b["result"].values())]


# Časové značky: záznam z TikToku umí uprostřed „resetovat hodiny“ (skok o dny, snímky bez pts, zvuk mírně
# pozpátku) – přehrávač to přejde, ale kodér/muxer MP4 skončí chybou („Packet duration … out of range“).
# Obraz: čas běží dál o skutečný rozdíl mezi snímky, nesmyslný skok (záporný, > max_gap s, chybějící pts)
# se nahradí jedním snímkem (1/30 s). Skutečný výpadek streamu (díra v obraze i ve zvuku) se zachová: obraz
# na něm stojí (fps=30 opakuje snímek), zvuk mlčí (aresample async). 2. 12.: díl 2 měl hned na začátku díru
# ~8 s, dřívější mez 5 s ji v obraze smrskla na 1/30 s, zvuk ji vyplnil tichem → celý díl zvuk ~8 s za obrazem. Malý rozdíl (i 0) se NEnahrazuje: záznam z TikToku má ~3 % snímků skoro
# se stejným časem a každý by přidal 1/30 s navíc (30. 11.: +76 s za 82 min → obraz se natahoval, zvuk ho předbíhal);
# snímky se stejným časem pak zahodí filtr fps=30.
# První snímek se pozná podle N, ne podle isnan(PREV_INPTS): po snímku bez pts je PREV_INPTS taky NaN
# a výraz by se „resetoval“ zpět na původní (rozbitý) čas → ffmpeg zahodil desítky sekund obrazu.
MAX_PTS_GAP = 60.0          # s – delší skok časových značek obrazu = rozbité hodiny, ne výpadek


def fix_pts(max_gap: float = MAX_PTS_GAP, lead: float = 0.0) -> str:
    """lead: o kolik obraz v souboru začíná později než zvuk (první snímek se posune na skutečný čas)."""
    first = f"PTS-STARTPTS+{lead:.6f}/TB" if lead > 0 else "PTS-STARTPTS"
    return (f"setpts='if(eq(N,0),{first},"
            f"if(gte(PTS-PREV_INPTS,0)*lt(PTS-PREV_INPTS,{max_gap:g}/TB),PREV_OUTPTS+PTS-PREV_INPTS,"
            "PREV_OUTPTS+1/(30*TB)))'")


def normalize_vf(w: int, h: int) -> str:
    """Obraz v pevném rozměru w×h (při změně rozlišení uprostřed videa se zmenší a doplní okraji)."""
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease:eval=frame,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:eval=frame,setsar=1")


def detect_crops(ffmpeg: str, video: Path, w: int, h: int, offset: float, length: float,
                 lead: float = 0.0) -> list[tuple]:
    """Úseky, kdy má obraz nahoře a dole černé pruhy (co-host / duel – TikTok posílá vždy 9:16 a okna jsou
    uprostřed). Projde každý snímek (5 vzorků/s) přes cropdetect.
    Vrací [(od, do, (x, y, šířka, výška))] v sekundách výstupu a v souřadnicích obrazu w×h."""
    # 15. 12.: dřív jen klíčové snímky (-skip_frame nokey) – jejich časová osa se ale od skutečné lišila (9. 12. díl 3
    # o +6,9 s: výřez duelu naskočil i skončil o 7 s později, po odpojení soupeřky byl obraz pár sekund přiblížený).
    # Teď se dekóduje každý snímek se stejným přepočtem času jako render, do cropdetect jde 5 snímků/s
    # (dvouhodinové video ~2–3 min navíc na runneru).
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-reinit_filter", "0"]
    if offset:
        cmd += ["-ss", f"{offset:.3f}"]
    cmd += ["-i", str(video)]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    # klíčové snímky bývají po 2–4 s → skok do 30 s je skutečná mezera, ne rozbitá časová značka
    cmd += ["-an", "-vf", f"{normalize_vf(w, h)},{fix_pts(lead=lead)}{REMAP_VF},fps=5,cropdetect=limit=24:round=2:reset=1:skip=0",
            "-f", "null", "-"]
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
        # 6. 12.: šířka se mění podle obsahu oken – když má soupeř tmavý obraz, cropdetect vrátí jen levou polovinu
        # (cw ~0,45 w) → dřív se duel na pár s až desítky s „odzoomoval“. Duel poznáme podle výšky a polohy pruhů.
        ok = 0.2 * h < ch < 0.92 * h and cw > 0.4 * w and abs(mid - h / 2) < 0.15 * h
        samples.append((t, (cx, cy, cw, ch) if ok else None))
    samples.sort(key=lambda s: s[0])
    tol = 0.03 * h

    def similar(a: tuple, b: tuple) -> bool:                # jen svisle (y, výška) – šířku viz výše
        return abs(a[1] - b[1]) <= tol and abs(a[3] - b[3]) <= tol

    def union(boxes: list[tuple]) -> tuple[int, int, int, int]:
        x0 = min(b[0] for b in boxes) // 2 * 2
        y0 = min(b[1] for b in boxes) // 2 * 2
        x1 = min(w, max(b[0] + b[2] for b in boxes))
        if x1 - x0 < 0.6 * w:                                 # jen „poloviční“ vzorky → celé okno duelu
            x0, x1 = 0, w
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
    merged: list[tuple] = []                              # 6. 12.: krátké výpadky (≤ 5 s) se stejným výřezem přemostit
    for c in sorted(out):
        if merged and c[2] == merged[-1][2] and c[0] - merged[-1][1] <= 5.0:
            merged[-1] = (merged[-1][0], max(merged[-1][1], c[1]), c[2])
        else:
            merged.append(c)
    return merged


def battle_window(b: dict, nxt: dict | None, video_end: float) -> float:
    if b["finish"]:
        stop = b["finish"] + RESULT_HOLD
    elif b["end_at"]:
        stop = b["end_at"] + RESULT_HOLD
    else:
        stop = (b["scores"][-1][0] if b["scores"] else b["start"]) + 60
    return min(stop, video_end, nxt["start"] if nxt is not None else stop, b.get("link_end") or stop)


def duel_view_end(crops: list[tuple], t: float, gap: float = 3.0) -> float:
    """Do kdy (s výstupu) jsou od času t na obraze okna co-hostu / duelu (navazující úseky s mezerou do gap s).
    Když v čase t okna nejsou, vrátí t."""
    end = t
    for s, e, *_ in sorted(crops, key=lambda c: c[0]):
        if s - gap <= end < e + gap and e > end:
            end = e
    return end if end > t else t


WIN_YELLOW = "&H3CE6FF&"                                  # #FFE63C – „WIN“ v odznacích série (jako TikTok)


def diamond(w: float) -> str:
    """Ikonka diamantu (obrys drahokamu) o šířce w – vlevo v pilulce s odpočtem."""
    h, k = w * 0.84, w / 14
    pts = lambda *xy: " ".join(f"{round(v * k, 1)}" for v in xy)
    return (f"m {pts(0, 4)} l {pts(3.5, 0, 10.5, 0, 14, 4, 7, 12)} "      # obrys
            f"m {pts(2.6, 4.6)} l {pts(4.4, 4.6, 7, 7.6, 9.6, 4.6, 11.4, 4.6, 7, 10)}")   # výřez spodní facety


def circle(r: float) -> str:
    """Kruh o poloměru r (levý horní roh opsaného čtverce v 0,0) z bézierových oblouků."""
    k, d = r * 0.5523, 2 * r
    f = lambda v: round(v, 1)
    return (f"m {f(r)} 0 b {f(r+k)} 0 {f(d)} {f(r-k)} {f(d)} {f(r)} b {f(d)} {f(r+k)} {f(r+k)} {f(d)} {f(r)} {f(d)} "
            f"b {f(r-k)} {f(d)} 0 {f(r+k)} 0 {f(r)} b 0 {f(r-k)} {f(r-k)} 0 {f(r)} 0")


def chevron(w: float) -> str:
    """Šipka › (vyplněný lomený tah) o šířce w a výšce 1,5 w."""
    t = w * 0.42
    return (f"m 0 0 l {round(t,1)} 0 l {round(w,1)} {round(w*0.75,1)} l {round(t,1)} {round(w*1.5,1)} "
            f"l 0 {round(w*1.5,1)} l {round(w-t,1)} {round(w*0.75,1)}")


GLOVE_PINK = ("m 98.7 14.3 b 95.3 10.9 91.0 8.4 86.4 7.1 b 81.7 5.9 76.8 5.9 72.1 7.1 b 67.4 8.4 63.2 10.9 59.8 14.3 "
              "l 32.5 41.6 b 23.9 50.2 23.9 64.1 32.5 72.7 l 67.5 107.8 b 76.2 116.4 90.1 116.4 98.7 107.8 l 105.0 101.6 "
              "b 100.1 101.5 95.3 100.6 90.7 98.9 b 86.2 97.2 82.0 94.6 78.4 91.4 b 74.7 88.2 71.7 84.3 69.4 80.0 "
              "b 68.0 77.1 69.6 73.8 72.6 72.7 b 75.6 71.6 78.9 73.3 80.6 76.0 b 82.6 79.5 85.4 82.4 88.7 84.7 "
              "b 92.0 87.0 95.7 88.6 99.6 89.4 b 103.6 90.2 107.6 90.1 111.5 89.2 b 115.4 88.3 119.1 86.6 122.3 84.2 "
              "l 126.0 80.5 b 127.8 78.8 129.2 76.8 130.4 74.8 b 132.3 71.2 133.5 67.2 133.7 63.1 "
              "b 134.0 59.1 133.4 55.0 131.9 51.2 b 130.5 47.4 128.3 43.9 125.4 41.0 l 98.7 14.3")
GLOVE_PINK_CUFF = ("m 31.8 66.2 b 32.1 65.8 32.5 65.6 33.0 65.5 b 33.5 65.3 34.0 65.3 34.4 65.5 b 34.9 65.6 35.3 65.8 35.7 66.2 "
                   "l 74.6 105.2 b 75.0 105.5 75.2 105.9 75.3 106.4 b 75.5 106.9 75.5 107.3 75.3 107.8 "
                   "b 75.2 108.3 75.0 108.7 74.6 109.1 l 60.0 123.7 b 59.7 124.0 59.3 124.2 58.8 124.4 "
                   "b 58.3 124.5 57.8 124.5 57.4 124.4 b 56.9 124.2 56.5 124.0 56.1 123.7 l 17.2 84.7 "
                   "b 16.8 84.3 16.6 83.9 16.4 83.5 b 16.3 83.0 16.3 82.5 16.4 82.0 b 16.6 81.6 16.8 81.1 17.2 80.8 l 31.8 66.2")
GLOVE_TEAL = ("m 137.4 39.3 b 139.9 42.0 142.1 44.9 143.2 48.0 b 145.1 53.4 145.8 59.1 145.3 64.8 b 144.8 70.5 143.1 76.1 140.2 81.1 "
              "b 137.4 86.1 133.6 90.4 128.9 93.8 b 124.3 97.2 119.0 99.5 113.4 100.7 l 114.4 101.7 l 121.2 108.5 "
              "b 129.8 117.1 143.8 117.1 152.4 108.5 l 187.4 73.4 b 189.5 71.4 191.1 69.0 192.2 66.3 b 193.3 63.6 193.9 60.7 193.9 57.8 "
              "b 193.9 54.9 193.3 52.1 192.2 49.4 b 191.1 46.7 189.5 44.3 187.4 42.2 l 160.2 15.0 b 156.7 11.6 152.5 9.1 147.8 7.8 "
              "b 143.1 6.6 138.2 6.6 133.6 7.8 b 128.9 9.1 124.6 11.6 121.2 15.0 l 117.6 18.6 l 133.1 34.2 b 134.7 35.8 136.2 37.5 137.4 39.3")
GLOVE_TEAL_CUFF = ("m 188.2 66.9 b 187.8 66.5 187.4 66.3 186.9 66.2 b 186.5 66.0 186.0 66.0 185.5 66.2 b 185.0 66.3 184.6 66.5 184.3 66.9 "
                   "l 145.3 105.8 b 144.9 106.2 144.7 106.6 144.6 107.1 b 144.5 107.5 144.5 108.0 144.6 108.5 "
                   "b 144.7 109.0 144.9 109.4 145.3 109.7 l 159.9 124.3 b 160.3 124.7 160.7 124.9 161.1 125.1 "
                   "b 161.6 125.2 162.1 125.2 162.6 125.1 b 163.0 124.9 163.5 124.7 163.8 124.3 l 202.8 85.4 "
                   "b 203.1 85.0 203.4 84.6 203.5 84.1 b 203.6 83.7 203.6 83.2 203.5 82.7 b 203.4 82.2 203.1 81.8 202.8 81.5 l 188.2 66.9")
# ikonka odpočtu z webu TikToku (svg 22×14 → ×10): dvě boxerské rukavice, růžová #FF3A69 a tyrkysová #00D3CE


def ass_col(rgb: tuple[int, int, int]) -> str:
    return f"&H{rgb[2]:02X}{rgb[1]:02X}{rgb[0]:02X}&"


def tongue(w: float, h: float, r: float) -> str:
    """„Jazyk“ pod lištou duelu: obdélník zaoblený jen dole (jako odpočet na webu TikToku)."""
    q = r * 0.45
    f = lambda v: round(v, 1)
    return (f"m 0 0 l {f(w)} 0 l {f(w)} {f(h - r)} b {f(w)} {f(h - q)} {f(w - q)} {f(h)} {f(w - r)} {f(h)} "
            f"l {f(r)} {f(h)} b {f(q)} {f(h)} 0 {f(h - q)} 0 {f(h - r)} l 0 0")


def shift_draw(dr: str, dx: float, dy: float) -> str:
    """Posune kreslicí příkaz ASS (m/l/b + dvojice čísel x y) o dx, dy."""
    out, xy = [], 0
    for t in dr.split():
        if t in ("m", "l", "b", "n", "s", "p", "c"):
            out.append(t)
            continue
        out.append(str(round(float(t) + (dx if xy == 0 else dy), 1)))
        xy ^= 1
    return " ".join(out)


def person_icon(d: float) -> str:
    """Postava (hlava + ramena) o velikosti d – ikonka „Cíl dárce“ (na webu tikcast_battle_task_person.png)."""
    r = d * 0.22
    f = lambda v: round(v, 1)
    head = shift_draw(circle(r), d / 2 - r, d * 0.04)
    return (head + f" m {f(d*0.12)} {f(d*0.96)} b {f(d*0.12)} {f(d*0.62)} {f(d*0.30)} {f(d*0.52)} {f(d*0.5)} {f(d*0.52)} "
            f"b {f(d*0.70)} {f(d*0.52)} {f(d*0.88)} {f(d*0.62)} {f(d*0.88)} {f(d*0.96)} l {f(d*0.12)} {f(d*0.96)}")


def clock_hands(d: float) -> str:
    """Ručičky budíku (vyplněné) do kolečka o průměru d – fáze sčítání výsledku po konci duelu."""
    r, w = d / 2, max(1.2, d * 0.1)
    f = lambda v: round(v, 1)
    return (f"m {f(r - w/2)} {f(r * 0.38)} l {f(r + w/2)} {f(r * 0.38)} l {f(r + w/2)} {f(r + w/2)} "
            f"l {f(r * 1.55)} {f(r + w/2)} l {f(r * 1.55)} {f(r - w/2)} l {f(r - w/2)} {f(r - w/2)}")


SPEED_ANIM = os.getenv("OVERLAY_SPEED_ANIM", "1").strip().lower() not in ("0", "off", "no")   # 10. 12.: čáry v pruhu kmitají
BAR_TIP = os.getenv("OVERLAY_BAR_TIP", "glow").strip().lower()   # konec růžové (Jakub 10. 12.: glow): arrow (šipka) / glow / spark / none
SPEED_PERIODS = (0.62, 0.48, 0.71)                         # s – perioda kmitu horní / prostřední / spodní čáry
SPEED_MIN = (55, 68, 50)                                    # % – nejkratší délka čáry


def bar_tiktok(ass: Ass, s: float, e: float, bx: float, by: float, bw: float, bh: float, lw: float) -> None:
    """Lišta skóre duelu přesně podle webu TikToku (3. 12., naměřeno v prohlížeči): vlevo přechod purpurová #FD43B0 →
    červeno-růžová #FF3969 u rozhraní, vpravo tyrkysová #00D3CE u rozhraní → modrá #22A9F2; na rozhraní bílá jiskra."""
    def grad(x0: float, w: float, c0: tuple, c1: tuple, n: int = 6) -> None:
        if w <= 0:
            return
        for k in range(n):
            a, b_ = x0 + w * k / n, x0 + w * (k + 1) / n
            t = (k + 0.5) / n
            col = tuple(round(c0[c] + (c1[c] - c0[c]) * t) for c in range(3))
            ass.shape(s, e, a, by, rect(b_ - a + (1 if k < n - 1 else 0), bh), ass_col(col))
    grad(bx, lw, (0xFD, 0x43, 0xB0), (0xFF, 0x39, 0x69))
    grad(bx + lw, bw - lw, (0x00, 0xD3, 0xCE), (0x22, 0xA9, 0xF2))
    # 9. 12.: rozhraní jako v aplikaci TikToku (místo jiskry z webu): růžová končí hrotem „>“ zasunutým do
    # tyrkysové, za hrotem bílé „rychlostní“ čáry, které se k hrotu zesilují, a bílá šipka na špičce
    x = bx + lw
    cy = by + bh / 2
    tip = bh * 0.42                                      # 9. 12. (Jakub): zaoblený konec místo hrotu
    ass.shape(s, e, x - 1, by, f"m 0 0 b {tip * 1.6:.1f} 0 {tip * 1.6:.1f} {bh:.1f} 0 {bh:.1f}", ass_col((0xFF, 0x39, 0x69)),
              layer=1)
    room = max(lw - bh * 0.6, 0)
    th = max(1.5, bh * 0.14)
    for li, (dy, ln, a) in enumerate(((-0.27, 1.55, "&H40&"), (0.0, 2.4, "&H18&"), (0.27, 1.15, "&H50&"))):
        L = min(bh * ln, room)
        if L < bh * 0.4:
            continue
        x1 = x + tip * 0.7 if BAR_TIP == "glow" else x - bh * 0.18   # glow: čáry vběhnou až do zářícího konce (jako TikTok)
        y = cy + dy * bh
        # klín: vlevo tenký hrot, vpravo zaoblená plná tloušťka
        drw = (f"m 0 {th / 2:.1f} l {L - th / 2:.1f} 0 b {L + th * 0.15:.1f} 0 {L + th * 0.15:.1f} {th:.1f} "
               f"{L - th / 2:.1f} {th:.1f} l 0 {th / 2:.1f}")
        if not SPEED_ANIM:
            ass.shape(s, e, x1 - L, y - th / 2, drw, "&HFFFFFF&", a, layer=2, extra=r"\blur0.6")
            continue
        # 10. 12.: čáry „pracují“ – délka kmitá (každá jiným tempem), ukotvené vpravo u hrotu (\an9 + \fscx)
        per, lo = SPEED_PERIODS[li], SPEED_MIN[li]
        ph0 = li * 0.37

        def val(t: float) -> float:                      # trojúhelníková vlna 100 % ↔ lo %
            u = ((t + ph0) / per) % 1.0
            k = 1 - abs(2 * u - 1)                       # 0 → 1 → 0
            return 100 - (100 - lo) * k

        c0 = s
        while c0 < e - 0.005:                            # po kusech ≤ 8 s, ať řádky nejsou dlouhé
            c1 = min(e, c0 + 8.0)
            tags, tt = [], c0
            kb = math.floor((c0 + ph0) / (per / 2) + 1e-6) + 1   # hranice půlperiod (vrchol / dno vlny)
            while True:
                nb = kb * (per / 2) - ph0
                kb += 1
                if nb >= c1:
                    break
                if nb - tt < 0.005:
                    continue
                tags.append(rf"\t({round((tt - c0) * 1000)},{round((nb - c0) * 1000)},\fscx{val(nb):.0f})")
                tt = nb
            if c1 - tt > 0.01:
                tags.append(rf"\t({round((tt - c0) * 1000)},{round((c1 - c0) * 1000)},\fscx{val(c1):.0f})")
            ass.add(c0, c1, "Shape", rf"{{\an9\pos({x1 + th * 0.15:.1f},{y - th / 2:.1f})\p1\bord0\shad0\c&HFFFFFF&"
                                     rf"\1a{a}\blur0.6\fscx{val(c0):.0f}{''.join(tags)}}}{drw}", 2)
            c0 = c1
    if BAR_TIP == "arrow":                               # šipka „>“ na špičce (původní)
        cw = bh * 0.22
        ax = x + tip * 0.15
        ass.shape(s, e, ax - cw, by + bh * 0.22,
                  f"m 0 0 l {cw * 0.55:.1f} 0 l {cw * 1.35:.1f} {bh * 0.28:.1f} l {cw * 0.55:.1f} {bh * 0.56:.1f} "
                  f"l 0 {bh * 0.56:.1f} l {cw * 0.8:.1f} {bh * 0.28:.1f}", "&HFFFFFF&", "&H10&", layer=2, extra=r"\blur0.5")
    elif BAR_TIP == "glow":                              # 10. 12.: zářící okraj zaobleného konce (světlý srpek + záře)
        ass.shape(s, e, x - 1, by, f"m 0 0 b {tip * 1.6:.1f} 0 {tip * 1.6:.1f} {bh:.1f} 0 {bh:.1f}", "&HFFFFFF&", "&H70&",
                  layer=1, extra=r"\blur5")
        ass.shape(s, e, x - 1 + tip * 0.55, by + bh * 0.12,
                  f"m 0 0 b {tip * 0.75:.1f} {bh * 0.05:.1f} {tip * 0.75:.1f} {bh * 0.71:.1f} 0 {bh * 0.76:.1f} "
                  f"b {tip * 0.45:.1f} {bh * 0.6:.1f} {tip * 0.45:.1f} {bh * 0.16:.1f} 0 0", "&HFFFFFF&", "&H30&",
                  layer=2, extra=r"\blur1")
        rb = bh * 0.3                                    # světlé „jádro“, do kterého se čáry sbíhají
        ass.shape(s, e, x + tip * 0.45 - rb, cy - rb, rrect(2 * rb, 2 * rb, rb), "&HFFFFFF&", "&H58&", layer=2,
                  extra=r"\blur3")
    elif BAR_TIP == "spark":                             # 10. 12.: bílá jiskra na rozhraní, jemně pulzuje
        r = bh * 0.42
        sp = (f"m {r:.1f} 0 b {r * 1.12:.1f} {r * 0.88:.1f} {r * 1.12:.1f} {r * 0.88:.1f} {r * 2:.1f} {r:.1f} "
              f"b {r * 1.12:.1f} {r * 1.12:.1f} {r * 1.12:.1f} {r * 1.12:.1f} {r:.1f} {r * 2:.1f} "
              f"b {r * 0.88:.1f} {r * 1.12:.1f} {r * 0.88:.1f} {r * 1.12:.1f} 0 {r:.1f} "
              f"b {r * 0.88:.1f} {r * 0.88:.1f} {r * 0.88:.1f} {r * 0.88:.1f} {r:.1f} 0")
        cxs = x + tip * 0.9
        ass.shape(s, e, cxs - r * 1.6, cy - r * 1.6, rrect(r * 3.2, r * 3.2, r * 1.6), "&HFFFFFF&", "&H90&", layer=2,
                  extra=r"\blur6")
        ass.shape(s, e, cxs - r, cy - r, sp, "&HFFFFFF&", "&H00&", layer=2, extra=r"\blur0.6")


# ---------------------------------------------------------------- animace začátku a konce duelu (9. 12. 2026)
# TikTok je kreslí jen v aplikaci (ve zprávách ani na webu nejsou – ověřeno 9. 12.), proto vlastní verze ve stejném
# duchu: začátek = růžové a tyrkysové paprsky, dva rozzlobení smajlíci s rukavicemi do sebe narazí, záblesk;
# konec = velké WIN / LOSE / DRAW (Anton) a pod ním smajlík. Emoji z barevného písma (Noto Color Emoji / Segoe).
DUEL_BAR_H = float(os.getenv("OVERLAY_DUEL_BAR_H", "23"))   # výška pruhu se skóre v px webu TikToku (lišta 765 px); web 20, aplikace ~30, Jakub 9. 12.: 26, 10. 12.: 23
DUEL_PINK, DUEL_TEAL = "&H693AFF&", "&HCED300&"            # #FF3A69 / #00D3CE – jako rukavice v odpočtu
DUEL_INTRO, DUEL_OUTRO = 2.0, 3.0                          # s
DUEL_FPS = 25                                              # snímků za s u pohybu smajlíků (obrázková vrstva)
_EMOJI_IMGS: dict = {}


def star(r: float) -> str:
    """Pěticípá hvězdička (vektor) o poloměru r, střed v (r, r)."""
    import math
    pts = []
    for k in range(10):
        rr = r if k % 2 == 0 else r * 0.45
        a = -math.pi / 2 + k * math.pi / 5
        pts.append(f"{r + rr * math.cos(a):.1f} {r + rr * math.sin(a):.1f}")
    return "m " + pts[0] + " l " + " ".join(pts[1:])


def emoji_img(ch: str, size: int):
    """Barevné emoji jako průhledný obrázek (výška/šířka = size); None bez písma s emoji."""
    key = (ch, size)
    if key in _EMOJI_IMGS:
        return _EMOJI_IMGS[key]
    img = None
    try:
        from PIL import Image, ImageDraw, ImageFont
        for path in _find_font(EMOJI_FONTS):
            f = None
            for px in (109, 128, 96):                      # Noto Color Emoji má jen bitmapy 109 px
                try:
                    f = ImageFont.truetype(path, px)
                    break
                except OSError:
                    continue
            if f is None:
                continue
            canvas = Image.new("RGBA", (320, 320), (0, 0, 0, 0))
            ImageDraw.Draw(canvas).text((160, 160), ch, font=f, embedded_color=True, anchor="mm")
            bb = canvas.getbbox()
            if not bb:
                continue
            im = canvas.crop(bb)
            k = size / max(im.size)
            img = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
            break
    except Exception as ex:                                # bez Pillow / písma → animace jen titulky
        print(f"Emoji pro duel nejdou ({type(ex).__name__}: {ex})")
    _EMOJI_IMGS[key] = img
    return img


def duel_fighter(size: int, flip: bool):
    """Rozzlobený smajlík 😤 s rukavicí 🥊 vpředu (na straně soupeře); flip = pravá strana (zrcadlově)."""
    face, glove = emoji_img("😤", size), emoji_img("🥊", round(size * 0.62))
    if face is None:
        return None
    from PIL import Image
    w = round(size * 1.35)
    im = Image.new("RGBA", (w, size), (0, 0, 0, 0))
    im.alpha_composite(face, (0, (size - face.height) // 2))
    if glove is not None:
        im.alpha_composite(glove, (w - glove.width, size - glove.height - round(size * 0.04)))
    return im.transpose(Image.FLIP_LEFT_RIGHT) if flip else im


def _ease_out(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def build_duel_intro(ass: Ass, s0: float, rect: tuple[int, int, int, int], i: int,
                     sides: tuple | None = None) -> None:
    """Úvod duelu jako v aplikaci TikToku: zleva růžová a zprava tyrkysová „šipka“ (široký klín) najedou proti sobě,
    na nich profilovky obou soupeřek v kroužku, uprostřed do sebe narazí rozzlobení smajlíci s rukavicemi, záblesk
    a barevné kuličky. sides = ((fotka, iniciála), (fotka, iniciála)) pro naši a soupeřovu stranu."""
    import math
    rx, ry, rw, rh = rect
    cx, cy = rx + rw // 2, ry + round(rh * 0.47)
    s1 = s0 + DUEL_INTRO
    T_IN = 320                                             # ms – klíny najedou
    out_fade = 420
    # klíny: tlustá šipka „>“ (vlevo) / „<“ (vpravo), hrot kousek před středem; průsvitná výplň + světlejší vnitřní
    # pruh, rozmazané okraje; vyjedou zvenku, drží a na konci zmizí
    T = rw * 0.20                                          # tloušťka ramene (vodorovně)
    H = rh * 0.62                                          # výška šipky
    A = rw * 0.40                                          # jak daleko od hrotu sahají ramena
    gap = rw * 0.015
    for side, col in ((0, DUEL_PINK), (1, DUEL_TEAL)):
        sg = -1 if side == 0 else 1                        # vlevo ramena doleva od hrotu
        vx = cx + sg * gap
        half = rf"\clip({rx},{ry},{cx},{ry + rh})" if side == 0 else rf"\clip({cx},{ry},{rx + rw},{ry + rh})"

        def chevron(t: float, inset: float = 0.0) -> str:
            ox = vx + sg * inset                           # hrot (posunutý dovnitř u vnitřního pruhu)
            # pořadí: vnější horní roh → vnitřní horní → hrot → vnitřní dolní → vnější dolní → vnitřní hrot
            pts = [(ox + sg * A, cy - H / 2), (ox + sg * (A - t), cy - H / 2), (ox, cy),
                   (ox + sg * (A - t), cy + H / 2), (ox + sg * A, cy + H / 2), (ox + sg * t, cy)]
            return "m " + " l ".join(f"{x - rx:.0f} {y - ry:.0f}" for x, y in pts)

        dx = sg * rw * 0.55                                # odkud najedou
        for shape, alpha, blur, lay in ((chevron(T), "&H60&", round(T * 0.10), 7),
                                        (chevron(T * 0.34, T * 0.33), "&H30&", round(T * 0.06), 7)):
            ass.add(s0, s1, "Shape", rf"{{\an7\move({rx + dx:.0f},{ry},{rx},{ry},0,{T_IN})\p1\bord0\shad0\c{col}"
                                     rf"\1a{alpha}\blur{max(2, blur)}{half}\fad(60,{out_fade})}}{shape}", lay)
    # profilovky v kroužku s barevným okrajem (na klínech, ve výšce středu)
    av = round(min(rw * 0.17, rh * 0.13))
    for side in (0, 1):
        photo, ini = (sides[side] if sides else (None, "?"))
        ring_rgb = ass_rgb(DUEL_PINK if side == 0 else DUEL_TEAL)
        ax = round(rx + rw * (0.19 if side == 0 else 0.81) - av / 2)
        ay = round(cy - av / 2)
        if photo is not None:
            ass.fx.avatar(s0 + T_IN / 1000, s1 - out_fade / 1000, ax, ay, f"duel{side}_{i}", photo, av, z=5,
                          ring=(ring_rgb, max(3, round(av * 0.06))), pop=True)
        else:                                              # bez fotky barevné kolečko s iniciálou
            col = DUEL_PINK if side == 0 else DUEL_TEAL
            ass.shape(s0 + T_IN / 1000, s1, ax, ay, rrect(av, av, av / 2), col, layer=8, extra=rf"\fad(150,{out_fade})")
            ass.add(s0 + T_IN / 1000, s1, "Text", rf"{{\an5\pos({ax + av // 2},{ay + av // 2})\b1\fs{round(av * 0.45)}"
                                                  rf"\fad(150,{out_fade})}}{ini}", 8)
    # smajlíci (obrázková vrstva po snímcích): vyjedou, náraz, odraz, drží, zmenší se a zmizí
    fs = round(min(rw * 0.16, rh * 0.12))
    imgs = [duel_fighter(fs, False), duel_fighter(fs, True)]
    if None not in imgs:
        fw = imgs[0].width
        T_START, T_HIT, T_BACK, T_OUT = 0.15, 0.50, 0.70, 1.60
        meet, rest = round(fw * 0.47), round(fw * 0.58)
        start_off = round(rw * 0.30)

        def place(t: float) -> tuple[float, float]:
            if t < T_HIT:
                return start_off + (meet - start_off) * _ease_out((t - T_START) / (T_HIT - T_START)), 1.0
            if t < T_BACK:
                x = (t - T_HIT) / (T_BACK - T_HIT)
                return meet + (rest - meet) * _ease_out(x), 1.0 + 0.14 * math.sin(math.pi * x)
            if t < T_OUT:                                  # jemně se přetlačují
                return rest - fw * 0.03 * math.sin((t - T_BACK) * 2 * math.pi * 2.5), 1.0
            x = (t - T_OUT) / (DUEL_INTRO - T_OUT)
            return rest, max(0.05, 1.0 - _ease_out(x))

        steps = [T_START + k / DUEL_FPS for k in range(round((DUEL_INTRO - T_START) * DUEL_FPS))]
        for k, t in enumerate(steps):
            t_next = steps[k + 1] if k + 1 < len(steps) else DUEL_INTRO
            d, sc = place(t)
            for side, im in enumerate(imgs):
                w2, h2 = max(4, round(im.width * sc)), max(4, round(im.height * sc))
                x = cx - d - w2 / 2 if side == 0 else cx + d - w2 / 2
                ass.fx.image(s0 + t, s0 + t_next, x, cy - h2 / 2, ("duel_f", side, fs, w2),
                             lambda im=im, w2=w2, h2=h2: im.resize((w2, h2)), z=6)
        hit = round(T_HIT * 1000)
    else:
        hit = 500
    # záblesk při nárazu (bílé jádro + žlutá záře)
    clip = rf"\clip({rx},{ry},{rx + rw},{ry + rh})"
    for r_mul, col, a0 in ((1.0, "&H7FE9FF&", "&H40&"), (0.55, "&HFFFFFF&", "&H00&")):
        rr = round(fs * r_mul)
        ass.add(s0, s1, "Shape", rf"{{\an5\pos({cx},{cy})\p1\bord0\shad0\c{col}\blur{round(rr * 0.45)}\1a&HFF&"
                                 rf"\fscx20\fscy20\t({hit},{hit + 1},\1a{a0})\t({hit},{hit + 240},\fscx140\fscy140)"
                                 rf"\t({hit + 140},{hit + 520},\1a&HFF&){clip}}}{rrect(2 * rr, 2 * rr, rr)}", 8)
    # barevné kuličky kolem středu (jako v aplikaci) – po nárazu odletí a pomalu plují
    for j, (col, ang, dist, r) in enumerate(((DUEL_PINK, 200, 0.20, 0.022), ("&H3CD7FF&", 235, 0.16, 0.016),
                                              (DUEL_TEAL, 20, 0.20, 0.020), ("&H3CD7FF&", 140, 0.17, 0.014),
                                              (DUEL_PINK, 300, 0.14, 0.013), (DUEL_TEAL, 60, 0.15, 0.015))):
        a = math.radians(ang)
        x2, y2 = cx + rw * dist * math.cos(a), cy + rh * dist * 0.8 * math.sin(a)
        x3, y3 = x2 + rw * 0.02 * math.cos(a), y2 + rh * 0.02 * math.sin(a) - rh * 0.01
        rr = round(rw * r)
        ass.add(s0 + hit / 1000, s1, "Shape", rf"{{\an5\move({cx},{cy},{x2:.0f},{y2:.0f},0,350)\p1\bord0\shad0\c{col}"
                                              rf"\blur1\fad(80,{out_fade})}}{rrect(2 * rr, 2 * rr, rr)}", 8)
    ass.slots.append((s0, s1))                             # oznámení uprostřed počkají


def build_duel_outro(ass: Ass, t0: float, rect: tuple[int, int, int, int], big: str) -> None:
    """Konec duelu: velké WIN / LOSE / DRAW (Anton, naskočí) a pod ním smajlík 🥳 / 😭 / 🤝."""
    import math
    rx, ry, rw, rh = rect
    cx = rx + rw // 2
    ty = ry + round(rh * 0.40)
    t1 = t0 + DUEL_OUTRO
    fsz = round(min(rw * 0.30, rh * 0.16))
    face, edge = {"WIN": (GOLD, "&H0A4FB8&"), "LOSE": ("&HE6E3BE&", "&H5E5A2A&"),
                  "DRAW": ("&HE0E0E0&", "&H555555&")}[big]
    ass.add(t0, t1, "Big", rf"{{\an5\pos({cx},{ty})\fn{ALERT_FONT}\fs{fsz}\i1\fsp4\c{face}\3c{edge}\bord{max(2, round(fsz * 0.05))}"
                           rf"\shad{max(1, round(fsz * 0.03))}\fscx35\fscy35\t(0,220,\fscx118\fscy118)\t(220,400,\fscx100\fscy100)"
                           rf"\fad(80,380)}}{big}", 9)
    if big == "WIN":                                       # zlaté jiskry kolem nápisu
        for j in range(14):
            a = 2 * math.pi * j / 14
            d = rw * (0.30 + 0.08 * (j % 3))
            x2, y2 = cx + d * math.cos(a), ty + d * 0.6 * math.sin(a)
            sz = round(fsz * (0.10 + 0.04 * (j % 2)))
            ass.add(t0 + 0.15, t0 + 1.6, "Shape", rf"{{\an5\move({cx},{ty},{x2:.0f},{y2:.0f},0,700)\p1\bord0\shad0\c{GOLD}"
                                                  rf"\blur1\fad(0,600)\frz{j * 25}}}{star(sz)}", 8)
    ch = {"WIN": "🥳", "LOSE": "😭", "DRAW": "🤝"}[big]
    es = round(min(rw * 0.30, rh * 0.20))
    base = emoji_img(ch, es)
    if base is None:
        return
    ey = ty + round(fsz * 0.55)                            # horní okraj smajlíka pod nápisem
    T_POP, T_OUT = 0.35, DUEL_OUTRO - 0.4
    steps = [0.12 + k / DUEL_FPS for k in range(round(T_POP * DUEL_FPS) + 1)]
    steps += [steps[-1] + k / 12 for k in range(1, round((T_OUT - steps[-1]) * 12))]   # „život“ 12 fps
    steps += [T_OUT + k / DUEL_FPS for k in range(round((DUEL_OUTRO - T_OUT) * DUEL_FPS))]
    for k, t in enumerate(steps):
        t_next = steps[k + 1] if k + 1 < len(steps) else DUEL_OUTRO
        if t < 0.12 + T_POP:                               # naskočí 30 % → 115 % → 100 %
            x = (t - 0.12) / T_POP
            sc, dx, dy = (0.3 + 0.85 * _ease_out(x / 0.7)) if x < 0.7 else 1.15 - 0.15 * (x - 0.7) / 0.3, 0, 0
        elif t < T_OUT:
            ph = (t - 0.12 - T_POP) * 2 * math.pi
            if big == "LOSE":                              # vzlyká – třese se do stran
                sc, dx, dy = 1.0, es * 0.035 * math.sin(ph * 3), 0
            elif big == "WIN":                             # poskakuje
                sc, dx, dy = 1.0, 0, -abs(es * 0.08 * math.sin(ph * 1.2))
            else:
                sc, dx, dy = 1.0 + 0.03 * math.sin(ph), 0, 0
        else:
            sc, dx, dy = max(0.05, 1 - _ease_out((t - T_OUT) / (DUEL_OUTRO - T_OUT))), 0, 0
        w2 = max(4, round(base.width * sc))
        h2 = max(4, round(base.height * sc))
        ass.fx.image(t0 + t, t0 + t_next, cx - w2 / 2 + dx, ey + (es - h2) / 2 + dy, ("duel_e", ch, es, w2),
                     lambda w2=w2, h2=h2: base.resize((w2, h2)), z=6)


CARD_LOOK = {                                            # typ karty → (emoji náhradou za ikonku, popisek)
    "USE_CRITICAL_STRIKE_CARD": ("💥", None), "USE_TOP_2_CARD": ("⭐", "Top 2"), "USE_TOP_3_CARD": ("⭐", "Top 3"),
    "USE_SMOKE_CARD": ("🌫️", "Mlha"), "USE_SPECIAL_EFFECT_CARD": ("🔨", "Omráčení"), "USE_EXTRA_TIME_CARD": ("⏱️", None),
}


def build_battle_boosts(ass: Ass, b: dict, ours: str | None, vt, battle_end: float, bx: int, bw: int, y: int,
                        k: float) -> None:
    """9. 12.: aktivní karty v duelu – štítek pod odznakem WIN na straně, které karta platí: ikonka karty (z TikToku,
    náhradou emoji), popisek (×5 / +10 s / Mlha …) a odpočet; víc karet na jedné straně vedle sebe."""
    cards = sorted(b.get("cards") or [], key=lambda c: c["t"])
    if not cards:
        return
    anchors = list((b.get("anchors") or {}).keys()) or list({k_ for _, sc in b["scores"] for k_ in sc})
    me = ours if ours in anchors or not anchors else anchors[0]
    urls = [c["img"] for c in cards if c.get("img") and c["img"] not in ass.duel_photos]
    if urls:
        ass.duel_photos.update(fetch_url_images(urls, "Ikonky karet v duelu"))
    h = round(28 * k)
    fs = max(10, round(16 * k))
    busy: dict[int, list[tuple[float, float, float]]] = {0: [], 1: []}   # (od, do, šířka) – skládání vedle sebe
    for n, c in enumerate(cards):
        s0, s1 = c["t"], min(c["t"] + max(c["dur"], 1.0), battle_end)
        if s1 <= s0 or s0 < b["start"] - 5:
            continue
        side = 0 if (c["to"] == me or (me is None and not c["to"])) else 1
        emo, label = CARD_LOOK.get(c["type"], ("🃏", None))
        if c["type"] == "USE_CRITICAL_STRIKE_CARD":
            label = f"×{c.get('mult') or 5}"
        elif c["type"] == "USE_EXTRA_TIME_CARD":
            label = f"+{c.get('extra') or 10} s"
        label = label or "Karta"
        timed = c["type"] != "USE_EXTRA_TIME_CARD"
        wid = round(h + 10 * k + text_w(label + (" 30s" if timed else ""), fs, True) + 12 * k)
        off = sum(w_ + 6 * k for a_, z_, w_ in busy[side] if a_ < s1 and s0 < z_)
        busy[side].append((s0, s1, wid))
        x = bx + off if side == 0 else bx + bw - off - wid
        a, z = vt(s0), vt(s1)
        ass.shape(a, z, x, y, rrect(wid, h, h / 2), "&H000000&", "&H80&", layer=3, extra=r"\fad(200,200)")
        icon = ass.duel_photos.get(c.get("img")) or emoji_img(emo, h)
        if icon is not None:
            isz = h - round(4 * k)
            ass.fx.image(a, z, x + round(3 * k), y + round(2 * k), ("card", c["type"], isz),
                         lambda icon=icon, isz=isz: icon.convert("RGBA").resize((isz, isz)), z=5)
        tx = x + h + round(4 * k)
        col = "&H15CEFA&"                                # žlutá jako odměna mise
        if not timed:
            ass.add(a, z, "Text", rf"{{\an4\pos({tx},{y + h // 2})\b1\fs{fs}\bord0\shad0\c{col}\fad(200,200)}}{label}", 4)
            continue
        t = s0
        while t < s1:                                    # odpočet po vteřinách
            left = max(int(s0 + c["dur"] - t + 0.999), 0)
            ass.add(vt(t), vt(min(t + 1, s1)), "Text",
                    rf"{{\an4\pos({tx},{y + h // 2})\b1\fs{fs}\bord0\shad0\c{col}}}{label}{{\c&HFFFFFF&}} {left}s", 4)
            t += 1


def duel_sides(ass: Ass, b: dict, ours: str | None) -> tuple:
    """((fotka, iniciála) naše, (fotka, iniciála) soupeř) pro úvod duelu – profilovky z události o duelu."""
    anchors = b.get("anchors") or {}
    me = ours if ours in anchors else next(iter(anchors), None)
    opp = next((k for k in anchors if k != me), None)
    urls = [a.get("avatar") for a in anchors.values() if a.get("avatar") and a.get("avatar") not in ass.duel_photos]
    if urls:
        ass.duel_photos.update(fetch_url_images(urls, "Profilovky soupeřek v duelu"))
    out = []
    for k in (me, opp):
        a = anchors.get(k) or {}
        out.append((ass.duel_photos.get(a.get("avatar")), initial(a.get("nick") or a.get("display_id") or "?")))
    return tuple(out)


def build_battles(ass: Ass, battles: list[dict], ours: str | None, vt, video_end: float) -> None:
    u = ass.u
    bh = round(30 * u)
    fs = round(24 * u)
    for i, b in enumerate(battles):
        stop = battle_window(b, battles[i + 1] if i + 1 < len(battles) else None, video_end)
        # vítězné kolo jen dokud jsou na obraze okna duelu: po odpojení soupeře pruh, skóre a WIN/LOSE zmizí
        # (29. 11.: duel skončil a pruh visel přes obraz Adél samotné až do konce videa – RESULT_HOLD 180 s).
        # Duel skončený už v předchozím dílu se přenese jen s okny na začátku dílu (29. 11. díl 4 byl celý bez oken).
        # Když duel skončil v tomhle videu a okna se v něm nenašla vůbec (detekce selhala), zůstane pevná doba.
        # 6. 12.: duel bez konce (vysílání skončilo uprostřed, FINISH nepřišel) – pruh visel ještě 60 s po posledním
        # skóre přes obraz Adél samotné → stejné oříznutí podle oken od posledního skóre
        ref = b["finish"] or b["end_at"] or (b["scores"][-1][0] if b["scores"] else None)
        if ref and (ass.geo.crops or vt(ref) < 0):
            cut = duel_view_end(ass.geo.crops, max(vt(ref), 0.0))
            if cut < vt(stop):
                stop = max(ref, stop + (cut - vt(stop)))
        s0, s1 = vt(b["start"]), vt(stop)
        if os.getenv("OVERLAY_DEBUG"):
            print(f"Duel {i + 1}: začátek {s0:.1f} s, konec {vt(b['finish']) if b['finish'] else None} s, "
                  f"pruh do {s1:.1f} s; okna duelu: {[(round(c[0], 1), round(c[1], 1)) for c in ass.geo.crops]}")
        for probe_t in (s0 + min(10.0, max(s1 - s0, 0) / 2), max(s0, 0.0) + 0.5, s0 + 1.0):
            (rx, ry, rw, rh), cropped = ass.geo.at(probe_t)
            if cropped:
                break
        if cropped:                                      # výřez s okny duelu: pruh přes horní okraj oken (jako web)
            bx, bw, by = rx + round(6 * u), rw - round(12 * u), ry + round(6 * u)
            if ass.xmas and XMAS_VIDEO_SNOW and not ass.geo.short:
                by += XMAS_SNOW_BAR                      # 16. 12.: o Vánocích pod sněhovou čepici okna
        else:                                            # okna nenalezena: pruh nahoře v obraze
            bx, bw, by = rx, rw, ry + round(rh * 0.035)
        if ass.geo.short:                                # klip na výšku: pod pruhem s popiskem nahoře
            by = max(by, SHORT_CAP_Y + 210)               # 10. 12.: pod popiskem (posunutým do bezpečné zóny)
        if 0 <= s0 < video_end and (s1 - s0) > DUEL_INTRO:   # 9. 12.: úvodní animace (ne u duelu z předchozího dílu)
            build_duel_intro(ass, s0, (rx, ry, rw, rh), i, duel_sides(ass, b, ours))
        k = bw / 765                                     # px webu TikToku → px výstupu (lišta na webu 765 px)
        bh = max(12, round(DUEL_BAR_H * k))
        fs = max(12, round((19 + (DUEL_BAR_H - 20) * 0.5) * k))   # číslo roste s pruhem (o polovinu)
        panel_top = by + bh
        timeline: list[tuple[float, int, int]] = [(b["start"], 0, 0)]
        for t, sc in b["scores"]:
            me = ours if ours in sc else (next(iter(sc)) if sc else None)
            timeline.append((t, sc.get(me, 0) if me else 0, sum(v for k, v in sc.items() if k != me)))
        if b["result"]:
            me = ours if ours in b["result"] else next(iter(b["result"]))
            timeline.append((b["finish"], b["result"].get(me, 0), sum(v for k, v in b["result"].items() if k != me)))
        # pruh se skóre – 9. 12.: přírůstek jako v aplikaci TikToku: číslo rychle „naroluje“ ze staré hodnoty na novou,
        # blikne (zvětší se s bílou září) a pruh se k nové hodnotě dosune plynule (ne skokem)
        def frac_of(mine: int, other: int) -> float:
            return 0.5 if mine + other == 0 else min(max(mine / (mine + other), 0.08), 0.92)

        ROLL, STEPS = 0.45, 12                           # 9. 12.: 12 kroků ≈ 27 snímků/s – plynulý posun pruhu
        glow = max(1, round(1.6 * k, 1))                 # 9. 12. (Jakub): ať to nesvítí tolik – slabší a poloprůhledná záře
        pop = (rf"\3c&HFFFFFF&\3a&H90&\t(0,90,\fscx122\fscy122\bord{glow}\blur{glow})"
               rf"\t(90,330,\fscx100\fscy100\bord0\blur0)")
        prev = (0, 0)
        for j, (t, mine, other) in enumerate(timeline):
            s = vt(t)
            e = vt(timeline[j + 1][0]) if j + 1 < len(timeline) else vt(stop)
            if e <= s:
                prev = (mine, other)
                continue
            pm, po = prev
            anim = j > 0 and (mine != pm or other != po) and e - s > ROLL + 0.1
            pieces = []                                  # (od, do, mine, other, frac, pop_mine, pop_other)
            if anim:
                for n in range(STEPS):
                    q = (n + 1) / (STEPS + 1)
                    a_, z_ = s + ROLL * n / STEPS, s + ROLL * (n + 1) / STEPS
                    mi, ot = round(pm + (mine - pm) * q), round(po + (other - po) * q)
                    fr = frac_of(pm, po) + (frac_of(mine, other) - frac_of(pm, po)) * _ease_out(q)
                    pieces.append((a_, z_, mi, ot, fr, False, False))
                pieces.append((s + ROLL, e, mine, other, frac_of(mine, other), mine != pm, other != po))
            else:
                pieces.append((s, e, mine, other, frac_of(mine, other), False, False))
            for a_, z_, mi, ot, fr, pop_m, pop_o in pieces:
                bar_tiktok(ass, a_, z_, bx, by, bw, bh, round(bw * fr))
            # 9. 12. (Jakub): číslo nenaroluje – hned skočí na novou hodnotu a blikne (pruh se dál dosouvá plynule)
            ass.add(s, e, "Text", rf"{{\an4\pos({bx + round(8*k)},{by + bh // 2})\b1\fs{fs}\bord0\shad0"
                                  rf"{pop if anim and mine != pm else ''}}}" + num(mine), layer=3)
            ass.add(s, e, "Text", rf"{{\an6\pos({bx + bw - round(8*k)},{by + bh // 2})\b1\fs{fs}\bord0\shad0"
                                  rf"{pop if anim and other != po else ''}}}" + num(other), layer=3)
            prev = (mine, other)
        # „jazyk“ pod lištou (web TikToku 3. 12.): odpočet s rukavicemi, posledních 10 s žluté číslo, po konci fialový
        # se sčítáním (budík), pak „Vítězné kolo“ s odpočtem 3:00
        th, cx = round(30 * k), bx + bw // 2
        fst = max(10, round(16 * k))
        T_BLACK, T_PURPLE = ("&H000000&", "&H66&"), ("&H5B2E99&", "&H33&")   # rgba(0,0,0,.6) / rgba(153,46,91,.8)

        def tongue_at(s0: float, s1: float, w: float, col: tuple, r: float = 8) -> float:
            x0 = cx - w / 2
            ass.shape(s0, s1, x0, panel_top, tongue(w, th, r * k), col[0], col[1], layer=3)
            return x0

        def gloves(s0: float, s1: float, x: float, y0: float | None = None) -> None:
            sc = round(100 * 21 * k / 220, 1)                # svg 220×140 → 21×13 px webu
            y = (panel_top if y0 is None else y0) + (th - 13 * k) / 2
            bord = round(1.378 * 21 * k / 22 / 2, 2)
            for d, col, fill in ((GLOVE_PINK, "&H693AFF&", True), (GLOVE_PINK_CUFF, "&H693AFF&", False),
                                 (GLOVE_TEAL, "&HCED300&", True), (GLOVE_TEAL_CUFF, "&HCED300&", False)):
                look = rf"\c{col}\bord0" if fill else rf"\1a&HFF&\3c{col}\bord{bord}"
                ass.add(s0, s1, "Shape", rf"{{\an7\pos({round(x)},{round(y)})\p1\shad0\fscx{sc}\fscy{sc}{look}}}{d}", 4)

        def timer(s0: float, s1: float, left: int, y0: float | None = None) -> None:
            x0 = cx - 42 * k                             # podklad a rukavice kreslí jednou celý odpočet (níže)
            tx = x0 + 33 * k
            ty = (panel_top if y0 is None else y0) + th // 2
            if left > 10:
                ass.add(s0, s1, "Text", rf"{{\an4\pos({round(tx)},{ty})\b1\fs{fst}\bord0\shad0}}"
                                        rf"{left // 60:02d}:{left % 60:02d}", 4)
            else:                                        # posledních 10 s: velké žluté číslo, při změně poskočí
                ass.add(s0, s1, "Text", rf"{{\an4\pos({round(tx + 6 * k)},{ty})\b1\fs{round(fst * 1.3)}"
                                        rf"\c&H15CEFA&\bord0\shad0\fscx130\fscy130\t(0,200,\fscx100\fscy100)}}{left}", 4)

        end_at = min(x for x in (b["end_at"], b["finish"]) if x) if (b["end_at"] or b["finish"]) else None
        # bonusová mise (3. 12., web TikToku): ohlášení → cíl (👤 0/2 | 49s) → nesplněno / „2× více dárkových bodů“
        # s odpočtem; po tu dobu jazyk ukazuje misi místo odpočtu duelu
        mspans: list[tuple[float, float]] = []
        m = b.get("mission") or {}
        YEL = "&H15CEFA&"

        def mtext(s0: float, s1: float, parts: list, col: tuple = T_BLACK, icon: bool = False) -> None:
            if s1 <= s0:
                return
            fsz = lambda sc: round(fst * sc)
            wid = sum(text_w(re.sub(r"\d", "0", t), fsz(sc), True) for t, _, sc in parts)
            iw = round(15 * k) if icon else 0
            w = 22 * k + iw + (6 * k if icon else 0) + wid
            tongue_at(s0, s1, w, col, r=12)                 # 9. 12. (Jakub): mise o trochu zaoblenější
            # ikonka jako kresba ve stejném řádku jako text → \an5 vycentruje celek přesně (3. 12.: „Cíl dárce“ ujížděl)
            ico = (rf"{{\p1\c&HFFFFFF&}}{person_icon(iw)}{{\p0}}\h\h" if icon else "")
            txt = "".join(rf"{{\c{c or '&HFFFFFF&'}\fs{fsz(sc)}}}{t}" for t, c, sc in parts)
            ass.add(s0, s1, "Text", rf"{{\an5\pos({round(cx)},{panel_top + th // 2})\b1\bord0\shad0}}" + ico + txt, 4)

        lim = end_at or b["finish"] or stop
        if m.get("preview"):
            t = m["preview"]
            for dur, key, el in m.get("preview_steps") or []:
                z_ = min(t + dur, lim)
                if z_ > t:
                    if "bonusMission" in key:
                        mtext(vt(t), vt(z_), [("Bonusová mise  ", None, 1), (f"{el.get('dur', '')}s", YEL, 1)])
                    elif "gifter" in key:
                        mtext(vt(t), vt(z_), [(f"Cíl dárce: {m.get('goal') or ''}", None, 1)], icon=True)
                    else:
                        mtext(vt(t), vt(z_), [(f"×{el.get('multi') or m.get('multi', 2)}", YEL, 1.25)])
                    mspans.append((t, z_))
                t += dur
        if m.get("target") and m.get("target_dur"):
            t_lim = m["target"] + m["target_dur"]
            t_end = min(m.get("settle") or t_lim, t_lim + 2, lim)
            goal, t = m.get("goal") or 0, m["target"]
            while t < t_end:
                nxt = min(t + 1, t_end)
                prog = max([pg for ut, pg in m["updates"] if ut <= t] or [0])
                left = max(int(t_lim - t + 0.999), 0)
                mtext(vt(t), vt(nxt), [(f"{min(prog, goal)}/{goal}", None, 1), ("  |  ", "&H9A9A9A&", 0.9),
                                       (f"{left}s", None, 1)], icon=True)
                t = nxt
            if t_end > m["target"]:
                mspans.append((m["target"], t_end))
            st = m.get("settle")
            if st and m.get("result") == "FAILED":
                z_ = min(st + 6, lim)
                mtext(vt(st), vt(z_), [("Cíle se nepodařilo dosáhnout", None, 1)])
                mspans.append((st, z_))
            elif st and m.get("result"):
                r0, rd = m.get("reward") or st, m.get("reward_dur") or 60
                r_end = min(m.get("reward_end") or r0 + rd, r0 + rd, lim)
                t = st
                while t < r_end:
                    nxt = min(t + 1, r_end)
                    left = max(int(r_end - t + 0.999), 0)
                    mtext(vt(t), vt(nxt), [(f"{m.get('multi', 2)}× více dárkových bodů  ", None, 1), (f"{left}s", None, 1)],
                          col=T_PURPLE)
                    t = nxt
                if r_end > st:
                    mspans.append((st, r_end))

        def free_of_mission(a_: float, z_: float) -> list[tuple[float, float]]:
            out = [(a_, z_)]
            for ms, me in mspans:
                out = [piece for x0_, x1_ in out for piece in ((x0_, min(x1_, ms)), (max(x0_, me), x1_)) if piece[1] > piece[0]]
            return out

        if b["end_at"]:
            for a_, z_ in free_of_mission(b["start"], end_at):
                x0 = tongue_at(vt(a_), vt(z_), 84 * k, T_BLACK)
                gloves(vt(a_), vt(z_), x0 + 10 * k)
            # 9. 12. (Jakub): během mise zůstává mise v jazyku a odpočet duelu se „přilepí“ pod ni jako malá bublina
            my = panel_top + th + round(4 * k)

            def in_mission(a_: float, z_: float) -> list[tuple[float, float]]:
                free = free_of_mission(a_, z_)
                out, cur = [], a_
                for f0, f1 in free:
                    if f0 > cur:
                        out.append((cur, f0))
                    cur = max(cur, f1)
                if cur < z_:
                    out.append((cur, z_))
                return out

            for a_, z_ in in_mission(b["start"], end_at):
                ass.shape(vt(a_), vt(z_), cx - 42 * k, my, rrect(84 * k, th, th / 2), T_BLACK[0], T_BLACK[1], layer=3)
                gloves(vt(a_), vt(z_), cx - 32 * k, my)
            t = b["start"]
            while t < end_at:
                left = max(int(end_at - t + 0.999), 0)
                for a_, z_ in free_of_mission(t, min(t + 1, end_at)):
                    timer(vt(a_), vt(z_), left)
                for a_, z_ in in_mission(t, min(t + 1, end_at)):
                    timer(vt(a_), vt(z_), left, my)
                t += 1
        if b["finish"] and end_at and b["finish"] - end_at > 0.5:   # sčítání výsledku (fialový jazyk s budíkem)
            x0 = tongue_at(vt(end_at), vt(b["finish"]), 84 * k, T_PURPLE)
            d = 18 * k
            cx0, cy0 = round(cx - d / 2), round(panel_top + (th - d) / 2)
            ass.add(vt(end_at), vt(b["finish"]), "Shape", rf"{{\an7\pos({cx0},{cy0})\p1\shad0\1a&HFF&\3c&HFFFFFF&"
                    rf"\bord{max(1, round(1.6 * k, 1))}}}{circle(d / 2)}", 4)
            ass.add(vt(end_at), vt(b["finish"]), "Shape", rf"{{\an7\pos({cx0},{cy0})\p1\shad0\bord0\c&HFFFFFF&}}"
                    rf"{clock_hands(d)}", 4)

        def winner_round(s0: float, s1: float, t_finish: float) -> None:
            """„Vítězné kolo 02:59“ – odpočet 3 minut od konce duelu (po vteřinách, do konce zobrazení)."""
            x0 = tongue_at(s0, s1, 147 * k, T_BLACK)
            t = s0
            while t < s1:
                left = max(int(180 - (t - t_finish) + 0.999), 0)
                ass.add(t, min(t + 1, s1), "Text", rf"{{\an4\pos({round(x0 + 8 * k)},{panel_top + th // 2})\b1\fs{fst}\bord0\shad0}}"
                                                   rf"Vítězné kolo  {left // 60:02d}:{left % 60:02d}", 4)
                t += 1
        # odznaky v rozích oken: během duelu série výher („WIN x8“), po konci WIN xN / LOSE
        fsb, bdh = max(10, round(17 * k)), round(26 * k)
        by2 = round(panel_top + (th - bdh) / 2)          # 3. 12.: na úrovni jazyka pod lištou (bez řady top dárců jako na webu)

        def badge(s0: float, s1: float, side: int, label: str, col: str, n: int | None = None) -> None:
            """Odznak v rohu okna. n = série výher → TikTok styl „WIN x N“ (žluté kurzívou WIN, bílé x N)."""
            if s1 <= s0:
                return
            fsn = round(fsb * 0.82)
            if n is not None:
                tail = f" x {n}"
                inner = text_w("WIN", fsb, True) * 1.08 + text_w(tail, fsn, True)
                text = (rf"{{\b1\i1\fs{fsb}\c{WIN_YELLOW}\3c&H1A4A80&\bord{max(1, round(1.2*k, 1))}}}WIN"
                        rf"{{\i0\fs{fsn}\c&HFFFFFF&\bord0}}{tail}")
            else:
                inner = text_w(label, fsb, True)
                text = rf"{{\b1\i1\fs{fsb}\c{col}}}{label}"
            bwid = round(inner + 20 * k)
            xx = bx if side == 0 else bx + bw - bwid
            ass.shape(s0, s1, xx, by2, rrect(bwid, bdh, bdh / 2), "&H000000&", "&HB3&", layer=3, extra=r"\fad(200,200)")
            ass.add(s0, s1, "Text", rf"{{\an5\pos({round(xx + bwid / 2)},{by2 + bdh // 2})\fad(200,200)}}" + text, 4)

        def sides(d: dict) -> tuple[int, int]:
            if not d:
                return 0, 0
            me = ours if ours in d else next(iter(d))
            return int(d.get(me, 0)), int(max((v for k, v in d.items() if k != me), default=0))

        streak = sides(b["combo"])
        if not b["combo"]:                              # TikTok sérii neposlal → spočítej z předchozích duelů v záznamu
            won = 0                                      # 9. 12.: dřív „k“ – přepsalo měřítko k (šířka odznaků)
            for prev in reversed(battles[:i]):
                if prev.get("won") is True:
                    won += 1
                else:
                    break
            streak = (won, 0)
        battle_end = b["finish"] or stop
        if os.getenv("OVERLAY_CARDS") == "1":           # 9. 12.: vypnuto, dokud nevíme, jak karty ukazuje aplikace TikToku
            build_battle_boosts(ass, b, ours, vt, battle_end, bx, bw, by2 + bdh + round(6 * k), k)
        # 3. 12.: jako TikTok – odznak u obou stran i s nulou; soupeřovu sérii známe jen ze zprávy TikToku
        for side in (0, 1) if b["combo"] else (0,):
            badge(vt(b["start"]), vt(battle_end), side, "", GOLD, n=streak[side])
        if b["finish"]:
            winner_round(vt(b["finish"]), vt(stop), vt(b["finish"]))
            final = timeline[-1]
            if final[1] == final[2]:
                labels = ("DRAW", "DRAW")
            else:
                labels = ("WIN", "LOSE") if final[1] > final[2] else ("LOSE", "WIN")
            # 2. 12.: výsledek od TikToku má přednost – u předčasně ukončeného duelu (výpadek spojení) může být
            # prohra i při vedení (82:18 → LOSE); u běžného konce sedí se skóre vždy
            tk = (b.get("outcome") or {}).get(ours) if ours else None
            if tk in ("WIN", "LOSE", "DRAW"):
                labels = {"WIN": ("WIN", "LOSE"), "LOSE": ("LOSE", "WIN"), "DRAW": ("DRAW", "DRAW")}[tk]
            b["won"] = labels[0] == "WIN"
            opp = next((a.get("display_id") or a.get("nick") for k, a in (b.get("anchors") or {}).items()
                        if k != ours and (a.get("display_id") or a.get("nick"))), None)
            ass.battle_results.append({"start": b["start"], "finish": b["finish"], "final": final[1:],
                                       "won": None if labels[0] == "DRAW" else labels[0] == "WIN", "opp": opp,
                                       "cut": bool(b.get("cut"))})
            word = {"WIN": "výhra", "LOSE": "prohra", "DRAW": "remíza"}[labels[0]]
            if DUEL_CHAPTERS:                            # 21. 12. (Jakub): duely do kapitol na YouTube už ne
                ass.chapters.append({"t": vt(b["start"]), "title": f"Duel{' s @' + clean(opp, 30) if opp else ''} – {word}",
                                     "prio": 3, "kind": "duel"})
            after = sides(b["combo_end"]) if b["combo_end"] else (
                (streak[0] + 1 if labels[0] == "WIN" else 0), (streak[1] + 1 if labels[1] == "WIN" else 0))
            for side, lab in enumerate(labels):
                if lab == "WIN":
                    badge(vt(b["finish"]), vt(stop), side, "", GOLD, n=max(after[side], 1))
                else:
                    badge(vt(b["finish"]), vt(stop), side, lab, "&HDDDDDD&")
            # velký nápis uprostřed na pár sekund (jako animace v aplikaci); oznámení uprostřed počkají
            ass.slots.append((vt(b["finish"]), vt(b["finish"]) + DUEL_OUTRO))
            big = "WIN" if labels[0] == "WIN" else ("DRAW" if labels[0] == "DRAW" else "LOSE")
            if big == "WIN" and not b.get("cut"):        # výhra duelu → kandidát na miniaturu (nápis WIN naskočil)
                ass.thumbs.append({"t": round(vt(b["finish"]) + 0.8, 2), "kind": "win", "score": int(final[1] or 0)})
            build_duel_outro(ass, vt(b["finish"]), ass.geo.at(vt(b["finish"]) + 0.5)[0], big)


SHORT_STYLE = os.getenv("OVERLAY_SHORT_STYLE", "sklo").strip().lower()   # 15. 12.: Shorts – sklo / kov / elox


def build_short_caption(ass: Ass, title: str, end: float) -> None:
    """Klip na výšku: nahoře značka a popisek momentu, na konci odkaz na celý záznam – ve stylu úvodu a závěru
    hlavního videa (10. 12.): GALERIE HANBY písmem Anton, zlatá linka, popisek ve skleněné pilulce.
    Aplikace YouTube na mobilu přes horních ~230 px a spodních ~330 px kreslí své ovládání, vpravo dole tlačítka
    a na užších displejích ořízne kraje → všechno v bezpečné zóně, šířka max. 860 px."""
    cw, ch = ass.geo.cw, ass.geo.ch
    cx = cw // 2
    NAVY = "&H4A2A1B&"
    top = SHORT_CAP_Y

    def glass(t0: float, x: float, y: float, w: float, h: float, r: float, extra: str = "") -> None:
        if SHORT_STYLE == "kov":                         # 15. 12.: broušený hliník jako panely hlavního videa
            metal_plate_ass(ass, t0, end + 1, x, y, w, h, r, 12, extra, seed=round(y))
            return
        if SHORT_STYLE == "elox":                        # zleva zlatá → vpravo modrá (jako pozadí a hlavičky)
            ass.shape(t0, end + 1, x + 4, y + 10, rrect(w - 8, h, r), "&H000000&", "&H90&", layer=12, extra=r"\blur10" + extra)
            n = 32
            for i in range(n):
                xa, xb = round(x + w * i / n), round(x + w * (i + 1) / n)
                ass.shape(t0, end + 1, x, y, rrect(w, h, r), _ass_col(_mix(GOLD_BLUE((i + 0.5) / n), (255, 255, 255), 0.6)),
                          layer=12, extra=rf"\clip({xa},{round(y) - 1},{xb},{round(y + h) + 1})" + extra)
            ass.shape(t0, end + 1, x + r * 0.6, y + 1.5, rect(w - r * 1.2, 1.5), "&HFFFFFF&", "&H30&", layer=12, extra=extra)
            ass.shape(t0, end + 1, x, y, rrect(w, h, r), "&HFFFFFF&", "&HFF&", layer=12,
                      extra=r"\bord1.4\3c&H6E7E8E&\3a&H60&" + extra)
            return
        ass.shape(t0, end + 1, x + 4, y + 10, rrect(w - 8, h, r), "&H000000&", "&H90&", layer=12, extra=r"\blur10" + extra)
        ass.shape(t0, end + 1, x, y, rrect(w, h, r), "&HFFFFFF&", "&H38&", layer=12, extra=extra)
        ass.shape(t0, end + 1, x, y, rrect(w, h, r), "&HFFFFFF&", "&HFF&", layer=12,
                  extra=r"\bord1.6\3c&HFFFFFF&\3a&H20&" + extra)

    ass.add(0, end + 1, "Text", rf"{{\an8\pos({cx},{top})\fn{ALERT_FONT}\fs62\fsp5\c&HFFFFFF&\bord0\shad3"
                                rf"\4c&H000000&\4a&H60&}}GALERIE HANBY", 13)
    ly = top + 92
    if SHORT_STYLE in ("kov", "elox"):                   # 15. 12.: linka zleva zlatá → vpravo modrá
        n = 30
        for i in range(n):
            xa = cx - 164 + 328 * i / n
            ass.shape(0, end + 1, xa, ly - 1.5, rect(328 / n + 0.6, 3), _ass_col(GOLD_BLUE((i + 0.5) / n)), layer=13)
        ass.add(0, end + 1, "Shape", rf"{{\an5\pos({cx},{ly + 1})\p1\bord0\shad0\c&HFFFFFF&\frz45}}"
                                     "m 0 0 l 8 0 l 8 8 l 0 8", 13)
    else:
        for side in (-1, 1):
            an = 6 if side < 0 else 4
            ass.add(0, end + 1, "Shape", rf"{{\an{an}\pos({cx + side * 14},{ly})\p1\bord0\shad0\c&H4AC8F2&}}"
                                         rf"m 0 0 l 150 0 l 150 3 l 0 3", 13)
        ass.add(0, end + 1, "Shape", rf"{{\an5\pos({cx},{ly + 1})\p1\bord0\shad0\c&H4AC8F2&\frz45}}m 0 0 l 8 0 l 8 8 l 0 8", 13)
    t = clean(title, 44) if title else ""
    if t:
        fs = 48
        while fs > 32 and inter_w(t, fs, "Inter-ExtraBold.otf") > 800:
            fs -= 2
        pw_ = inter_w(t, fs, "Inter-ExtraBold.otf") + 70
        py_ = ly + 22
        glass(0, cx - pw_ / 2, py_, pw_, fs + 34, (fs + 34) / 2)
        ass.add(0, end + 1, "Text", rf"{{\an5\pos({cx},{py_ + (fs + 34) / 2:.0f})\fnInter\b800\fs{fs}\c{NAVY}"
                                    rf"\bord0\shad0}}{t}", 13)
    s0 = max(end - 3.5, 0.5)                             # až na konci – během klipu by překážel animaci dárku
    ey = ch - 462                                        # nad názvem a popisem videa v aplikaci (ten začíná ~1600)
    site = clean(WATERMARK, 60)
    ew = max(inter_w("Celý záznam na YouTube", 38, "Inter-ExtraBold.otf"),
             inter_w(site, 30, "Inter-Bold.otf") if site else 0) + 80
    fd = r"\fad(300,0)"
    glass(s0, cx - ew / 2, ey, ew, 126 if site else 74, 26, fd)
    ass.add(s0, end + 1, "Text", rf"{{\an8\pos({cx},{ey + 16})\fnInter\b800\fs38\c{NAVY}\bord0\shad0{fd}}}Celý záznam na YouTube", 13)
    if site:
        ass.add(s0, end + 1, "Text", rf"{{\an8\pos({cx},{ey + 70})\fnInter\b700\fs30\c&H7A6A5E&\bord0\shad0{fd}}}{site}", 13)


def build_ass(events: list[dict], t0: float, delay: float, geo: Geo, duration: float, offset: float = 0.0,
              alltime: list[dict] | None = None, avatars: bool = True, stats: dict | None = None,
              intro: bool = False, outro: bool = False, short_title: str = "", out_len: float | None = None) -> Ass:
    """out_len = délka výstupu bez závěrečné karty (u ukázky --start/--duration jen její délka)."""
    streamer = next((e.get("streamer") for e in events if e.get("type") == "meta"), "") or ""
    ass = Ass(geo)
    ass.stats = stats or {}
    ass.stamp = datetime.fromtimestamp(t0)
    ass.xmas = xmas.active(ass.stamp.date())
    if ass.xmas:
        print("Vánoční vzhled zapnutý")
    ass.new_ids = {str(x) for x in ass.stats.get("new") or []}
    gifts = [e for e in events if e.get("type") == "gift"]
    ass.viewers = [(e["t"], int(e.get("n") or 0)) for e in events if e.get("type") == "viewers" and e.get("n")]   # 15. 12.
    ts = [e["t"] for e in events if isinstance(e.get("t"), (int, float))]
    if ts:
        ass.stream_span = (min(ts), max(ts))
    for e in events:                                     # odznaky a fotky komentujících (sběrač od 1. 12.)
        if e.get("type") == "user" and e.get("uid"):
            ass.users[str(e["uid"])] = e
    for e in gifts:                                      # starší záznamy: komentující dárce poznáme podle @jména
        if e.get("uid") and e.get("user") and str(e["uid"]) not in ass.users:
            ass.users[str(e["uid"])] = {"uid": str(e["uid"]), "user": e["user"]}
    if avatars:                                          # dárci z videa + celkové top 3 před vysíláním
        uids = [str(e.get("uid") or "") for e in gifts]
        uids += [str(r.get("user_id") or "") for r in (alltime or [])[:3]]
        ass.avatars = fetch_avatars(uids)
        ass.gift_imgs = fetch_images("gifts", [e.get("gift_id") for e in gifts])   # bubliny i velké dary
        ass.anims = fetch_anims(gift_anim_urls(events))  # 3. 12.: originální animace video dárků
    ass.face_gifts = face_gift_ids(events)
    if not geo.short:
        ass.assets = find_assets()
        if ass.assets:
            print("Obrázky po duelu: " + "; ".join(f"{k} = {', '.join(f.name for f in v)}" for k, v in ass.assets.items()))

    def vt(t: float) -> float:
        return t - t0 + delay - offset

    video_end = t0 + duration if duration else max((e["t"] for e in events), default=t0)
    end_out = out_len if out_len is not None else max(duration - offset, 0.0)
    # 3. 12.: s posunem událostí (delay −2 s) končil žebříček, komentáře i lišta 2 s před koncem videa – panely
    # mají vydržet až do konce výstupu – s kartou až do jejího konce (karta se prolíná přes ně, ne přes prázdné panely)
    panel_end = max(video_end, t0 - delay + offset + end_out + (OUTRO_LEN if outro else 0.0))   # jen panely
    if not geo.short:
        build_board(ass, gifts, lambda t: vt(t) + GIFT_LAG, panel_end, alltime)
    build_battles(ass, lag_battles(parse_battles(events), BATTLE_LAG), our_side(events, streamer), vt, video_end)
    if not geo.short:
        n0 = len(ass.lines)
        if not PLAIN:
            build_scoreboard(ass, gifts, vt, video_end)
        ass.score_lines = (n0, len(ass.lines))          # 15. 12.: schová se během přehledu ztlumených
        if ass.xmas:
            build_xmas_decor(ass, panel_end - t0 + delay - offset + 60)
        n_del = mark_deleted(events)
        if n_del:
            print(f"Smazané komentáře: {n_del}")
        build_comments(ass, sorted([e for e in events if e.get("type") == "comment"] + parse_notices(events, streamer, ass),
                                   key=lambda e: e["t"]), lambda t: vt(t) + COMMENT_LAG, panel_end, header=SCORE_H,
                       off=_dbg_off(comments_off(events, video_end), events))
    build_gifts(ass, gifts, lambda t: vt(t) + GIFT_LAG)
    build_watermark(ass, vt(video_end))
    if VIDEO_FRAME and not ass.geo.short:                # 15. 12.: rámeček kolem okna vysílání
        build_video_frame(ass, vt(video_end) + 60)
    build_duel_cards(ass, vt, video_end)
    ass.quiet = [(vt(a) + COMMENT_LAG, vt(b) + COMMENT_LAG) for a, b in comments_off(events, video_end)]
    build_center(ass, end_out)
    stamp = datetime.fromtimestamp(t0)
    if intro and offset < 1:
        build_intro(ass, stamp)
    if outro:
        build_outro(ass, end_out, stamp)
    ass.span = ((0.3 + INTRO_LEN + 0.5) if intro and offset < 1 else 0.0, end_out)   # bez úvodu a závěrečné karty
    if geo.short and SHORT_CAPTION:                      # 14. 12.: --no-caption = klip pro týdenní kompilaci
        build_short_caption(ass, short_title, end_out)
    ass.chapters = [c for c in ass.chapters if 0 <= c["t"] <= end_out + 1]
    return ass


def asset_input(path: Path, start: float, length: float) -> list[str]:
    """Vstup pro ffmpeg pro jedno okno karty po duelu: GIF / video začne od začátku přesně v čase start
    (-itsoffset) a skončí po length s (-t); když je kratší, opakuje se. Dřív běželo jedno video dokola
    od začátku záznamu a karta ho jen odkryla – začínalo uprostřed (29. 11.)."""
    ext = path.suffix.lower()
    win = ["-itsoffset", f"{max(start, 0.0):.3f}", "-t", f"{max(length, 0.1):.3f}"]
    if ext == ".gif":
        return ["-ignore_loop", "0", *win, "-i", str(path)]
    if ext in (".png", ".jpg", ".jpeg"):
        return ["-loop", "1", "-framerate", "30", *win, "-i", str(path)]
    return ["-stream_loop", "-1", *win, "-i", str(path)]


def intro_mask(w: int, h: int, r: int) -> str:
    """Maska se zaoblenými rohy (šedotónový PNG) pro rozmazané video pod skleněnou kartou úvodu."""
    from PIL import Image, ImageDraw
    import tempfile
    im = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(im).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius=r * 2, fill=255)
    p = Path(tempfile.gettempdir()) / f"overlay_intro_mask_{w}x{h}.png"
    im.resize((w, h), Image.LANCZOS).save(p)
    return str(p)


def glass_bg(w: int, h: int, kind: str = "blobs") -> str:
    """Pozadí pro vzhled skla. blobs: světlé s měkkými pastelovými skvrnami; seda: šedé s jemnými světlejšími
    a tmavšími skvrnami a přechodem; seda-vzor: šedé s přechodem a jemným úhlopříčným vzorem."""
    from PIL import Image, ImageDraw, ImageFilter
    import tempfile
    q = 4
    if kind == "blobs":
        im = Image.new("RGB", (w // q, h // q), (238, 240, 246))
        blobs = ((0.10, 0.20, 0.30, (255, 214, 140)), (0.18, 0.85, 0.28, (255, 190, 205)),
                 (0.90, 0.18, 0.30, (170, 205, 255)), (0.85, 0.88, 0.30, (150, 232, 226)),
                 (0.50, 0.05, 0.22, (230, 205, 255)), (0.50, 0.98, 0.22, (255, 220, 190)))
    else:
        im = Image.new("RGB", (w // q, h // q), (214, 218, 225))
        blobs = ((0.08, 0.15, 0.28, (240, 242, 246)), (0.20, 0.88, 0.26, (178, 184, 196)),
                 (0.92, 0.20, 0.28, (186, 192, 204)), (0.86, 0.90, 0.30, (238, 240, 245)),
                 (0.50, 0.02, 0.22, (232, 234, 240)), (0.50, 1.00, 0.22, (190, 196, 207)))
    d = ImageDraw.Draw(im)
    for cx, cy, r, col in blobs:
        R = r * w / q
        d.ellipse((cx * w / q - R, cy * h / q - R, cx * w / q + R, cy * h / q + R), fill=col)
    im = im.filter(ImageFilter.GaussianBlur(30)).resize((w, h), Image.BICUBIC)
    if kind == "seda-vzor":                              # jemný úhlopříčný vzor (světlé linky po 28 px)
        ov = Image.new("L", (w, h), 0)
        do = ImageDraw.Draw(ov)
        for k in range(-h, w, 28):
            do.line((k, h, k + h, 0), fill=34, width=9)
        im = Image.composite(Image.new("RGB", (w, h), (250, 251, 253)), im, ov.filter(ImageFilter.GaussianBlur(2)))
    p = Path(tempfile.gettempdir()) / f"overlay_glass_bg_{kind}.png"
    im.save(p)
    return str(p)


# 11. 12.: barevný prostor do souboru – obraz je v BT.601 (titulky libass, pozadí ze swscale i záznam TikToku
# jsou 601, omezený rozsah). Bez značky si ho YouTube a přehrávače domýšlely a na mobilu vyšlo video vybledlé.
COLOR_TAGS = ["-colorspace", "smpte170m", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
BAKE_STATIC = os.getenv("OVERLAY_BAKE", "1").strip().lower() not in ("0", "off", "no")


def bake_static(ass: "Ass", geo: Geo, vis_end: float) -> list[str]:
    """11. 12.: neměnné prvky (panely, stíny, hlavičky, podhlavička, patička, kartička Aktuálně vybráno …) se kreslí
    jednou do obrázku pozadí místo titulků. libass je jinak skládá do každého snímku znovu – u 80min vysílání to byla
    většina času renderu (měřeno: 40 s obrazu 23,5 s → 2,8 s). Vybírá titulky, které platí od začátku do konce,
    nemají animaci a neleží nad sloupcem s videem (ty musí zůstat nad videem). Vrátí je a z ass.lines odebere."""
    if geo.short or GLASS:
        return []
    def secs(x: str) -> float:
        h_, m_, s_ = x.split(":")
        return int(h_) * 3600 + int(m_) * 60 + float(s_)
    c0, c1 = geo.col
    keep, base = [], []
    for item in ass.lines:
        line = item[1]
        try:
            f_ = line.split(",", 9)
            st, en = secs(f_[1]), secs(f_[2])
            body = f_[9]
        except Exception:
            keep.append(item)
            continue
        m = re.search(r"\\pos\(([-\d.]+),([-\d.]+)\)", body)
        layer_ = int(f_[0].split(":")[1])
        # jen spodní vrstvy (≤ 2): co je výš (tečky duelů na ose apod.), musí zůstat nad pohyblivými prvky
        static = (layer_ <= 2 and st <= 0.05 and en >= vis_end - 0.5 and m is not None
                  and not re.search(r"\\(t\(|move|fad|fade|k\d|kf|ko)", body)
                  and not (c0 - 2 <= float(m.group(1)) <= c1 + 2))
        (base if static else keep).append(item)
    ass.lines = keep
    return [l for _, l in sorted(base, key=lambda x: x[0])]


# 14. 12. (Jakub vybral simulaci „světlý vzhled + automatický tmavý režim systému“): OVERLAY_POST=systemdark
# Po složení snímku se v pásech s panely přepočítá jas jako u vynuceného tmavého režimu (bílé plochy → tmavé,
# tmavý text → světlý, barevné prvky zůstanou; 3D LUT). Prostředek (stream, duel, oznámení darů) se nemění,
# jen jeho světlé pozadí se nahradí stejnou tmavou barvou jako u panelů.
POST = os.getenv("OVERLAY_POST", "").strip().lower()


def _sysdark_rgb(rgb):
    """Jeden bod převodu (numpy pole Nx3, 0–255) – stejný výpočet jako u náhledového obrázku."""
    import numpy as np
    import cv2
    im = (np.asarray(rgb, dtype=np.float32).reshape(1, -1, 3)[..., ::-1] / 255).astype(np.float32)
    L, A, B = cv2.split(cv2.cvtColor(im, cv2.COLOR_BGR2Lab))
    C = np.sqrt(A * A + B * B)
    w = np.clip((C - 10) / 20, 0, 1)
    L2 = (100 - L * 0.92) * (1 - w) + np.minimum(L, 118 - L) * w
    sat = np.where(L > L2 + 5, 0.8, 1.0).astype(np.float32)
    out = cv2.cvtColor(cv2.merge([L2.astype(np.float32), A * sat, B * sat]), cv2.COLOR_Lab2BGR)[..., ::-1]
    return np.clip(out * 255, 0, 255).reshape(-1, 3)


def sysdark_files(tmp: Path) -> str:
    """Zapíše sysdark.cube (65³, bez interpolace = rychlé) do pracovní složky ffmpeg; vrátí tmavé pozadí 0xRRGGBB."""
    import numpy as np
    n = 65
    g = np.linspace(0, 255, n)
    b_, g_, r_ = np.meshgrid(g, g, g, indexing="ij")         # .cube: R se mění nejrychleji
    pts = np.stack([r_.ravel(), g_.ravel(), b_.ravel()], 1)
    lut = _sysdark_rgb(pts) / 255
    with open(tmp / "sysdark.cube", "w") as f:
        f.write(f"LUT_3D_SIZE {n}\n")
        f.writelines(f"{x:.5f} {y:.5f} {z:.5f}\n" for x, y, z in lut)
    bg = _sysdark_rgb([_hex_rgb(TH["bg"])])[0]
    return "0x%02X%02X%02X" % tuple(int(round(v)) for v in bg)


def sysdark_bg() -> str:
    """Tmavá barva pozadí (převod světlého pozadí) – do sloupce videa se kreslí rovnou pod obraz."""
    bg = _sysdark_rgb([_hex_rgb(TH["bg"])])[0]
    return "0x%02X%02X%02X" % tuple(int(round(v)) for v in bg)


def sysdark_tail(geo: "Geo", t_on: float = 0.0, t_off: float | None = None) -> str:
    """Filtr [out] → [outsd]: LUT jen na pásech s panely (sloupec videa beze změny – pozadí v něm je už tmavé,
    drawbox v compose_graph). Úvodní titulek a závěrečná karta (přes celý snímek) se nepřebarvují: přebarvení
    se k nim plynule prolne (t_on = konec úvodu, t_off = začátek závěru). 14. 12.: dřív colorkey v prostředku
    a plynulá LUT → render 3× pomalejší."""
    SD_L, SD_R = geo.col                                 # sloupec videa: tam nikdy nejsou panely ani jejich stíny
    W, H = geo.cw, geo.ch
    fades = (f",fade=t=in:st={t_on:.3f}:d=0.5:alpha=1" if t_on > 0 else "") + \
            (f",fade=t=out:st={t_off:.3f}:d=0.8:alpha=1" if t_off is not None else "")
    lut = f"format=gbrp,lut3d=file=sysdark.cube:interp=nearest,format=yuva420p{fades}"
    en = f":enable='gte(t,{t_on:.3f})'" if t_on > 0 else ""
    return (f";[out]split=3[sdo][sda][sdb];"
            f"[sda]crop={SD_L}:{H}:0:0,{lut}[sdl];[sdb]crop={W - SD_R}:{H}:{SD_R}:0,{lut}[sdr];"
            f"[sdo][sdl]overlay=0:0:format=yuv420{en}[sdo2];[sdo2][sdr]overlay={SD_R}:0:format=yuv420{en}[outsd]")


def compose_graph(geo: Geo, layers: list[dict] | None = None, outro: bool = False, lead: float = 0.0) -> str:
    """filter_complex: pozadí, na něm video (mimo co-host) a výřezy s okny (během co-hostu), titulky a nakonec
    obrazové vrstvy (profilovky, oznámení, obrázky po duelu). layers: [{idx, x, y, enable, scale}]."""
    groups: list[tuple[tuple, tuple, list]] = []         # (výřez, kam, [(od, do)])
    for s, e, box, dest in geo.crops:
        g = next((g for g in groups if g[0] == box), None)
        if g is None:
            groups.append((box, dest, [(s, e)]))
        else:
            g[2].append((s, e))
    n = len(groups)
    vx, vy, vw, vh = geo.video
    # lead > 0: obraz začíná později než zvuk → fps=30:start_time=0 vyplní začátek prvním snímkem
    head = f"[0:v]{normalize_vf(geo.w, geo.h)},{fix_pts(lead=lead)}{REMAP_VF},fps=30" + (":start_time=0" if lead > 0 else "")
    if outro:                                            # závěrečná karta: poslední snímek se drží OUTRO_LEN s
        head += f",tpad=stop_mode=clone:stop_duration={OUTRO_LEN:g}"
    parts = [head + (f",split={n + 1}" + "".join(f"[s{i}]" for i in range(n + 1)) if n else "[s0]")]
    parts.append(f"[s0]scale={vw}:{vh}[v0]")
    for i, (box, dest, _) in enumerate(groups, 1):
        parts.append(f"[s{i}]crop={box[2]}:{box[3]}:{box[0]}:{box[1]},scale={dest[2]}:{dest[3]}[c{i}]")
    if (GLASS in ("video", "barvy", "barvy-stred") and not geo.short) or (geo.short and SHORT_BG == "blur"):   # sklo / Shorts: rozmazaný stream
        parts[0] = parts[0].replace(f"split={n + 1}", f"split={n + 2}").replace("[s0]", "[s0][sbg]", 1) if n else \
            parts[0].replace("[s0]", ",split=2[s0][sbg]")
        qw, qh = geo.cw // 4, geo.ch // 4
        eq_ = "eq=brightness=-0.16:saturation=1.2" if geo.short else (
            "eq=brightness=0.10:saturation=1.25" if _L else "eq=brightness=-0.20:saturation=1.15")   # Shorts / tmavé vzhledy tmavší
        mid = "crop=iw:ih/2:0:ih/4," if geo.short else ""   # Shorts: jen prostředek (okna duelu), ne černé pruhy
        if GLASS in ("barvy", "barvy-stred") and not geo.short:   # 14. 12.: jen barvy streamu (8×14 bodů → žádný obličej)
            eq_b = "eq=brightness=0.12:saturation=0.85" if _L else "eq=brightness=-0.22:saturation=0.9"
            # barvy-stred: barvy jen z prostředku obrazu (okna duelu) – při duelu nepřebarví pozadí černé okraje
            crop_b = "crop=iw:ih/2:0:ih/4," if GLASS == "barvy-stred" else ""
            parts.append(f"[sbg]{crop_b}scale=8:14,scale=192:108:flags=bicubic,boxblur=14:3,{eq_b},"
                         f"scale={geo.cw}:{geo.ch}:flags=bicubic,setsar=1,format=yuv420p[bg]")   # 15. 12.: bez setsar
                                                 # zdědil výstup poměr bodů z 8×14 → přehrávač video smáčkl
        else:
            parts.append(f"[sbg]{mid}scale={qw}:{qh}:force_original_aspect_ratio=increase,crop={qw}:{qh},boxblur=10:2,"
                         f"{eq_},scale={geo.cw}:{geo.ch},format=yuv420p[bg]")
    elif GLASS in ("blobs", "seda", "seda-vzor") and not geo.short:   # sklo: statický obrázek pozadí (jen jednou)
        bgp = glass_bg(geo.cw, geo.ch, GLASS)
        parts.append(f"movie='{bgp}',loop=loop=-1:size=1:start=0,setpts=N/30/TB,format=yuv420p[bg]")
    else:
        if getattr(geo, "base_png", None) or getattr(geo, "wall_png", None):   # předkreslené pozadí (11. 12. / 14. 12.)
            bgp = getattr(geo, "base_png", None) or geo.wall_png
            parts.append(f"movie='{bgp}',format=yuv420p,loop=loop=-1:size=1:start=0,setpts=N/30/TB[bg]")
        else:
            parts.append(f"color=c={BG_DARK if geo.short else BG_COLOR}:s={geo.cw}x{geo.ch}:r=30[bg]")
    if POST == "systemdark" and not geo.short and geo.cw == 1920:   # sloupec videa: tmavé pozadí rovnou
        parts[-1] = parts[-1][:-len("[bg]")] + (f",drawbox=x={geo.col[0]}:y=0:w={geo.col[1] - geo.col[0]}:h={geo.ch}"
                                                 f":color={sysdark_bg()}:t=fill[bg]")
    spans = lambda lst: "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in lst)
    every = [se for g in groups for se in g[2]]
    hide = f":enable='not({spans(every)})'" if every else ""
    parts.append(f"[bg][v0]overlay=x={vx}:y={vy}:shortest=1{hide}[o0]")
    for i, (_, dest, lst) in enumerate(groups, 1):
        parts.append(f"[o{i - 1}][c{i}]overlay=x={dest[0]}:y={dest[1]}:enable='{spans(lst)}'[o{i}]")
    layers = layers or []
    fd = ":fontsdir=fonts" if (Path(__file__).with_name("fonts")).is_dir() else ""
    def blur_chain(src: str, boxes: list, tag: str, post_ass: bool = False) -> str:
        """Matné sklo (úvod / závěr): v daných oknech rozmazaný obraz (čtvrtinové rozlišení). 10. 12.: video se
        rozdělí na úseky (trim + concat) a rozmazání se počítá jen v oknech – dřív běželo zmenšení, zvětšení,
        maska a prolínání pro každý snímek celého videa a render se tím výrazně prodloužil.
        post_ass: v okně navíc druhé titulky outro.ass (karta nad rozmazáním)."""
        wins = sorted(boxes, key=lambda b: b[5])
        segs: list[tuple[float, float | None, tuple | None]] = []
        prev = 0.0
        for b in wins:
            b0, b1 = max(float(b[5]), 0.0), (None if b[6] is None else float(b[6]))
            if b0 > prev + 1e-3:
                segs.append((prev, b0, None))
            segs.append((b0, b1, b))
            if b1 is None:
                prev = None
                break
            prev = b1
        if prev is not None:
            segs.append((prev, None, None))
        k = len(segs)
        parts.append(f"{src}split={k}" + "".join(f"[{tag}s{j}]" for j in range(k)))
        outs = []
        for j, (a0, a1, b) in enumerate(segs):
            tr = f"trim=start={a0:.4f}" + (f":end={a1:.4f}" if a1 is not None else "")
            if b is None:                                # úsek beze změny
                parts.append(f"[{tag}s{j}]{tr},setpts=PTS-STARTPTS[{tag}p{j}]")
                outs.append(f"[{tag}p{j}]")
                continue
            bx_, by_, bw_, bh_, br_ = (round(v) for v in b[:5])
            qw, qh = max(16, bw_ // 4 // 2 * 2), max(16, bh_ // 4 // 2 * 2)
            # časy uvnitř úseku zůstávají absolutní (prolínání, titulky), na konci se úsek posune na nulu pro concat
            parts.append(f"[{tag}s{j}]{tr},setpts=PTS-STARTPTS+{a0:.4f}/TB,split[{tag}m{j}][{tag}x{j}]")
            fade_ = f"fade=in:st={a0:.3f}:d=0.45:alpha=1" + (f",fade=out:st={a1 - 0.55:.3f}:d=0.55:alpha=1" if a1 else "")
            parts.append(f"[{tag}x{j}]crop={bw_}:{bh_}:{bx_}:{by_},scale={qw}:{qh},boxblur=8:2,scale={bw_}:{bh_},"
                         f"format=yuva420p,{fade_}[{tag}c{j}]")
            src2 = f"[{tag}c{j}]"
            if br_ > 0:                                  # zaoblené rohy (maska jen po dobu úseku)
                mask = intro_mask(bw_, bh_, br_)
                dur_ = f",trim=duration={a1 - a0:.3f}" if a1 else ""
                parts.append(f"movie='{mask}',loop=loop=-1:size=1:start=0,setpts=N/30/TB+{a0:.4f}/TB{dur_},"
                             f"format=gray[{tag}k{j}]")
                parts.append(f"[{tag}c{j}][{tag}k{j}]alphamerge[{tag}a{j}]")
                src2 = f"[{tag}a{j}]"
            extra_ass = f",ass=outro.ass{fd}" if post_ass else ""
            parts.append(f"[{tag}m{j}]{src2}overlay=x={bx_}:y={by_}:eof_action=pass{extra_ass},setpts=PTS-STARTPTS[{tag}b{j}]")
            outs.append(f"[{tag}b{j}]")
        if k == 1:
            return outs[0]
        parts.append("".join(outs) + f"concat=n={k}:v=1:a=0[{tag}o]")
        return f"[{tag}o]"

    blurs = getattr(geo, "blurs", None) or []
    pre = [b for b in blurs if not (len(b) > 7 and b[7])]   # pod titulky (úvod)
    post = [b for b in blurs if len(b) > 7 and b[7]]        # přes titulky (závěr: rozmazané i panely) + outro.ass
    base = blur_chain(f"[o{n}]", pre, "ib") if pre else f"[o{n}]"
    tail = "[out]" if not layers else "[t0]"
    if post:
        parts.append(f"{base}ass=overlay.ass{fd}[ass0]")
        pb = blur_chain("[ass0]", post, "pb", post_ass=True)
        parts.append(f"{pb}null" + tail)
    else:
        parts.append(f"{base}ass=overlay.ass{fd}" + tail)
    for j, L in enumerate(layers):
        src = f"[{L['idx']}:v]"
        if L.get("alpha"):                               # MP4 s barvou a maskou vedle sebe (animace darů TikToku)
            c = L["alpha"]
            r_, a_ = c["rgb"], c["a"]
            parts.append(f"{src}split[ar{j}][aa{j}]")
            parts.append(f"[ar{j}]crop={r_[2]}:{r_[3]}:{r_[0]}:{r_[1]},format=yuv420p[ac{j}]")
            parts.append(f"[aa{j}]crop={a_[2]}:{a_[3]}:{a_[0]}:{a_[1]},format=gray[am{j}]")
            sw, sh = L["scale"]
            vis = int(c.get("vis") or sh)                  # vyšší než obraz → vidět jen spodní část
            tail = f",crop={sw}:{vis}:0:{sh - vis}" if vis < sh else ""
            parts.append(f"[ac{j}][am{j}]alphamerge,scale={sw}:{sh}{tail},format=rgba[l{j}]")
            src = f"[l{j}]"
        elif L.get("scale"):
            rr = L.get("radius", 0)
            rnd = ""
            if rr:                                       # zaoblené rohy (alfa mimo čtvrtkruhy v rozích = 0)
                ex, ey = f"max(abs(X-W/2)-(W/2-{rr})\\,0)", f"max(abs(Y-H/2)-(H/2-{rr})\\,0)"
                rnd = (f",geq=r='r(X\\,Y)':g='g(X\\,Y)':b='b(X\\,Y)'"
                       f":a='alpha(X\\,Y)*lte(hypot({ex}\\,{ey})\\,{rr})'")
            parts.append(f"{src}scale={L['scale'][0]}:{L['scale'][1]},format=rgba{rnd}[l{j}]")
            src = f"[l{j}]"
        en = f":enable='{spans(L['enable'])}'" if L.get("enable") else ""
        last = j == len(layers) - 1
        # konečný vstup (karta po duelu): po jeho konci jen propouštět obraz; jinak vrstva končí s videem
        mode = "eof_action=pass" if L.get("finite") else "shortest=1:eof_action=repeat"
        parts.append(f"[t{j}]{src}overlay=x={L['x']}:y={L['y']}:{mode}{en}"
                     + ("[out]" if last else f"[t{j + 1}]"))
    return ";".join(parts)


# ---------------------------------------------------------------- CLI
def clock(v: str) -> float:
    """Čas z příkazové řádky: 95, 95.5, 1:35, 25:00 nebo 1:02:30 → sekundy."""
    parts = str(v).strip().replace(",", ".").split(":")
    try:
        if not 1 <= len(parts) <= 3:
            raise ValueError
        sec = 0.0
        for x in parts:
            sec = sec * 60 + float(x)
        return sec
    except ValueError:
        raise argparse.ArgumentTypeError(f"čas „{v}“ – zadej sekundy nebo mm:ss / h:mm:ss")


_T_START = time.monotonic()


def tick(label: str) -> None:
    """17. 12.: časy jednotlivých kroků renderu do výpisu (full_preview je předá do logu)."""
    print(f"⏱ {label}: {time.monotonic() - _T_START:.0f} s", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Vypálí do záznamu LIVE dary, komentáře a bitvy.")
    p.add_argument("video", type=Path)
    p.add_argument("--events", type=Path, help="soubor .events.jsonl (výchozí: vedle videa)")
    p.add_argument("--out", type=Path, help="výstup (výchozí: <video>_overlay.mp4)")
    p.add_argument("--delay", type=float, default=float(os.getenv("OVERLAY_DELAY", DEFAULT_DELAY)),
                   help="posun událostí v s (+ později, - dřív)")
    p.add_argument("--start", type=clock, default=0.0, help="ukázka: od kdy – sekundy nebo 25:00 / 1:02:30")
    p.add_argument("--duration", type=clock, default=0.0, help="ukázka: jak dlouho – sekundy nebo 0:45")
    p.add_argument("--end", type=clock, default=0.0, help="ukázka: do kdy (místo --duration) – např. 25:45")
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
    p.add_argument("--stats", type=Path, help="JSON od sběrače: rekord vysílání, nováčci, pořadí vysílání")
    p.add_argument("--intro", action="store_true", help="úvodní titulek (první díl vysílání)")
    p.add_argument("--outro", action="store_true", help=f"závěrečná karta {OUTRO_LEN:g} s za koncem videa (poslední díl)")
    p.add_argument("--short", action="store_true", help="klip na výšku 1080×1920 (Shorts) – použij s --start/--duration")
    p.add_argument("--short-title", default="", help="popisek klipu nahoře (např. „Duel s @xyz – VÝHRA!“)")
    p.add_argument("--no-caption", action="store_true",
                   help="klip na výšku bez našeho popisku a odkazu na konci (týdenní kompilace)")
    p.add_argument("--ffmpeg")
    a = p.parse_args()
    if a.no_caption:
        global SHORT_CAPTION
        SHORT_CAPTION = False
    if a.end and not a.duration:                         # --end 25:45 = do kdy (místo délky)
        a.duration = max(a.end - a.start, 0.0)

    load_env()                                           # SUPABASE_URL → profilovky (veřejný bucket avatars)
    video = a.video.resolve()
    m_day = re.search(r"(\d{4})-(\d{2})-(\d{2})", video.name) or re.search(r"(\d{4})-(\d{2})-(\d{2})", a.start_time or "")
    load_rate(date(*map(int, m_day.groups())) if m_day else None)   # kurz USD/CZK pro „≈ Kč“ (pevný ke dni vysílání)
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
        setup_avatar_dirs(events_path)

    cap0_used = [None]
    if SEI_SYNC and not a.from_db and not a.start_time:   # 9. 12.: čas 0 podle kamery Adél (SEI ve videu)
        cap0 = sei_capture_zero(video)
        if cap0 is not None and abs(t0 - cap0) < 60:
            global GIFT_LAG, ANIM_LAG, COMMENT_LAG, BATTLE_LAG
            print(f"Synchronizace podle SEI: obraz je {t0 - cap0:+.1f} s za začátkem záznamu → posuny "
                  f"{SYNC_OFFSET:+.1f} s (dary +{SYNC_GIFT_LAG:g}, animace +{SYNC_ANIM_LAG:g}, komentáře +{SYNC_COMMENT_LAG:g}, duel {SYNC_BATTLE_LAG:+g})")
            t0 = cap0
            cap0_used[0] = cap0
            a.delay = SYNC_OFFSET
            GIFT_LAG, ANIM_LAG, COMMENT_LAG = SYNC_GIFT_LAG, max(SYNC_ANIM_LAG, SYNC_GIFT_LAG), SYNC_COMMENT_LAG
            BATTLE_LAG = SYNC_BATTLE_LAG
        elif cap0 is not None:
            print(f"Synchronizace podle SEI: nesmyslný rozdíl {t0 - cap0:+.0f} s (hodiny?) – použije se pevný posun")
    lead = min(2.0, a.frame) if a.frame is not None else 0.0
    offset = (a.frame - lead) if a.frame is not None else a.start
    global REMAP_VF
    remap_pending = None
    if SEI_SYNC and SEI_REMAP and not a.from_db and not a.start_time and t0 == cap0_used[0]:
        knots, v_end = sei_remap(video, max_t=duration + 120, budget=60 + 0.1 * duration)
        if knots:
            d_off = 0.0                                  # posun v čase offset (náhled od --start) – výstup začne v 0
            for i in range(len(knots)):
                if knots[i][0] >= offset:
                    d_off = knots[max(0, i - 1)][1] if i else knots[0][1]
                    break
            else:
                d_off = knots[-1][1]
            real_end = v_end + knots[-1][1]
            # pojistka: přepočet musí délku obrazu přiblížit délce záznamu se zvukem (16. 12. díl 6: obraz 533 s,
            # zvuk 721 s, po přepočtu 721 s) – jinak se nepoužije
            if abs(real_end - duration) + 2.0 >= abs(v_end - duration):
                print(f"Přepočet času podle kamery vynechán: obraz {v_end:.0f} s → {real_end:.0f} s, záznam {duration:.0f} s")
                knots = []
        if knots:
            remap_pending = (knots, d_off)
            print(f"Přepočet času obrazu podle kamery: {len(knots)} bodů, rozdíl až {max(d for _, d in knots):+.1f} s; "
                  f"obraz {v_end:.0f} s → skutečně {real_end:.0f} s")
            if real_end > duration:
                duration = real_end
    if a.size:                                           # sjednocený rozměr (díly jednoho vysílání)
        try:
            w, h = (int(x) for x in a.size.lower().split("x"))
        except ValueError:
            sys.exit(f"--size musí být ve tvaru ŠxV, např. 720x1280 (je: {a.size})")
    geo = Geo(w, h, short=a.short)
    # úseky co-hostu / duelu; u jednoho snímku se prohledá i okolí (úsek musí trvat aspoň MIN_CROP)
    scan_from = max(0.0, offset - 60) if a.frame is not None else offset
    if a.frame is not None:
        length = offset - scan_from + lead + 60
    else:
        length = a.duration or max(duration - offset, 0.0)
    shift = offset - scan_from
    # Srovnání začátků obrazu a zvuku (jen u výroby od začátku dílu; s -ss je srovná ffmpeg sám – proto byl
    # Short z 29. 11. v pořádku a celé video ne)
    v_lead = a_lead = 0.0
    if not offset and a.frame is None:
        v_lead, a_lead = stream_starts(ffmpeg, video)
        if max(v_lead, a_lead) > 10:
            print(f"Začátky obrazu a zvuku se liší nezvykle moc ({v_lead:.3f} / {a_lead:.3f} s) – nesrovnávám.")
            v_lead = a_lead = 0.0
        elif v_lead > 0.01 or a_lead > 0.01:
            print(f"Obraz začíná o {v_lead:.3f} s, zvuk o {a_lead:.3f} s později – srovnávám podle souboru.")
    if remap_pending:                                    # x = čas snímku od začátku videa (fix_pts přičte v_lead)
        knots, d_off = remap_pending
        REMAP_VF = f",setpts='(T+({remap_expr(knots, offset - v_lead)})-({d_off:.4f}))/TB'"
    tick("před hledáním výřezů (SEI hotovo)" + (" – přepočet času podle kamery zapnutý" if REMAP_VF else ""))
    for s, e, box in detect_crops(ffmpeg, video, w, h, scan_from, length, v_lead):
        if e - shift > 0:
            geo.crops.append((s - shift, e - shift, box, geo.place(box)))
    if os.getenv("OVERLAY_SYNC_PROBE"):                  # 19. 12.: měření zpoždění – přepnutí obrazu (výřez) vs. zprávy
        sync_probe(events, geo.crops, lambda t: t - t0 + a.delay - offset)
        face_probe(ffmpeg, video, w, h, events, geo.crops, lambda t: t - t0 + a.delay - offset)
    alltime = None
    if a.alltime:
        try:
            alltime = json.loads(a.alltime.read_text(encoding="utf-8"))
        except (OSError, ValueError) as ex:
            print(f"Celkový žebříček se nepodařilo načíst ({ex}) – jen žebříček vysílání.")
    stats = None
    if a.stats:
        try:
            stats = json.loads(a.stats.read_text(encoding="utf-8"))
        except (OSError, ValueError) as ex:
            print(f"Statistiky se nepodařilo načíst ({ex}) – bez lišty k rekordu a štítku NOVÁČEK.")
    out_len = (lead + 60) if a.frame is not None else (a.duration or max(duration - offset, 0.0))
    if a.frame is None and a.duration:
        out_len = min(out_len, max(duration - offset, 0.0))
    outro = a.outro and not a.short and a.frame is None and offset + out_len >= duration - 0.5
    tick("výřezy hotové")
    ass = build_ass(events, t0, a.delay, geo, duration, offset=offset, alltime=alltime, avatars=not a.ass_only,
                    stats=stats, intro=a.intro and not a.short, outro=outro, short_title=a.short_title,
                    out_len=out_len if a.frame is None else max(duration - offset, 0.0))
    all_lines = list(ass.lines)
    base_lines = bake_static(ass, geo, out_len if a.frame is None else max(duration - offset, 0.0)) \
        if BAKE_STATIC and not a.ass_only else []
    ass_text = ass.dump()
    counts = {k: sum(1 for e in events if e.get("type") == k) for k in ("gift", "comment", "battle", "score")}
    crop_s = sum(e - s for s, e, _, _ in geo.crops)
    print(f"Události: {counts['gift']} darů, {counts['comment']} komentářů, "
          f"{counts['battle']} zpráv o bitvě, {counts['score']} změn skóre; video {w}×{h}, {duration/60:.1f} min"
          f" → výstup {geo.cw}×{geo.ch}"
          + (f"; co-host / duel (ořez pruhů) {len(geo.crops)}× celkem {crop_s/60:.1f} min" if geo.crops else ""))

    suffix = ("_short" if a.short else "_overlay") if a.frame is None else f"_overlay_{int(a.frame)}s"
    out = (a.out or video.with_name(video.stem + suffix + (".png" if a.frame is not None else ".mp4"))).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        fonts_src = Path(__file__).with_name("fonts")     # přibalená písma (Anton) → libass je najde přes fontsdir
        if fonts_src.is_dir():
            (Path(tmp) / "fonts").mkdir(exist_ok=True)
            for f in fonts_src.iterdir():                # jen písma (licence vedle by libass hlásil jako chybu)
                if f.suffix.lower() in (".ttf", ".otf"):
                    shutil.copyfile(f, Path(tmp) / "fonts" / f.name)
        ass_file = Path(tmp) / "overlay.ass"            # krátké jméno bez diakritiky → bez escapování ve filtru
        ass_file.write_text(ass_text, encoding="utf-8")
        if (GALERIE or MATERIAL or BACKDROP) and not geo.short:         # 14. 12.: stěna, panely a nadpisy galerie (Pillow)
            try:
                wall_img = (metal_base(ass) if MATERIAL else galerie_base(ass) if GALERIE
                            else backdrop_img(geo, int(os.getenv("OVERLAY_BACKDROP_LUM", "160"))))
                if ass.xmas and XMAS_CHAIN and geo.board and geo.panel:   # 16. 12.: prověšený věnec za videem
                    try:
                        ch_ = xmas_chain_img(geo)
                        wall_img = wall_img.convert("RGBA")
                        wall_img.alpha_composite(ch_)
                        wall_img = wall_img.convert("RGB")
                    except Exception as ex:
                        print(f"Vánoční řetěz nejde ({type(ex).__name__}: {ex})")
                wall_img.save(Path(tmp) / "wall.png", compress_level=1)
                geo.wall_png = str(Path(tmp) / "wall.png")
            except Exception as ex:
                print(f"Pozadí galerie se nepodařilo nakreslit ({type(ex).__name__}: {ex})")
        if base_lines:                                   # 11. 12.: pozadí s neměnnými prvky jednou do PNG
            (Path(tmp) / "base.ass").write_text(ass.header + "\n".join(base_lines) + "\n", encoding="utf-8")
            fdir = ":fontsdir=fonts" if (Path(tmp) / "fonts").is_dir() else ""
            wall_ = getattr(geo, "wall_png", None)
            src = (["-loop", "1", "-framerate", "30", "-t", "2", "-i", "wall.png"] if wall_
                   else ["-f", "lavfi", "-i", f"color=c={BG_COLOR}:s={geo.cw}x{geo.ch}:r=30:d=2,format=rgb24"])
            r_ = subprocess.run([ffmpeg, "-v", "error", "-y", *src,
                                 "-vf", ("format=rgb24," if wall_ else "") + f"setpts=PTS+1/TB,ass=base.ass{fdir}",
                                 "-frames:v", "1", "base.png"],
                                cwd=tmp, capture_output=True, text=True)
            if r_.returncode == 0 and (Path(tmp) / "base.png").exists():
                geo.base_png = str(Path(tmp) / "base.png")
                print(f"Pozadí: {len(base_lines)} neměnných prvků předkresleno")
            else:                                        # nepovedlo se → neměnné prvky zpátky do titulků
                print("Pozadí se nepodařilo předkreslit:", (r_.stderr or "")[-300:])
                ass.lines = all_lines
                ass_text = ass.dump()
                ass_file.write_text(ass_text, encoding="utf-8")
        if getattr(ass, "post_lines", None):            # 10. 12.: závěr jako sklo – vlastní titulky nad rozmazáním
            (Path(tmp) / "outro.ass").write_text(
                ass.header + "\n".join(l for _, l in sorted(ass.post_lines, key=lambda x: x[0])) + "\n", encoding="utf-8")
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
        # Časové značky viz fix_pts(). Zvuk: čas podle značek ze záznamu, díry vyplní tichem (viz -af níže).
        # fps=30: setpts mění jen čas snímku, ne jeho délku – a novější ffmpeg nesmyslnou délku z poškozeného snímku
        # předá kodéru („Application provided duration … invalid“). Filtr fps skládá výstup jen podle času
        # a každému snímku nastaví délku přesně 1/30 s (zároveň srovná proměnlivou snímkovou frekvenci TikToku).
        # -reinit_filter 0 + scale eval=frame: při změně rozlišení uprostřed videa (duel) ffmpeg jinak filtry sestaví
        # znovu, setpts začne od nuly (N=0, STARTPTS) a všechny další snímky zahodí jako „pozdě“ – obraz skončil.
        # Takhle filtry zůstanou, scale si každý snímek sám zmenší/doplní na pevný rozměr w×h.
        # Složení snímku 1920×1080 (pozadí, video / výřez co-hostu, titulky) viz compose_graph().
        # obrazové vrstvy radši o hodinu delší než video (délka z ffprobe nemusí sedět) – overlay končí s videem
        layer_end = out_len + (OUTRO_LEN if outro else 0.0) + 3600
        cmd += ["-reinit_filter", "0", "-i", str(video)]
        layers: list[dict] = []
        idx = 1
        for xm in (ass.xm_l, ass.xm_r, ass.xm_v, ass.xm_c):                  # 9. 12.: vánoční výzdoba (pod profilovkami a ikonkami)
            if xm and xm.items:
                lst = xm.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
                if lst:
                    cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
                    layers.append({"idx": idx, "x": xm.box[0], "y": xm.box[1], "enable": xm.spans(layer_end)})
                    idx += 1
        if ass.xmas and XMAS_ELF and ass.xm_l and ass.xm_l.items and geo.board and geo.panel:
            scenes_e: list = []
            try:                                         # 16. 12.: skřítek na věnci (elf.py), jen během vysílání
                import elf
                x0e, x1e, ye = geo.board[0] + geo.board[2] - 6, geo.panel[0] + 6, geo.board[1] + 10
                box_e = (int(x0e - 60), 0, int(x1e - x0e + 120), int(ye + XMAS_CHAIN_SAG + 120))
                t_e = time.monotonic()
                lst_e = elf.build_show(str(Path(tmp) / "elf"), elf.Path(x0e, x1e, ye, XMAS_CHAIN_SAG), box_e,
                                       out_len + (OUTRO_LEN if outro else 0.0) + 60,
                                       seed=int(ass.stamp.strftime("%Y%m%d%H%M")), scale=XMAS_ELF_SCALE,
                                       magic_every=float(os.getenv("OVERLAY_XMAS_ELF_MAGIC", "300") or 300),
                                       ffmpeg=ffmpeg, rect_at=geo.at, snowman_every=XMAS_SNOWMAN, scenes=scenes_e,
                                       scene_gap=XMAS_ELF_GAP if XMAS_SNOWMAN > 0 else 0.0,
                                       wake_at=ass.span[0] if ass.span and ass.span[0] > 0 else None)   # 17. 12.: po úvodu spí
                print(f"Skřítek na věnci: {time.monotonic() - t_e:.0f} s, sněhuláci: " + ", ".join(f"{s_[0]:.0f} s ({Path(s_[1]).stem})" for s_ in scenes_e))
                cmd += ["-f", "concat", "-safe", "0", "-i", lst_e]
                elf_spans = ass.xm_l.spans(layer_end)
                layers.append({"idx": idx, "x": box_e[0], "y": box_e[1], "enable": elf_spans})
                idx += 1
                for s0, f_, sb, ln in scenes_e:          # 16. 12.: sněhulák – vlastní vrstva jen na dobu scény
                    en = [(max(a_, s0), min(b_, s0 + ln)) for a_, b_ in elf_spans if b_ > s0 and a_ < s0 + ln]
                    if not en:
                        continue
                    cmd += ["-itsoffset", f"{s0:.3f}", "-i", f_]
                    layers.append({"idx": idx, "x": sb[0], "y": sb[1], "enable": en, "finite": True})
                    idx += 1
            except Exception as ex:
                print(f"Skřítek na věnci nejde ({type(ex).__name__}: {ex})")
        if ass.pics:
            lst = ass.pics.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
            if lst:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
                layers.append({"idx": idx, "x": ass.pics.box[0], "y": ass.pics.box[1]})
                idx += 1
        if ass.tl:                                       # ikonky na časové ose (malý pruh, mění se zřídka)
            lst = ass.tl.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
            if lst:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
                layers.append({"idx": idx, "x": ass.tl.box[0], "y": ass.tl.box[1], "enable": ass.tl.spans(layer_end)})
                idx += 1
        if ass.cm:                                       # panel komentářů (obrázky)
            cm_spans = ass.cm.spans(layer_end)
            lst = ass.cm.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
            if lst:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
                layers.append({"idx": idx, "x": ass.cm.box[0], "y": ass.cm.box[1], "enable": cm_spans})
                idx += 1
        if ass.gb and ass.gb.items:                      # bubliny darů: fotky a obrázky darů
            gb_spans = ass.gb.spans(layer_end)
            lst = ass.gb.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
            if lst:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
                layers.append({"idx": idx, "x": ass.gb.box[0], "y": ass.gb.box[1], "enable": gb_spans})
                idx += 1
        fx_spans = ass.fx.spans(layer_end)
        lst = ass.fx.write(Path(tmp), layer_end, upto=out_len + (OUTRO_LEN if outro else 0.0) + 5)
        if lst:
            cmd += ["-f", "concat", "-safe", "0", "-i", str(lst)]
            layers.append({"idx": idx, "x": 0, "y": 0, "enable": fx_spans})
            idx += 1
        for path, spans_ in ass.asset_spans.items():     # obrázek / GIF Adél po duelu (přes kartu s výsledkem)
            for s0, s1, x, y, dw, dh in spans_:          # každé okno vlastní vstup – video vždy od začátku
                cmd += asset_input(path, s0, s1 - s0)
                layers.append({"idx": idx, "x": x, "y": y, "scale": (dw, dh), "enable": [(s0, s1)], "finite": True,
                               "radius": 16})
                idx += 1
        for mp4, cfg, s0, s1, x, y, dw, dh in ass.anim_spans:   # 3. 12.: originální animace darů (jednou, od začátku)
            cmd += ["-itsoffset", f"{max(s0, 0.0):.3f}", "-t", f"{max(s1 - s0, 0.1):.3f}", "-i", str(mp4)]
            layers.append({"idx": idx, "x": x, "y": y, "scale": (dw, dh), "enable": [(s0, s1)], "finite": True,
                           "alpha": cfg})
            idx += 1
        graph, vmap = compose_graph(geo, layers, outro=outro, lead=v_lead), "[out]"
        if POST == "systemdark" and geo.cw == 1920 and not geo.short:   # 14. 12.: světlý + tmavý režim systému
            sysdark_files(Path(tmp))
            span = getattr(ass, "span", (0.0, None))
            graph += sysdark_tail(geo, max(span[0] - 0.5, 0.0) if span[0] else 0.0, span[1] if outro else None)
            vmap = "[outsd]"
        cmd += ["-filter_complex", graph, "-map", vmap]
        if a.frame is not None:
            cmd += ["-ss", f"{lead:.3f}", "-frames:v", "1", "-update", "1", str(out)]
        else:
            if a.duration:
                cmd += ["-t", f"{a.duration + (OUTRO_LEN if outro else 0.0):.3f}"]
            # -bf 0: bez B-snímků je pts == dts. Záznam z TikToku má občas skok v časových značkách; s B-snímky pak
            # rozdíl pts/dts přeteče a muxer MP4 skončí chybou „pts/dts pair unsupported“ → „Not yet implemented“.
            cmd += ["-map", "0:a?", "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf), "-bf", "0", "-pix_fmt", "yuv420p",
                    *COLOR_TAGS,
                    # zvuk přesně na délku obrazu (apad + -shortest): díly se pak spojí bez posunu zvuku
                    # (29. 11.: díl 1 měl zvuk jinak dlouhý než obraz → od napojení dílu 2 byl zvuk posunutý)
                    # a_lead: zvuk začíná v souboru později než obraz → ticho na začátek
                    # časování podle značek ze záznamu (jako přehrávač surového videa), ne podle počtu vzorků:
                    # 30. 11. při odpojení co-hostu (1:11:13) chybělo ve zvuku ~0,77 s v drobných dírách,
                    # asetpts=N/SR/TB je zavřelo a zvuk pak předbíhal obraz; async díry vyplní tichem
                    "-af", "asetpts=PTS-STARTPTS,aresample=48000:async=1000:min_hard_comp=0.05:first_pts=0,"
                    + (f"adelay={a_lead * 1000:.0f}:all=1," if a_lead > 0.01 else "") + "apad", "-shortest",
                    "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                    "-movflags", "+faststart", str(out)]
        print("Vyrábím:", out)
        tick(f"příprava hotová, skládání videa ({out_len:.0f} s, {len(layers)} vrstev)")
        code = run_ffmpeg(cmd, tmp)
        tick("skládání hotové")
        if code != 0:
            sys.exit(f"ffmpeg skončil s chybou {code}")
    if a.frame is None and a.short:                      # 14. 12.: chvíle animace daru ve klipu (miniatura kompilace)
        gifts_t = [m for m in ass.thumbs if m.get("kind") == "gift"] or ass.thumbs
        if gifts_t:
            best = max(gifts_t, key=lambda m: (m.get("score") or 0))
            out.with_suffix(".thumbs.json").write_text(json.dumps({"t": best["t"]}), encoding="utf-8")
    if a.frame is None and not a.short:                  # 14. 12.: čas vysílání → čas ve videu (odkazy ▶️ na webu)
        out.with_suffix(".sync.json").write_text(json.dumps(
            {"base": round(t0 - a.delay + offset - GIFT_LAG, 3), "len": round(out_len, 3)}), encoding="utf-8")
    if a.frame is None and not a.short and ass.chapters:  # kapitoly pro popis na YouTube (sběrač je přečte)
        out.with_suffix(".chapters.json").write_text(json.dumps(ass.chapters, ensure_ascii=False), encoding="utf-8")
    if a.frame is None and not a.short:                  # momenty pro miniaturu + přepočet na Kč (sběrač je přečte)
        top = []                                         # top dárci vysílání (karta TOP 3 na miniatuře) + profilovky
        for i, d in enumerate(sorted(ass.totals_final.values(), key=lambda d: (-d["coins"], d["first"]))[:10]):
            row = {"key": d["key"], "who": d["who"], "coins": int(d["coins"])}
            photo = ass.avatars.get(str(d["key"]))
            if photo is not None:
                try:
                    av = out.with_name(f"{out.stem}.av{i}.png")
                    photo.convert("RGBA").save(av)
                    row["av"] = av.name
                except Exception as ex:
                    print("profilovka pro miniaturu:", ex)
            top.append(row)
        muted = []                                       # ztlumení diváci (karta „ZTLUMENO“ vpravo na miniatuře)
        for i, m in enumerate(ass.muted):
            row = {"who": m["who"], "text": m["text"], "t": m["t"]}
            if m.get("img") is not None:
                try:
                    mu = out.with_name(f"{out.stem}.mu{i}.png")
                    m["img"].convert("RGBA").resize((96, 96)).save(mu)
                    row["av"] = mu.name
                except Exception as ex:
                    print("profilovka ztlumeného pro miniaturu:", ex)
            muted.append(row)
        out.with_suffix(".thumbs.json").write_text(json.dumps({
            "moments": ass.thumbs, "span": ass.span, "czk_per_coin": USD_PER_COIN * CZK_PER_USD, "top": top,
            "muted": muted, "canvas": [CANVAS_W, CANVAS_H],
            "views": [[round(a, 2), round(min(b, 1e7), 2), list(r)] for a, b, r in ass.geo.spans(1e7)],  # kde je obraz
            "coins": sum(int(d.get("coins") or 0) for d in ass.totals_final.values())}, ensure_ascii=False),
            encoding="utf-8")
    print("Hotovo:", out)


if __name__ == "__main__":
    main()
