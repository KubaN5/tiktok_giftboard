#!/usr/bin/env python3
"""
Sběrač darů z TikTok LIVE -> Supabase
-------------------------------------
Hlídá zadané účty. Jakmile některý začne vysílat, připojí se k LIVE a každý dar
(kdo, co, kolik diamantů) zapíše do Supabase. Žebříček pak zobrazuje web na Netlify.

Konfigurace přes proměnné prostředí (nebo soubor .env vedle skriptu):
    SUPABASE_URL          https://xxxx.supabase.co
    SUPABASE_SECRET_KEY   secret (sb_secret_...) nebo legacy service_role klíč – sběrač vlastníka
    COLLECTOR_TOKEN       místo secret klíče: token od vlastníka (sběrač u někoho jiného) –
                          pak stačí veřejný SUPABASE_PUBLISHABLE_KEY; zapisuje jen přes funkce collector_*
    EULER_API_KEY         volitelné – klíč pro podepisovací server TikTokLive
    LOG_FILE              volitelné – zapisovat log i do souboru (např. collector.log)
    RECORD                volitelné – 1 = nahrávat video vysílání (potřeba ffmpeg)
    RECORD_DIR            kam ukládat záznamy (výchozí složka recordings vedle skriptu)
    RECORD_QUALITY        origin | uhd | hd | sd | ld (výchozí origin = nejlepší dostupná)
    RECORD_SHARE_DIR      volitelné – hotová MP4 přesunout sem (např. složka OneDrive / Google Drive)
    RECORD_OVERLAY        volitelné – 1 = po vysílání vyrobit i *_overlay.mp4 s dary, komentáři a bitvami
                          (události se při nahrávání ukládají vždy do <záznam>.events.jsonl; ručně: overlay.py)
                          github = overlay vyrobí GitHub Actions z videa na Google Drivu (vyžaduje RECORD_UPLOAD)
    RECORD_UPLOAD         volitelné – rclone cíl (např. gdrive:Shopadel): hotová MP4 + události nahrát na Drive
                          do <cíl>/<účet>/ a lokálně smazat (Raspberry Pi); potřeba rclone (RCLONE_PATH)
    GITHUB_DISPATCH_TOKEN volitelné – fine-grained token (repo tiktok_giftboard, Actions: Read and write);
                          s RECORD_OVERLAY=github spustí výrobu overlaye hned (bez něj do 6 h plánovaným během)
    FFMPEG_PATH           volitelné – cesta k ffmpeg, pokud není v PATH
    YOUTUBE_PREP          volitelné – 1 = hotové *_overlay.mp4 přesunout do složky pro ruční nahrání na YouTube
                          a vedle něj uložit .txt s názvem a popisem (top dárci vysílání); vyžaduje RECORD_OVERLAY=1
    YOUTUBE_DIR           kam (výchozí <RECORD_SHARE_DIR>\\YouTube, bez sdílené složky recordings\\YouTube)
    YOUTUBE_TITLE         šablona názvu: {ucet} {datum} {cas} {dil} (výchozí „{ucet} – TikTok LIVE {datum}“)
    YOUTUBE_LINK          volitelné – odkaz připojený do popisu (např. žebříček na webu)
    TELEGRAM_BOT_TOKEN    volitelné – token bota od @BotFather; s TELEGRAM_CHAT_ID pošle zprávu o hotovém videu
    TELEGRAM_CHAT_ID      komu psát (zjistí: python tracker.py --telegram-test)
    COLLECTOR_NAME        volitelné – jméno sběrače na webu (výchozí název počítače)
    YOUTUBE_CHANNEL_ID    volitelné – ID YouTube kanálu: videa se podle data v názvu spárují s vysíláním (archiv na webu)
    OG_IMAGE              volitelné – 0 = nevyrábět obrázek top 3 pro náhled odkazu (výchozí zapnuto se secret klíčem)

Použití:
    python tracker.py @ucet1 [@ucet2 ...] [--interval 60]
    python tracker.py --telegram-test      # ověří Telegram / vypíše TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import re
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

import httpx

try:   # 18+ vysílání: chyba knihovny + dotaz, který používá web TikToku (viz fetch_room_info_any)
    from TikTokLive.client.errors import AgeRestrictedError
    from TikTokLive.client.web.routes.fetch_room_id_api import FetchRoomIdAPIRoute
except ImportError:      # jiná verze knihovny – sběrač poběží jako dřív
    class AgeRestrictedError(Exception):
        pass
    FetchRoomIdAPIRoute = None

log = logging.getLogger("collector")
HEARTBEAT_EVERY = 30   # s; web považuje sběrač za offline po 2 min bez zprávy
LIVE: set[str] = set()        # účty, jejichž LIVE právě sbíráme
LIVE_NOTIFIED: set[str] = set()   # room_id vysílání, o kterém už šla zpráva na Telegram (znovupřipojení = žádná další)
PARKED: dict[str, "Recorder"] = {}   # záznam po odpojení sběrače, čeká na znovupřipojení do stejného LIVE
RESUMABLE: dict[str, "Recorder"] = {}   # záznam po konci LIVE, čeká continue_gap() na pokračování v nové místnosti
LAST_END: dict[str, dict] = {}   # účet → {t, room, db_room} posledního konce/odpojení (pokračování vysílání)
ROOM_ALIAS: dict[str, str] = {}   # nová místnost TikToku → místnost vysílání v DB, do kterého se přidává
RECORDING: set[str] = set()   # účty, jejichž LIVE právě nahráváme
AVATAR_REFRESH = 24 * 3600    # s; profilovku dárce obnovit nejvýš jednou za den (za běh sběrače)
GIFT_IMAGE_REFRESH = 7 * 24 * 3600   # s; obrázek daru se skoro nemění – stačí jednou za běh / týden
# Obrázky ukládané do Supabase Storage: druh -> (bucket, tabulka, klíčový sloupec, (log úspěch, log chyba), obnova)
IMAGE_KINDS = {
    "avatar": ("avatars", "/avatars", "user_id",
               ("Profilovka dárce %s uložena", "Profilovku dárce %s se nepodařilo uložit"), AVATAR_REFRESH),
    "gift":   ("gifts", "/gift_images", "gift_id",
               ("Obrázek daru %s uložen", "Obrázek daru %s se nepodařilo uložit"), GIFT_IMAGE_REFRESH),
}
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def shrink_image(data: bytes, size: int = 300) -> tuple[bytes, str]:
    """Velký obrázek (animovaný dar) → statický PNG nejvýš size×size. U animace se vezme snímek z poloviny
    (první bývá prázdný nebo rozjezd animace)."""
    from io import BytesIO
    from PIL import Image
    im = Image.open(BytesIO(data))
    n = getattr(im, "n_frames", 1) or 1
    if n > 1:
        im.seek(n // 2)
    im = im.convert("RGBA")
    im.thumbnail((size, size), Image.LANCZOS)
    out = BytesIO()
    im.save(out, "PNG", optimize=True)
    if out.tell() > 500_000:
        raise RuntimeError(f"ani zmenšený obrázek není pod 500 kB ({out.tell()} B)")
    return out.getvalue(), "image/png"


def load_dotenv(path: Path) -> None:
    """Minimalistické načtení .env (KEY=VALUE), bez další závislosti."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def norm(username: str) -> str:
    return username.strip().lstrip("@").lower()


def env_feed() -> bool:
    """LIVE_FEED: posílat komentáře / dary / duely pro přehrávač na webu. Výchozí vypnuto – přehrávač LIVE byl
    z webu 2. 12. odebrán (nikdo se nedíval); LIVE_FEED=1 zapne (tabulka live_feed v databázi zůstává)."""
    return (os.getenv("LIVE_FEED") or "0").strip().lower() not in ("0", "off", "no", "ne", "false")


def env_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "ano")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def image_url(obj, attrs: tuple[str, ...]) -> str | None:
    """První http adresa z prvního vyplněného obrázku (ImageModel.url_list; starší názvy jako záloha)."""
    for attr in attrs:
        img = getattr(obj, attr, None)
        if img is None:
            continue
        for list_attr in ("url_list", "m_urls", "url", "urls"):
            for u in getattr(img, list_attr, None) or []:
                if isinstance(u, str) and u.startswith("http"):
                    return u
    return None


def avatar_url(user) -> str | None:
    """Adresa profilové fotky dárce (TikTokLive 7: avatar_medium / avatar_thumb)."""
    return image_url(user, ("avatar_medium", "avatar_thumb", "avatar_large", "profile_picture"))



def _badge_text(b) -> str:
    """Text odznaku (fan klub, úroveň…) z různých tvarů BadgeStruct."""
    for path in (("combine", "str"), ("str", "str"), ("combine", "text", "default_pattern"),
                 ("text", "default_pattern")):
        o = b
        for a in path:
            o = getattr(o, a, None)
            if o is None:
                break
        if isinstance(o, str) and o.strip():
            return o.strip()[:40]
    return ""


def user_extra(u) -> dict:
    """Co TikTok u komentujícího ukazuje vedle jména: odznaky (obrázek + text + úroveň) a příznaky.
    Ukládá se do záznamu jako událost „user“ (jen při první zprávě uživatele nebo když se změní), aby overlay
    mohl kreslit přezdívky jako na TikToku."""
    out: dict = {"uid": str(getattr(u, "id", "") or ""), "user": getattr(u, "unique_id", None) or "",
                 "nick": getattr(u, "nickname", "") or "", "av": avatar_url(u)}
    badges = []
    for b in (getattr(u, "badge_list", None) or [])[:10]:
        d: dict = {}
        sc = getattr(b, "scene_type", None)
        if sc is not None:
            d["scene"] = str(getattr(sc, "name", sc))
        lvl = getattr(getattr(b, "privilege_log_extra", None), "level", None)
        if lvl not in (None, "", "0"):
            d["lvl"] = str(lvl)
        img = image_url(getattr(b, "image", None), ("image",)) or image_url(getattr(b, "combine", None), ("icon",))
        if img:
            d["img"] = img
        txt = _badge_text(b)
        if txt:
            d["text"] = txt
        if img or txt:
            badges.append(d)
    if badges:
        out["badges"] = badges
    for key, attr in (("gifter", "gifter_level"), ("fans", "member_level")):
        try:
            v = getattr(u, attr)
            if v:
                out[key] = int(v)
        except Exception:
            pass
    for key, attr in (("mod", "is_moderator"), ("top", "is_top_gifter"), ("friend", "is_friend"),
                      ("sub", "is_subscribe")):
        try:
            if getattr(u, attr):
                out[key] = True
        except Exception:
            pass
    return out


AVATAR_DL: set[str] = set()          # profilovky komentujících, které už se stahují / jsou stažené (do restartu)


async def save_avatar(folder: Path, uid: str, url: str) -> None:
    """Profilovka komentujícího do <záznamy>/<účet>/avatars/<uid>.jpg (pro overlay). Adresy TikToku jsou
    podepsané a po čase vyprší, proto hned. Každý uživatel jednou; existující soubor mladší 30 dní se nestahuje."""
    path = folder / "avatars" / f"{uid}.jpg"
    try:
        if path.exists() and time.time() - path.stat().st_mtime < 30 * 86400:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}) as http:
            r = await http.get(url)
        if r.status_code == 200 and r.content and len(r.content) < 2_000_000:
            tmp = path.with_suffix(".part")
            tmp.write_bytes(r.content)
            tmp.replace(path)
    except Exception as ex:
        log.debug("profilovka %s: %s", uid, ex)


def gift_image_url(gift) -> str | None:
    """Adresa obrázku daru (TikTokLive 7: Gift.image / icon)."""
    return image_url(gift, ("image", "icon", "preview_image"))


def army_top(army, n: int = 3) -> list[dict]:
    """Top podporovatelé jedné strany duelu (BattleUserArmies.user_armies) – pro web."""
    users = sorted(getattr(army, "user_armies", None) or [], key=lambda u: -int(getattr(u, "score", 0) or 0))[:n]
    return [{"uid": getattr(u, "user_id_str", "") or str(getattr(u, "user_id", "") or ""),
             "nick": getattr(u, "nickname", "") or "", "av": image_url(u, ("avatar_thumb",)),
             "score": int(getattr(u, "score", 0) or 0)} for u in users]


# --------------------------------------------------------------------------
# Supabase (PostgREST) úložiště
# --------------------------------------------------------------------------


def day_number(streams: list[dict], mine: dict | None) -> int | None:
    """Kolikáté vysílání toho dne (místní čas Praha) to je – „LIVE č. 2“ v renderu (3. 12., místo pořadí od začátku)."""
    if not mine or not mine.get("started_at"):
        return None
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Prague")
    day = lambda r: datetime.fromisoformat(str(r["started_at"]).replace("Z", "+00:00")).astimezone(tz).date()
    d0 = day(mine)
    return sum(1 for r in streams if r.get("started_at") and day(r) == d0
               and r["started_at"] <= mine["started_at"]) or None

class Store:
    """Zápisy do Supabase. Dary jdou přes frontu, takže výpadek sítě nic neztratí.

    Dva režimy: se secret klíčem zapisuje přímo do tabulek (sběrač vlastníka), s tokenem
    (COLLECTOR_TOKEN + veřejný klíč) jen přes funkce collector_* – nic nečte, nemění ani nemaže.
    """

    def __init__(self, url: str, key: str, token: str | None = None):
        self.token = token
        self.url = url.rstrip("/")
        headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):  # legacy JWT klíč; nové sb_secret_ klíče jdou jen v 'apikey'
            headers["Authorization"] = f"Bearer {key}"
        self.http = httpx.AsyncClient(base_url=url.rstrip("/") + "/rest/v1",
                                      headers=headers, timeout=20)
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        # Profilovky dárců a obrázky darů -> Supabase Storage (buckety avatars, gifts). Jen se secret klíčem.
        self.storage = httpx.AsyncClient(base_url=url.rstrip("/") + "/storage/v1", timeout=30,
                                         headers={"apikey": key, "Authorization": f"Bearer {key}"})
        self.image_q: asyncio.Queue[tuple[str, str, str]] = asyncio.Queue(maxsize=500)   # (druh, klíč, adresa)
        self.image_done: dict[tuple[str, str], float] = {}   # (druh, klíč) -> kdy naposledy (i neúspěšně) zpracováno
        self.image_logged: set[str] = set()                   # do logu jen první úspěch / chyba za druh a běh
        # Živé dění pro web (komentáře, dary, duely) – jen dočasné, při dlouhém výpadku se zahazuje
        self.feed_q: asyncio.Queue[dict] = asyncio.Queue(maxsize=3000)
        # Komentáře dárců (web: „💬“ u dárce) – jen od účtů, které už někdy darovaly
        self.comment_q: asyncio.Queue[dict] = asyncio.Queue(maxsize=5000)
        self.donors: dict[str, set[str]] = {}          # účet → user_id dárců (načte se při startu LIVE)

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        r = await self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
        return r

    async def _rpc(self, fn: str, **args):
        r = await self._req("POST", f"/rpc/{fn}", json={"p_token": self.token, **args})
        return r.json() if r.content else None

    async def register(self, streamers: list[str]) -> str | None:
        """Založí účty pro web. V režimu s tokenem ověří token a vrátí jméno sběrače od vlastníka."""
        if self.token:
            return await self._rpc("collector_register", p_streamers=streamers)
        for name in streamers:
            await self._req("POST", "/streamers", params={"on_conflict": "name"},
                            headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
                            json={"name": name})
        return None

    async def open_stream(self, streamer: str, room_id: str) -> int:
        """Založí vysílání; při znovupřipojení do stejné místnosti vrátí existující."""
        if self.token:
            return int(await self._rpc("collector_open_stream", p_streamer=streamer, p_room_id=room_id))
        r = await self._req("POST", "/streams", params={"on_conflict": "streamer,room_id", "select": "id"},
                            headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                            json={"streamer": streamer, "room_id": room_id, "ended_at": None})
        return int(r.json()[0]["id"])

    async def close_stream(self, stream_id: int) -> None:
        if self.token:
            await self._rpc("collector_close_stream", p_stream_id=stream_id)
            return
        await self._req("PATCH", "/streams",
                        params={"id": f"eq.{stream_id}", "ended_at": "is.null"},
                        headers={"Prefer": "return=minimal"},
                        json={"ended_at": now_iso()})

    async def close_open_streams(self, streamer: str) -> None:
        """Uzavře vysílání účtu, která zůstala otevřená (výpadek sítě při konci LIVE, pád/restart PC).
        Konec = poslední zachycený okamžik, označený v DB jako nejistý."""
        if self.token:
            await self._rpc("collector_close_streamer", p_streamer=streamer)
        else:
            await self._req("POST", "/rpc/close_streamer", json={"p_streamer": streamer})

    async def set_room_start(self, stream_id: int, started: float) -> None:
        """Skutečný začátek vysílání podle TikToku – web pak ukáže i výpadek na začátku (sběrač zapnutý pozdě)."""
        iso = datetime.fromtimestamp(started, timezone.utc).isoformat()
        if self.token:
            await self._rpc("collector_room_start", p_stream_id=stream_id, p_started_at=iso)
        else:
            await self._req("POST", "/rpc/set_room_start", json={"p_stream_id": stream_id, "p_started_at": iso})

    async def set_play_url(self, stream_id: int, url: str) -> None:
        """Přímá adresa videa (FLV z CDN TikToku) pro přehrávač na webu – ve filtru „Poslední LIVE“."""
        if self.token:
            await self._rpc("collector_play_url", p_stream_id=stream_id, p_url=url)
        else:
            await self._req("POST", "/rpc/set_play_url", json={"p_stream_id": stream_id, "p_url": url})

    async def set_live_state(self, stream_id: int, data: dict) -> None:
        """14. 12.: stav běžícího LIVE pro banner na webu (diváci, duel, název, profilovka). Jen sběrač vlastníka."""
        if not self.token:
            await self._req("POST", "/rpc/set_live_state", json={"p_stream_id": stream_id, "p_data": data})

    async def add_battle(self, row: dict) -> None:
        """Výsledek duelu (historie duelů na webu)."""
        if self.token:
            await self._rpc("collector_add_battle", p=row)
        else:
            await self._req("POST", "/rpc/add_battle", json={"p": row})

    async def set_stream_video(self, video_id: str, stream_id: int, part: int, title: str, published: str) -> None:
        """Video z YouTube kanálu spárované s vysíláním (archiv záznamů na webu)."""
        args = {"p_video_id": video_id, "p_stream_id": stream_id, "p_part": part, "p_title": title,
                "p_published": published}
        if self.token:
            await self._rpc("collector_stream_video", **args)
        else:
            await self._req("POST", "/rpc/set_stream_video", json=args)

    async def public_rpc(self, fn: str, **args):
        """Veřejné funkce webu (list_streams, leaderboard…) – fungují se secret klíčem i s tokenem."""
        r = await self._req("POST", f"/rpc/{fn}", json=args)
        return r.json() if r.content else None

    async def load_donors(self, streamer: str) -> None:
        """Při startu vysílání: kdo už někdy daroval – jejich komentáře se budou ukládat."""
        try:
            ids = await self.public_rpc("donor_ids", p_streamer=streamer) or []
            self.donors.setdefault(streamer, set()).update(str(x) for x in ids)
            log.info("@%s: ukládám komentáře %s dárců (a dalších od jejich prvního daru)", streamer,
                     len(self.donors[streamer]))
        except Exception as ex:
            log.warning("@%s: seznam dárců pro komentáře se nepodařilo načíst: %s – komentáře jen od nových dárců",
                        streamer, ex)

    def add_comment(self, row: dict) -> None:
        try:
            self.comment_q.put_nowait(row)
        except asyncio.QueueFull:
            pass

    async def comment_writer(self) -> None:
        """Komentáře dárců po dávkách á 2 s; při výpadku sítě se drží a zkouší znovu (max ~5000 ve frontě)."""
        warned = False
        while True:
            batch = [await self.comment_q.get()]
            await asyncio.sleep(2)
            while not self.comment_q.empty() and len(batch) < 300:
                batch.append(self.comment_q.get_nowait())
            delay = 5
            while True:
                try:
                    if self.token:
                        await self._rpc("collector_add_comments", p_rows=batch)
                    else:
                        await self._req("POST", "/rpc/add_comments", json={"p_rows": batch})
                    warned = False
                    break
                except Exception as ex:
                    if not warned:
                        log.warning("Komentáře dárců (%s) se nepodařilo uložit: %s – zkusím znovu", len(batch), ex)
                        warned = True
                    if str(ex).startswith("Supabase 4"):        # chyba v datech / oprávnění – opakování nepomůže
                        break
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 300)

    async def heartbeat(self, name: str, streamers: list[str], record_enabled: bool) -> None:
        """Každých 30 s zapíše do tabulky collectors, že sběrač žije (web ukazuje online/offline)."""
        started, failed = now_iso(), False
        while True:
            try:
                if self.token:                                  # jméno určuje token, ne COLLECTOR_NAME
                    await self._rpc("collector_heartbeat", p_started_at=started, p_streamers=streamers,
                                    p_live=sorted(LIVE), p_recording=sorted(RECORDING),
                                    p_record_enabled=record_enabled)
                else:
                    await self._req("POST", "/collectors", params={"on_conflict": "name"},
                                    headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                                    json={"name": name, "started_at": started, "last_seen": now_iso(),
                                          "streamers": streamers, "live": sorted(LIVE),
                                          "recording": sorted(RECORDING), "record_enabled": record_enabled})
                if failed:
                    log.info("Heartbeat zase funguje")
                failed = False
            except Exception as ex:
                if not failed:                                  # nezahlcovat log každých 30 s
                    log.warning("Heartbeat se nepodařilo zapsat: %s", ex)
                failed = True
            await asyncio.sleep(HEARTBEAT_EVERY)

    async def stream_top(self, streamer: str, stream_id: int, limit: int = 10) -> tuple[list[dict], dict]:
        """Top dárci a součty jednoho vysílání (veřejné RPC webu – funguje se secret klíčem i s tokenem)."""
        top = (await self._req("POST", "/rpc/leaderboard", json={
            "p_streamer": streamer, "p_stream_id": stream_id, "p_limit": limit})).json() or []
        totals = (await self._req("POST", "/rpc/leaderboard_totals", json={
            "p_streamer": streamer, "p_stream_id": stream_id})).json() or []
        return top, (totals[0] if totals else {})

    async def alltime_before(self, streamer: str, stream_id: int, limit: int = 100) -> list[dict]:
        """Celkový žebříček bez tohoto vysílání (pro overlay: celkové top 3 se ve videu průběžně dopočítá
        z darů vysílání). Vrací [{user_id, unique_id, nickname, diamonds}] seřazené sestupně."""
        everyone = (await self._req("POST", "/rpc/leaderboard", json={
            "p_streamer": streamer, "p_period": "all", "p_limit": limit + 50})).json() or []
        this = (await self._req("POST", "/rpc/leaderboard", json={
            "p_streamer": streamer, "p_stream_id": stream_id, "p_limit": 5000})).json() or []
        minus = {str(r.get("user_id")): int(r.get("diamonds") or 0) for r in this}
        rows = [{"user_id": str(r.get("user_id")), "unique_id": r.get("unique_id"), "nickname": r.get("nickname"),
                 "diamonds": int(r.get("diamonds") or 0) - minus.get(str(r.get("user_id")), 0)} for r in everyone]
        return sorted((r for r in rows if r["diamonds"] > 0), key=lambda r: -r["diamonds"])[:limit]

    async def overlay_stats(self, streamer: str, stream_id: int) -> dict:
        """Pro overlay: rekord vysílání před tímto (lišta k rekordu), kdo z dárců vysílání daroval poprvé v životě
        (NOVÁČEK) a pořadí vysílání. {"record": {"diamonds", "started_at"} | None, "new": [user_id], "stream_no"}."""
        streams = await self.public_rpc("list_streams", p_streamer=streamer) or []
        prior = [r for r in streams if int(r.get("id") or 0) != int(stream_id)]
        best = max(prior, key=lambda r: int(r.get("diamonds") or 0), default=None)
        record = ({"diamonds": int(best["diamonds"]), "started_at": best.get("started_at")}
                  if best and int(best.get("diamonds") or 0) > 0 else None)
        everyone = (await self._req("POST", "/rpc/leaderboard", json={
            "p_streamer": streamer, "p_period": "all", "p_limit": 5000})).json() or []
        this = (await self._req("POST", "/rpc/leaderboard", json={
            "p_streamer": streamer, "p_stream_id": stream_id, "p_limit": 5000})).json() or []
        total = {str(r.get("user_id")): int(r.get("diamonds") or 0) for r in everyone}
        new = [str(r.get("user_id")) for r in this
               if total.get(str(r.get("user_id")), 0) - int(r.get("diamonds") or 0) <= 0]
        mine = next((r for r in streams if int(r.get("id") or 0) == int(stream_id)), None)
        no = sum(1 for r in streams if mine and r.get("started_at") <= mine.get("started_at")) or None
        return {"record": record, "new": new, "stream_no": no, "day_no": day_number(streams, mine)}

    def add_gift(self, row: dict) -> None:
        row.setdefault("ts", now_iso())
        self.queue.put_nowait(row)

    def add_image(self, kind: str, key, src: str | None) -> None:
        """Naplánuje stažení obrázku (profilovka / dar) – nejvýš jednou za dobu obnovy daného druhu."""
        if self.token or not src or key in (None, "", 0):
            return
        key = str(key)
        refresh = IMAGE_KINDS[kind][4]
        last = self.image_done.get((kind, key))
        if last and time.time() - last < refresh:
            return
        self.image_done[(kind, key)] = time.time()
        try:
            self.image_q.put_nowait((kind, key, src))
        except asyncio.QueueFull:
            self.image_done.pop((kind, key), None)

    def add_avatar(self, user_id: str, src: str | None) -> None:
        self.add_image("avatar", user_id, src)

    async def sync_gift_images(self, client, room_id) -> None:
        """Obrázky všech darů z nabídky TikToku (~900), které ještě v úložišti nemáme – nový nebo vzácný dar
        (i ručně doplněný) pak má obrázek hned. Nejvýš jednou za 24 h; fronta se plní postupně (await put)."""
        if self.token or time.time() - getattr(self, "_gift_sync_at", 0) < 86400:
            return
        self._gift_sync_at = time.time()
        try:
            data = await asyncio.wait_for(client.web.fetch_gift_list(room_id=str(room_id)), 30)
            gifts = (data or {}).get("gifts") or ((data or {}).get("data") or {}).get("gifts") or []
            have = {str(r["gift_id"]) for r in (await self._req(
                "GET", "/gift_images", params={"select": "gift_id", "limit": "10000"})).json() or []}
            todo = []
            for g in gifts:
                gid = str(g.get("id") or "")
                urls = ((g.get("image") or {}).get("url_list") or (g.get("icon") or {}).get("url_list") or [])
                if gid and gid not in have and urls:
                    todo.append((gid, urls[0]))
            log.info("Nabídka darů TikToku: %d darů, chybí obrázek u %d – doplňuji na pozadí", len(gifts), len(todo))
            for gid, url in todo:
                self.image_done[("gift", gid)] = time.time()
                await self.image_q.put(("gift", gid, url))
        except Exception as ex:
            log.warning("Nabídku darů TikToku se nepodařilo načíst: %s: %s", type(ex).__name__, ex)
            self._gift_sync_at = time.time() - 86400 + 3600    # další pokus za hodinu

    async def image_worker(self) -> None:
        """Na pozadí stáhne obrázek z TikToku a uloží ho do Supabase (<bucket>/<klíč>) – odkazy TikToku
        po čase vyprší, uložená kopie ne. Selhání nevadí: zkusí se znovu při dalším daru (za 10 min+)."""
        if self.token:
            return
        async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                     headers={"User-Agent": BROWSER_UA}) as dl:
            while True:
                kind, key, src = await self.image_q.get()
                bucket, table, col, label, refresh = IMAGE_KINDS[kind]
                try:
                    r = await dl.get(src)
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if r.status_code != 200 or not ctype.startswith("image/") or not 0 < len(r.content) <= 20_000_000:
                        raise RuntimeError(f"stažení: HTTP {r.status_code}, {ctype or '?'}, {len(r.content)} B")
                    content = r.content
                    if len(content) > 500_000:          # 1. 12.: animovaný dar k eventu měl 3,3 MB → zmenšit
                        content, ctype = await asyncio.to_thread(shrink_image, content)
                    up = await self.storage.post(f"/object/{bucket}/{key}", content=content,
                                                 headers={"Content-Type": ctype, "x-upsert": "true",
                                                          "cache-control": "max-age=604800"})
                    if up.status_code >= 400:
                        raise RuntimeError(f"úložiště {up.status_code}: {up.text[:200]}")
                    await self._req("POST", table, params={"on_conflict": col},
                                    headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                                    json={col: int(key) if col == "gift_id" else key, "updated_at": now_iso()})
                    first = f"{kind}:ok" not in self.image_logged
                    log.log(logging.INFO if first else logging.DEBUG, label[0] + " (%s B)", key, len(content))
                    self.image_logged.add(f"{kind}:ok")
                except Exception as ex:
                    first = f"{kind}:err" not in self.image_logged
                    log.log(logging.WARNING if first else logging.DEBUG, label[1] + ": %s", key, ex)
                    self.image_logged.add(f"{kind}:err")
                    self.image_done[(kind, key)] = time.time() - refresh + 600   # další pokus nejdřív za 10 min

    def add_feed(self, stream_id: int | None, kind: str, data: dict, ts_ms: int | None = None) -> None:
        """Událost pro přehrávač na webu (comment / gift / battle / score / owner)."""
        if stream_id is None:
            return
        try:
            self.feed_q.put_nowait({"stream_id": stream_id, "kind": kind, "data": data,
                                    "ts": int(ts_ms or time.time() * 1000)})
        except asyncio.QueueFull:
            pass

    async def feed_writer(self) -> None:
        """Posílá živé dění pro web po dávkách á 1 s. Je to jen pro diváky živě – po 3 neúspěšných
        pokusech se dávka zahodí (dary se tím nijak neovlivní, ty jdou vlastní frontou)."""
        warned = False
        while True:
            batch = [await self.feed_q.get()]
            await asyncio.sleep(1)
            while not self.feed_q.empty() and len(batch) < 400:
                batch.append(self.feed_q.get_nowait())
            # průběh série darů (x1, x2, …): z jedné dávky stačí poslední stav stejného daru od stejného dárce
            later: set[tuple] = set()
            keep = []
            for r in reversed(batch):
                if r["kind"] == "gift":
                    key = (r["data"].get("uid"), r["data"].get("gift_id"))
                    if r["data"].get("streak") and key in later:
                        continue
                    later.add(key)
                keep.append(r)
            batch = keep[::-1]
            for attempt in range(3):
                try:
                    if self.token:
                        await self._rpc("collector_live_feed", p_rows=batch)
                    else:
                        await self._req("POST", "/rpc/add_live_feed", json={"p_rows": batch})
                    warned = False
                    break
                except Exception as ex:
                    if attempt == 2:
                        log.log(logging.DEBUG if warned else logging.WARNING,
                                "Živé dění pro web (%s událostí) se nepodařilo odeslat: %s", len(batch), ex)
                        warned = True
                    else:
                        await asyncio.sleep(2)

    async def writer(self) -> None:
        """Na pozadí posílá dary po dávkách; při chybě to zkusí znovu."""
        while True:
            batch = [await self.queue.get()]
            await asyncio.sleep(0.5)                       # chvíli počkej, ať se dávka naplní
            while not self.queue.empty() and len(batch) < 200:
                batch.append(self.queue.get_nowait())
            delay = 2
            while True:
                try:
                    # on_conflict=msg_id: stejný dar zapsaný druhým sběračem se tiše přeskočí
                    if self.token:
                        await self._rpc("collector_add_gifts", p_gifts=batch)
                    else:
                        await self._req("POST", "/gifts", params={"on_conflict": "msg_id"},
                                        headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
                                        json=batch)
                    break
                except Exception as ex:
                    log.warning("Zápis %s darů selhal (%s) – zkusím za %ss", len(batch), ex, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)


# --------------------------------------------------------------------------
# Nahrávání videa (volitelné, RECORD=1)
# --------------------------------------------------------------------------

QUALITIES = ["origin", "uhd", "hd", "sd", "ld"]
# Bez CREATE_NO_WINDOW by pythonw.exe (běh na pozadí) otevíral okno konzole pro ffmpeg
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


DEFAULT_YT_TITLE = "{ucet} – TikTok LIVE {datum}"
YT_AUTO = False      # render_job.py: video se nahraje na YouTube samo → zprávy „nahraj ručně“ posílá až render_job
DEFAULT_YT_HASHTAGS = "#ShopaholicAdel #FashionAdel #AdellOfficial #AdelaPulcova #GalerieHanby #TikTokLive"


def yt_hashtags(short: bool = False) -> str:
    """Hashtagy na konec popisu videa (YOUTUBE_HASHTAGS přepíše výchozí; YouTube jich u názvu ukáže max 3, nad 60 ignoruje)."""
    tags = (os.getenv("YOUTUBE_HASHTAGS") or DEFAULT_YT_HASHTAGS).split()
    if short and "#shorts" not in (t.lower() for t in tags):
        tags.append("#shorts")
    return " ".join(t if t.startswith("#") else "#" + t for t in tags[:15])


class RecordConfig:
    def __init__(self, ffmpeg: str, out_dir: Path, quality: str, share_dir: Path | None = None,
                 overlay: bool = False, youtube_dir: Path | None = None,
                 youtube_title: str = DEFAULT_YT_TITLE, youtube_link: str = "",
                 upload: str | None = None, rclone: str | None = None, remote_overlay: bool = False,
                 youtube: bool = False):
        self.ffmpeg, self.out_dir, self.quality, self.share_dir = ffmpeg, out_dir, quality, share_dir
        self.overlay = overlay
        self.youtube_dir = youtube_dir          # None = příprava pro YouTube vypnutá
        self.youtube_title, self.youtube_link = youtube_title, youtube_link
        self.upload, self.rclone = upload, rclone   # RECORD_UPLOAD: rclone cíl, např. gdrive:Shopadel
        self.remote_overlay = remote_overlay        # RECORD_OVERLAY=github: overlay vyrobí GitHub Actions
        self.youtube = youtube or youtube_dir is not None
        # YOUTUBE_UPLOAD: private / unlisted / public = GitHub Actions video rovnou nahraje (None = ručně)
        import youtube_api
        self.youtube_upload = youtube_api.privacy_from_env(os.getenv("YOUTUBE_UPLOAD")) if self.youtube else None
        # YOUTUBE_PLAYLIST: hlavní video (ne Shorts) po nahrání zařadit do playlistu – název nebo ID (8. 12.)
        self.youtube_playlist = (os.getenv("YOUTUBE_PLAYLIST") or "").strip().strip('"')

    @classmethod
    def from_env(cls) -> "RecordConfig | None":
        if os.getenv("RECORD", "").strip().lower() not in ("1", "true", "yes", "ano"):
            return None
        ffmpeg = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
        if not ffmpeg or not Path(ffmpeg).exists():
            log.warning("RECORD=1, ale ffmpeg nebyl nalezen (nainstaluj ho, nebo nastav FFMPEG_PATH) – nahrávání vypnuto")
            return None
        out = Path(os.getenv("RECORD_DIR") or "recordings")
        if not out.is_absolute():
            out = Path(__file__).resolve().parent / out
        quality = (os.getenv("RECORD_QUALITY") or "origin").strip().lower()
        if quality not in QUALITIES:
            quality = "origin"
        share = Path(os.getenv("RECORD_SHARE_DIR")) if os.getenv("RECORD_SHARE_DIR") else None
        mode = (os.getenv("RECORD_OVERLAY") or "").strip().lower()
        overlay = mode in ("1", "true", "yes", "ano")
        remote_overlay = mode == "github"
        upload = (os.getenv("RECORD_UPLOAD") or "").strip().rstrip("/") or None
        rclone = None
        if upload:
            rclone = os.getenv("RCLONE_PATH") or shutil.which("rclone")
            if not rclone:
                log.warning("RECORD_UPLOAD je nastavené, ale rclone nebyl nalezen (nainstaluj ho, nebo nastav "
                            "RCLONE_PATH) – záznamy zůstanou v %s", out)
                upload = None
            elif share:
                log.warning("RECORD_UPLOAD a RECORD_SHARE_DIR nejdou spolu – použije se RECORD_UPLOAD (%s)", upload)
                share = None
        if overlay and upload:
            log.warning("S RECORD_UPLOAD se overlay vyrábí přes GitHub Actions – nastav RECORD_OVERLAY=github "
                        "(RECORD_OVERLAY=1 se ignoruje)")
        if remote_overlay and not upload:
            log.warning("RECORD_OVERLAY=github vyžaduje RECORD_UPLOAD (video musí být na Google Drivu) – overlay vypnut")
            remote_overlay = False
        yt_dir, youtube = None, False
        if env_on("YOUTUBE_PREP"):
            if remote_overlay:
                youtube = True                   # složku YouTube na Drivu naplní GitHub Actions
            elif not overlay:
                log.warning("YOUTUBE_PREP=1 vyžaduje RECORD_OVERLAY=1 nebo github (na YouTube jdou videa s overlayem) – "
                            "příprava pro YouTube vypnuta")
            else:
                yt_dir = Path(os.getenv("YOUTUBE_DIR")) if os.getenv("YOUTUBE_DIR") else (share or out) / "YouTube"
                if not yt_dir.is_absolute():
                    yt_dir = Path(__file__).resolve().parent / yt_dir
        title = (os.getenv("YOUTUBE_TITLE") or "").strip() or DEFAULT_YT_TITLE
        return cls(ffmpeg, out, quality, share, overlay and not upload, yt_dir if not upload else None, title,
                   (os.getenv("YOUTUBE_LINK") or "").strip(), upload, rclone, remote_overlay, youtube)


def pick_stream_url(room_info: dict, quality: str) -> str | None:
    """Najde FLV adresu streamu v room info; zkouší zvolenou kvalitu a pak horší."""
    su = room_info.get("stream_url") or {}
    try:
        data = json.loads(su["live_core_sdk_data"]["pull_data"]["stream_data"])["data"]
        order = QUALITIES[QUALITIES.index(quality):] + QUALITIES[:QUALITIES.index(quality)]
        for q in order:
            url = ((data.get(q) or {}).get("main") or {}).get("flv")
            if url:
                return url
    except (KeyError, TypeError, ValueError):
        pass
    for key in ("FULL_HD1", "HD1", "SD1", "SD2"):          # starší formát odpovědi
        if (su.get("flv_pull_url") or {}).get(key):
            return su["flv_pull_url"][key]
    return su.get("rtmp_pull_url") or None



def _find_stream_data(obj, depth: int = 0) -> str | None:
    """V odpovědi webu najde první `stream_data` (JSON řetězec s adresami videa podle kvality)."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        sd = obj.get("stream_data")
        if isinstance(sd, str) and sd.startswith("{"):
            return sd
        for v in obj.values():
            found = _find_stream_data(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_stream_data(v, depth + 1)
            if found:
                return found
    return None


AGE_NOTIFIED: set[str] = set()     # účty, u kterých už přišla zpráva „18+ a video nejde načíst“ (do restartu)


async def fetch_room_info_any(client, streamer: str) -> dict:
    """Room info pro nahrávání a přehrávač na webu. Vysílání 18+: dotaz knihovny (webcast /room/info) podle
    TikTokLive 7.0.1 u 18+ nefunguje ani s přihlášením (1. 12. odpoledne: AgeRestrictedError i s cookie, video
    chybí). Prohlížeč bere adresu videa z www.tiktok.com/api-live/user/room/ → při AgeRestrictedError zkusit
    to samé (s cookie z .env) a poskládat z toho stejný tvar, jaký čeká pick_stream_url()."""
    try:
        return await asyncio.wait_for(client.web.fetch_room_info(), 30) or {}
    except AgeRestrictedError:
        if FetchRoomIdAPIRoute is None:
            raise
    resp = await asyncio.wait_for(FetchRoomIdAPIRoute.fetch_user_room_data(web=client.web, unique_id=streamer), 30)
    data = (resp or {}).get("data") or {}
    room, user = data.get("liveRoom") or {}, data.get("user") or {}
    sd = _find_stream_data(room.get("streamData") or room)
    if not sd:
        raise AgeRestrictedError("adresa videa není ani v odpovědi webu TikToku (začátek vysílání, "
                                 "nebo 18+ bez platného přihlášení TIKTOK_SESSIONID / TIKTOK_TARGET_IDC)")
    status = room.get("status") or user.get("status")
    info = {"stream_url": {"live_core_sdk_data": {"pull_data": {"stream_data": sd}}},
            "status": 4 if status == 4 else 2,
            "create_time": room.get("startTime") or 0,
            "owner": {"id_str": str(user.get("id") or ""), "display_id": user.get("uniqueId") or streamer,
                      "nickname": user.get("nickname") or ""},
            "_age_restricted": True}
    if streamer not in AGE_NOTIFIED:
        AGE_NOTIFIED.add(streamer)
        log.info("@%s: vysílání je 18+ – adresa videa načtena přes web TikToku", streamer)
    return info


class Recorder:
    """
    Nahrává LIVE přes ffmpeg (bez překódování) do .ts – ten zůstane přehratelný i při pádu PC.
    Když se spojení přeruší a vysílání pořád běží, naváže dalším dílem. Po skončení převede
    díly na .mp4 (bezztrátově) a .ts smaže.
    """

    def __init__(self, streamer: str, client, cfg: RecordConfig, room_id: str = "",
                 stream_id: int | None = None, store: "Store | None" = None):
        self.streamer, self.client, self.cfg = streamer, client, cfg
        self.stream_id, self.store = stream_id, store      # pro popis videa na YouTube (top dárci)
        self.room_id = room_id
        self.proc: asyncio.subprocess.Process | None = None
        self.stopping = False
        self.parts: list[Path] = []
        self.task: asyncio.Task | None = None
        self.folder = cfg.out_dir / streamer
        self.base = datetime.now().strftime("%Y-%m-%d_%H-%M")
        self.events_path = self.folder / f"{self.base}.events.jsonl"
        self.avatar_uids: set[str] = set()                 # komentující tohoto vysílání (zip s fotkami pro overlay)
        self._events_failed = False
        self.event({"type": "meta", "streamer": streamer, "room_id": room_id, "v": 1})

    def event(self, data: dict) -> None:
        """Zapíše událost (dar, komentář, bitva…) s časem do <záznam>.events.jsonl – podklad pro overlay.py."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 3), **data}, ensure_ascii=False) + "\n")
        except Exception as ex:
            if not self._events_failed:
                log.warning("@%s: nepodařilo se zapsat události: %s", self.streamer, ex)
            self._events_failed = True

    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            await self._record()
            if self.stopping or not await self._wait_continue():
                break
        log.info("@%s: nahrávání skončilo, dokončuji záznam (%s díl/y)", self.streamer, len(self.parts))
        await self._finalize()

    async def _wait_continue(self) -> bool:
        """Po konci LIVE ještě continue_gap() s počká, jestli vysílání nepokračuje v nové místnosti (resume())."""
        gap = continue_gap()
        if gap <= 0:
            return False
        self._resume = asyncio.Event()
        RESUMABLE[self.streamer] = self
        log.info("@%s: vysílání skončilo – záznam ještě %.0f s čeká na případné pokračování", self.streamer, gap)
        try:
            await asyncio.wait_for(self._resume.wait(), gap)
            return not self.stopping
        except asyncio.TimeoutError:
            return False
        finally:
            if RESUMABLE.get(self.streamer) is self:
                del RESUMABLE[self.streamer]

    def resume(self, client, room_id: str, stream_id: int | None) -> None:
        """Pokračování vysílání v nové místnosti → nahrávat dál jako další díl téhož záznamu."""
        self.client, self.room_id, self.stream_id = client, room_id, stream_id
        self.event({"type": "meta", "streamer": self.streamer, "room_id": room_id, "v": 1, "continue": True})
        ev = getattr(self, "_resume", None)
        if ev is not None:
            ev.set()

    async def _record(self) -> None:
        folder, base = self.folder, self.base
        folder.mkdir(parents=True, exist_ok=True)
        failures = 0
        age_fails = 0          # 18+ bez adresy videa: zkoušet dál celé vysílání (á 30 s, max ~2 h), ne jen 50 s
        while not self.stopping and failures < 5 and age_fails < 240:
            try:   # s limitem: při výpadku spojení dotaz visel donekonečna a záznam se nikdy nedokončil (24. 11.)
                info = await fetch_room_info_any(self.client, self.streamer)
                age_fails = 0
            except AgeRestrictedError as ex:
                # 2. 12.: TikTokLive hlásí „18+“ i tehdy, když TikTok vrátí prázdná data – typicky hned po startu
                # vysílání (dotaz 1 s po začátku, o 30 s později vše v pořádku, vysílání 18+ nebylo). Proto první
                # pokusy rychleji a zpráva na Telegram až po ~2 min neúspěchů.
                age_fails += 1
                if age_fails == 1:
                    log.info("@%s: nahrávání – TikTok zatím nevrátil info o vysílání (%s); zkouším znovu", self.streamer, ex)
                elif age_fails == 6:
                    log.warning("@%s: nahrávání – info o vysílání se nedaří načíst ani po ~2 min (%s); zkouším dál "
                                "každých 30 s", self.streamer, ex)
                    notify(f"⚠️ @{self.streamer}: video vysílání se nedaří načíst už ~2 minuty – zatím se nenahrává "
                           "(dary se sbírají dál). Možná je vysílání 18+ – pak zkontroluj přihlášení "
                           "(TIKTOK_SESSIONID / TIKTOK_TARGET_IDC v .env). Sběrač to zkouší dál každých 30 s.")
                await asyncio.sleep(10 if age_fails < 4 else 30)
                continue
            except Exception as ex:
                log.warning("@%s: nahrávání – nepodařilo se načíst info o vysílání: %s: %s",
                            self.streamer, type(ex).__name__, ex)
                info = None
            if self.stopping:
                break
            if info is not None and info.get("status") == 4:           # 4 = vysílání skončilo
                break
            if info is not None and not self.parts:                    # kdo je hostitel (strana v bitvě)
                owner = info.get("owner") or {}
                self.event({"type": "owner", "id": str(owner.get("id_str") or owner.get("id") or ""),
                            "display_id": owner.get("display_id") or self.streamer,
                            "nick": owner.get("nickname") or ""})
            url = pick_stream_url(info or {}, self.cfg.quality)
            if not url:
                failures += 1
                await asyncio.sleep(10)
                continue

            n = len(self.parts) + 1
            part = folder / (f"{base}.ts" if n == 1 else f"{base}_dil{n}.ts")
            self.parts.append(part)
            log.info("@%s: nahrávám video → %s", self.streamer, part)
            RECORDING.add(self.streamer)
            self.event({"type": "part", "file": part.stem})            # čas začátku dílu = čas 0 videa
            self.proc = await asyncio.create_subprocess_exec(
                self.cfg.ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error",
                "-rw_timeout", "20000000",                            # 20 s bez dat → ffmpeg skončí
                "-user_agent", "Mozilla/5.0", "-i", url,
                "-c", "copy", "-f", "mpegts", "-y", str(part),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
            tail: collections.deque[str] = collections.deque(maxlen=5)
            async for line in self.proc.stderr:                     # čte do konce ffmpeg
                tail.append(line.decode(errors="replace").strip())
            code = await self.proc.wait()
            self.proc = None
            RECORDING.discard(self.streamer)
            if self.stopping:
                break
            size = part.stat().st_size if part.exists() else 0
            failures = 0 if size > 1_000_000 else failures + 1
            log.info("@%s: ffmpeg skončil (kód %s, %.1f MB)%s – zkusím navázat", self.streamer, code,
                     size / 1e6, (": " + " | ".join(tail)) if tail else "")
            # Kód 0 = TikTok stream ukončil (typicky začátek/konec duelu, kdy přepne obraz) → navázat hned,
            # ať se ztratí co nejméně; při chybě nebo prázdném dílu chvíli počkat.
            await asyncio.sleep(0.5 if code == 0 and size > 100_000 else 5)

    async def stop(self) -> None:
        """Ukončí nahrávání slušně (klávesa q), aby se soubor korektně uzavřel, a počká na převod."""
        self.stopping = True
        RECORDING.discard(self.streamer)
        ev = getattr(self, "_resume", None)
        if ev is not None:                                   # čeká na pokračování → dokončit hned
            ev.set()
        proc = self.proc
        if proc and proc.returncode is None:
            try:
                proc.stdin.write(b"q")
                await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), 20)
            except Exception:
                proc.kill()
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 600)
            except asyncio.TimeoutError:            # shield: převod/přesun/overlay pokračuje na pozadí
                log.warning("@%s: převod nebo přesun záznamu trvá déle než 10 min – běží dál na pozadí "
                            "(sběrač nevypínej, hotovo = řádek „záznam uložen“)", self.streamer)
            except Exception as ex:
                log.warning("@%s: dokončení nahrávky selhalo: %s: %s", self.streamer, type(ex).__name__, ex)

    async def _finalize(self) -> None:
        """Po vysílání: díly .ts → MP4. Víc dílů (TikTok stream ukončí při začátku/konci duelu) se spojí do jednoho
        videa <začátek>.mp4; když spojit nejdou (jiný rozměr, rozbité časy), zůstanou díly. Overlay se vyrábí
        z jednotlivých dílů (každý má vlastní čas začátku) a pak se taky spojí."""
        parts = [p for p in self.parts if p.exists() and p.stat().st_size >= 100_000]
        for p in self.parts:                                  # prázdné pokusy o navázání
            if p not in parts:
                p.unlink(missing_ok=True)
        multi = len(parts) > 1
        local: list[Path] = []
        for part in parts:
            try:
                name = f"{self.base}_dil1.mp4" if multi and part.stem == self.base else part.stem + ".mp4"
                mp4 = await self._remux(part, part.with_name(name))
                if mp4:
                    local.append(mp4)
            except Exception as ex:                       # např. soubor zamčený antivirem / synchronizací
                log.warning("@%s: dokončení %s selhalo: %s", self.streamer, part.name, ex)
        if not local:
            return
        merged = None
        if len(local) > 1:
            merged = await concat_videos(self.cfg.ffmpeg, local, self.folder / f"{self.base}.mp4", self.streamer)
        if self.cfg.upload:
            await self._finalize_upload(local, merged)
            return
        overlay = self.cfg.overlay and self.events_path.exists()
        raws = [merged] if merged else local
        keep_local = overlay and len(local) > 1           # overlay se vyrábí z dílů → díly zatím nechat
        saved: list[Path] = []
        for f in raws:
            dest = f
            try:
                if self.cfg.share_dir:                    # do sdílené složky až hotový soubor
                    dest = self.cfg.share_dir / self.streamer / f.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    log.info("@%s: přesouvám %s do %s…", self.streamer, f.name, dest.parent)
                    if keep_local and f in local:
                        await asyncio.to_thread(shutil.copyfile, str(f), str(dest))
                    else:
                        await asyncio.to_thread(shutil.move, str(f), str(dest))
                log.info("@%s: záznam uložen: %s (%.1f MB)", self.streamer, dest, dest.stat().st_size / 1e6)
            except Exception as ex:
                log.warning("@%s: přesun %s do sdílené složky selhal (%s) – zůstává %s", self.streamer, f.name, ex, f)
                dest = f
            saved.append(dest)
        if merged and not keep_local:                     # díly jsou ve spojeném videu
            for f in local:
                f.unlink(missing_ok=True)
        events = self.events_path
        if events.exists() and self.cfg.share_dir:        # kopie událostí k videu (ruční overlay.py)
            try:
                dest = self.cfg.share_dir / self.streamer / events.name
                await asyncio.to_thread(shutil.copyfile, str(events), str(dest))
            except Exception as ex:
                log.warning("@%s: kopie událostí do sdílené složky selhala: %s", self.streamer, ex)
        if overlay:
            videos = local if len(local) > 1 else saved
            task = asyncio.create_task(render_overlays(
                self.streamer, videos, events, self.cfg, self.store, self.stream_id,
                combine=self.base if len(local) > 1 else None, cleanup=local if len(local) > 1 else []))
            OVERLAY_TASKS.add(task)
            task.add_done_callback(OVERLAY_TASKS.discard)

    async def _finalize_upload(self, local: list[Path], merged: Path | None) -> None:
        """RECORD_UPLOAD: hotové MP4 a události nahraje přes rclone na Google Drive (<cíl>/<účet>/) a lokálně je smaže.
        S RECORD_OVERLAY=github navíc založí úlohu ve frontě <cíl>/_fronta/ a spustí GitHub Actions, které overlay
        vyrobí a výsledek uloží zpátky na Drive. Když nahrání selže, soubory zůstanou v RECORD_DIR (nic se neztratí)."""
        cfg, s = self.cfg, self.streamer
        folder = f"{cfg.upload}/{s}"
        gh = cfg.remote_overlay and self.events_path.exists()
        raws = [merged] if merged else local
        failed: list[str] = []
        uploaded: list[str] = []                           # cesty na Drivu relativně k RECORD_UPLOAD
        for f in raws:
            if await rclone_upload(cfg, f, f"{folder}/{f.name}", s):
                uploaded.append(f"{s}/{f.name}")
            else:
                failed.append(f.name)
        work: list[str] = []
        if gh and merged and not failed:                   # overlay se vyrábí z dílů → díly do pracovní složky
            for f in local:
                if await rclone_upload(cfg, f, f"{cfg.upload}/_prace/{self.base}/{f.name}", s):
                    work.append(f"_prace/{self.base}/{f.name}")
                else:
                    failed.append(f.name)
        elif merged and not failed:
            for f in local:                                # díly jsou ve spojeném videu
                f.unlink(missing_ok=True)
        events = self.events_path
        events_remote = f"{s}/{events.name}"
        if events.exists() and not await rclone_upload(cfg, events, f"{cfg.upload}/{events_remote}", s, keep=True):
            failed.append(events.name)
        avatars_remote = None
        if gh:                                             # fotky komentujících pro overlay v GitHub Actions
            z = await asyncio.to_thread(self._avatars_zip)
            if z is not None and await rclone_upload(cfg, z, f"{cfg.upload}/_prace/{z.name}", s):
                avatars_remote = f"_prace/{z.name}"
        if failed:
            notify(f"⚠️ <b>Záznam se nepodařilo nahrát na Google Drive</b>\n@{tg_escape(s)} · "
                   f"{tg_escape(', '.join(failed))}\nSoubory zůstaly na Raspberry v <code>{tg_escape(str(self.folder))}"
                   f"</code> – podrobnosti v logu sběrače.")
            return
        if not gh:
            return
        cleanup = [f"_prace/{self.base}"] if work else []
        if avatars_remote:
            cleanup.append(avatars_remote)
        await queue_overlay_job(cfg, self.store, s, self.base, self.stream_id, work or uploaded, events_remote,
                                self.folder, cleanup=cleanup, avatars=avatars_remote)

    def _avatars_zip(self) -> Path | None:
        """Profilovky komentujících tohoto vysílání (avatars/<uid>.jpg) do jednoho zipu – Drive je pomalý na tisíce
        malých souborů. Zip se po nahrání smaže."""
        import zipfile
        files = [f for uid in sorted(self.avatar_uids) if (f := self.folder / "avatars" / f"{uid}.jpg").exists()]
        if not files:
            return None
        z = self.folder / f"{self.base}.avatars.zip"
        try:
            with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:      # JPEG už je zkomprimovaný
                for f in files:
                    zf.write(f, f.name)
            log.info("@%s: profilovky komentujících pro overlay: %d (%.1f MB)", self.streamer, len(files),
                     z.stat().st_size / 1e6)
            return z
        except Exception as ex:
            log.warning("@%s: zip s profilovkami se nepovedl: %s", self.streamer, ex)
            return None

    async def _remux(self, part: Path, mp4: Path) -> Path | None:
        """Bezztrátový převod dílu .ts → .mp4 (v pracovní složce); .ts se po úspěchu smaže."""
        log.info("@%s: převádím %s na MP4 (%.1f MB)…", self.streamer, part.name, part.stat().st_size / 1e6)
        proc = await asyncio.create_subprocess_exec(
            self.cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(part),
            "-c", "copy", "-movflags", "+faststart", str(mp4),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, creationflags=NO_WINDOW)
        if await proc.wait() == 0 and mp4.exists() and mp4.stat().st_size > 0:
            part.unlink(missing_ok=True)
            return mp4
        mp4.unlink(missing_ok=True)
        log.warning("@%s: převod na MP4 se nepovedl, záznam zůstává jako %s", self.streamer, part)
        return None


async def queue_overlay_job(cfg: RecordConfig, store: "Store | None", s: str, base: str, stream_id: int | None,
                            videos: list[str], events_remote: str, folder: Path, cleanup: list[str] | None = None,
                            avatars: str | None = None) -> bool:
    """Založí úlohu pro overlay ve frontě <cíl>/_fronta/ na Drivu a spustí GitHub Actions.
    videos = cesty na Drivu relativně k RECORD_UPLOAD (díly v pořadí)."""
    top, totals, alltime, stats = [], {}, [], {}
    if cfg.youtube and store is not None and stream_id is not None:
        try:
            top, totals = await store.stream_top(s, stream_id)
        except Exception as ex:
            log.warning("@%s: top dárce pro popis videa se nepodařilo načíst: %s", s, ex)
    if store is not None and stream_id is not None:
        try:
            alltime = await store.alltime_before(s, stream_id)
        except Exception as ex:
            log.warning("@%s: celkový žebříček pro overlay se nepodařilo načíst: %s", s, ex)
        try:
            stats = await store.overlay_stats(s, stream_id)
        except Exception as ex:
            log.warning("@%s: statistiky pro overlay (rekord, nováčci) se nepodařilo načíst: %s", s, ex)
    job = {"v": 1, "streamer": s, "base": base, "stream_id": stream_id,
           "videos": videos, "events": events_remote, "avatars": avatars,
           "combine": base if len(videos) > 1 else None,
           "cleanup": cleanup or [],
           "youtube": {"title": cfg.youtube_title, "link": cfg.youtube_link, "upload": cfg.youtube_upload,
                       "playlist": cfg.youtube_playlist}
           if cfg.youtube else None,
           "top": top, "totals": totals, "alltime": alltime, "stats": stats, "created": now_iso(), "attempts": 0}
    name = f"{s}_{base}.json"
    path = folder / name
    try:
        path.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as ex:
        log.warning("@%s: úlohu pro overlay se nepodařilo uložit: %s", s, ex)
        return False
    if not await rclone_upload(cfg, path, f"{cfg.upload}/_fronta/{name}", s):
        notify(f"⚠️ <b>Úlohu pro overlay se nepodařilo nahrát na Google Drive</b>\n@{tg_escape(s)} · "
               f"<code>{tg_escape(name)}</code> zůstala v <code>{tg_escape(str(folder))}</code>")
        return False
    log.info("@%s: úloha pro overlay ve frontě (%s/_fronta/%s)", s, cfg.upload, name)
    await github_dispatch(name, cfg.upload)
    return True


def part_key(p: str) -> tuple:
    """Pořadí dílů: <base>.mp4 / _dil1 první, pak _dil2, _dil3… (i _dil10 za _dil9)."""
    m = re.search(r"_dil(\d+)\.mp4$", p)
    return (int(m.group(1)) if m else 0, p)


def match_stream(rows: list[dict], base: str) -> int | None:
    """Vysílání v DB k záznamu <base> (RRRR-MM-DD_HH-MM, místní čas začátku nahrávání). Nahrávání může začít
    i později než vysílání (restart sběrače uprostřed LIVE – 27. 11. tak overlay neměl celkové top 3 ani rekord):
    přednost má vysílání, během kterého nahrávání začalo, jinak nejbližší začátek do 3 h."""
    try:
        start = datetime.strptime(base[:16], "%Y-%m-%d_%H-%M").astimezone()
    except ValueError:
        return None
    ts = lambda v: datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    inside = [r for r in rows if r.get("started_at") and ts(r["started_at"]) - timedelta(minutes=5) <= start
              and (not r.get("ended_at") or start <= ts(r["ended_at"]) + timedelta(minutes=5))]
    if inside:
        return int(max(inside, key=lambda r: ts(r["started_at"]))["id"])
    near = [r for r in rows if r.get("started_at") and abs(ts(r["started_at"]) - start) < timedelta(hours=3)]
    return int(min(near, key=lambda r: abs(ts(r["started_at"]) - start))["id"]) if near else None


async def resume_uploads(cfg: RecordConfig, store: "Store | None") -> None:
    """Po restartu sběrače: záznamy, které se nestihly nahrát na Drive (zůstala lokální MP4), dohraje
    a založí pro ně úlohu pro overlay. Díly, které už na Drivu jsou, se jen přidají do úlohy."""
    if not cfg.upload or not cfg.out_dir.exists():
        return
    for events in sorted(cfg.out_dir.glob("*/*.events.jsonl")):
        folder, s = events.parent, events.parent.name
        base = events.name[: -len(".events.jsonl")]
        if any(folder.glob(f"{base}*.ts")):              # ještě se nahrává / nedokončený převod – nesahat
            continue
        local = sorted((p for p in folder.glob(f"{base}*.mp4") if "_overlay" not in p.stem and "_short" not in p.stem),
                       key=lambda p: part_key(p.name))
        if not local:
            continue
        log.info("@%s: nalezen nedokončený záznam %s (%s díl/y na Pi) – dohrávám na Drive", s, base, len(local))
        remote_dir = f"{cfg.upload}/{s}"
        done: list[str] = []
        try:
            r = await asyncio.create_subprocess_exec(cfg.rclone, "lsf", remote_dir, "--include", f"{base}*.mp4",
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                     creationflags=NO_WINDOW)
            out, _ = await r.communicate()
            done = [x.strip() for x in out.decode(errors="replace").splitlines() if x.strip()]
        except Exception as ex:
            log.debug("rclone lsf: %s", ex)
        failed = []
        for f in local:
            if await rclone_upload(cfg, f, f"{remote_dir}/{f.name}", s):
                done.append(f.name)
            else:
                failed.append(f.name)
        events_remote = f"{s}/{events.name}"
        if not await rclone_upload(cfg, events, f"{cfg.upload}/{events_remote}", s, keep=True):
            failed.append(events.name)
        if failed:
            notify(f"⚠️ <b>Záznam se ani po restartu nepodařilo nahrát na Google Drive</b>\n@{tg_escape(s)} · "
                   f"{tg_escape(', '.join(failed))}\nSoubory zůstaly na Raspberry – podrobnosti v logu sběrače.")
            continue
        if not cfg.remote_overlay:
            continue
        stream_id = None
        if store is not None:
            try:
                rows = await store.public_rpc("list_streams", p_streamer=s) or []
                stream_id = match_stream(rows, base)
            except Exception as ex:
                log.warning("@%s: vysílání k záznamu %s se nepodařilo dohledat: %s", s, base, ex)
            if stream_id is None:
                log.warning("@%s: k záznamu %s jsem nenašel vysílání v databázi – overlay bude bez celkového žebříčku "
                            "a rekordu", s, base)
        videos = [f"{s}/{n}" for n in sorted(set(done), key=part_key)]
        await queue_overlay_job(cfg, store, s, base, stream_id, videos, events_remote, folder)


async def media_info(ffmpeg: str, video: Path) -> dict:
    """Základní parametry videa z výpisu `ffmpeg -i`: délka, kodek a rozměr obrazu, parametry zvuku."""
    info: dict = {}
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-i", str(video), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
        _, err = await proc.communicate()
        for line in err.decode(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("Duration:") and "duration" not in info:
                try:
                    h, m, sec = line.split(",")[0].split()[1].split(":")
                    info["duration"] = int(h) * 3600 + int(m) * 60 + float(sec)
                except ValueError:
                    pass
            mv = re.search(r"Video: (\w+).*?, (\d{2,5})x(\d{2,5})", line)
            if mv and "video" not in info:
                info["video"] = (mv.group(1), int(mv.group(2)), int(mv.group(3)))
            ma = re.search(r"Audio: (\w+).*?, (\d+) Hz, ([\w.]+)", line)
            if ma and "audio" not in info:
                info["audio"] = (ma.group(1), int(ma.group(2)), ma.group(3))
    except Exception as ex:
        log.debug("parametry videa %s: %s", video.name, ex)
    return info


async def concat_videos(ffmpeg: str, videos: list[Path], out: Path, streamer: str) -> Path | None:
    """Spojí videa bez překódování (concat demuxer). Jen když mají stejný kodek, rozměr a zvuk – jinak by výsledek
    nešel správně přehrát. Při jakékoli chybě vrátí None a díly zůstanou samostatně."""
    infos = [await media_info(ffmpeg, v) for v in videos]
    keys = {(i.get("video"), i.get("audio")) for i in infos}
    if len(keys) != 1 or not infos[0].get("video"):
        log.warning("@%s: díly nejdou spojit bez překódování (různé parametry: %s) – zůstanou samostatně",
                    streamer, "; ".join(f"{v.name} {i.get('video')}" for v, i in zip(videos, infos)))
        return None
    lst = out.with_suffix(".concat.txt")
    try:
        lst.write_text("".join("file '" + str(v.resolve()).replace("'", "'\\''") + "'\n" for v in videos),
                       encoding="utf-8")
        log.info("@%s: spojuji %s dílů → %s…", streamer, len(videos), out.name)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
            "-c", "copy", "-movflags", "+faststart", str(out),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
        _, err = await proc.communicate()
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
            return out
        log.warning("@%s: spojení dílů se nepovedlo – zůstanou samostatně: %s", streamer,
                    err.decode(errors="replace").strip()[-300:])
    except Exception as ex:
        log.warning("@%s: spojení dílů se nepovedlo – zůstanou samostatně: %s", streamer, ex)
    finally:
        lst.unlink(missing_ok=True)
    out.unlink(missing_ok=True)
    return None


UPLOAD_MIN_LIMIT = 900.0   # s – nejkratší limit na nahrání jednoho souboru (pak se rclone ukončí a zkusí znovu)


async def rclone_upload(cfg: RecordConfig, src: Path, dest: str, streamer: str, keep: bool = False,
                        attempts: int = 3) -> bool:
    """Nahraje soubor přes rclone (moveto = po ověření smaže lokální kopii, keep=True = copyto).
    Průběh píše do logu každou minutu; když se přenos zasekne (celkový limit podle velikosti), rclone ukončí
    a zkusí to znovu (29. 11.: nahrávání 220 MB viselo přes hodinu a posílalo data pořád dokola)."""
    size = src.stat().st_size / 1e6 if src.exists() else 0
    limit = max(UPLOAD_MIN_LIMIT, size * 6)              # s – i při ~170 kB/s by to stihl
    err_tail: list[str] = []
    for attempt in range(1, attempts + 1):
        log.info("@%s: nahrávám %s (%.1f MB) → %s…%s", streamer, src.name, size, dest,
                 f" (pokus {attempt}/{attempts})" if attempt > 1 else "")
        try:
            proc = await asyncio.create_subprocess_exec(
                cfg.rclone, "copyto", str(src), dest,           # smazání na Pi až po úspěchu (níž), ne moveto
                # 29. 11.: Drive API hlásí „Quota exceeded … Requests per minute“ (sdílené client ID rclone) – s 10
                # opakováními rclone po nahrání celého souboru vzdal poslední požadavek a začal znovu od nuly
                "--retries", "3", "--low-level-retries", "60", "--timeout", "5m", "--contimeout", "30s",
                "--log-level", "NOTICE",
                "--stats", "1m", "--stats-one-line", "--stats-log-level", "NOTICE",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
        except Exception as ex:
            log.warning("@%s: rclone se nepodařilo spustit: %s", streamer, ex)
            return False
        err_tail = []

        async def read() -> None:
            async for raw in proc.stderr:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                if "%" in line and ("ETA" in line or "/s" in line):   # průběh (jednou za minutu)
                    log.info("@%s: nahrávání %s – %s", streamer, src.name, line.split(": ", 2)[-1][:120])
                else:
                    err_tail.append(line[-300:])
                    del err_tail[:-8]
                    if "ERROR" in line:                  # chybu hned do logu (rclone pak zkouší znovu sám)
                        log.warning("@%s: rclone %s: %s", streamer, src.name, line.split(": ", 1)[-1][:300])

        try:
            await asyncio.wait_for(asyncio.gather(read(), proc.wait()), timeout=limit)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("@%s: nahrávání %s se zaseklo (přes %.0f min) – ukončuji a zkusím znovu%s", streamer,
                        src.name, limit / 60, (": " + " | ".join(err_tail)[-500:]) if err_tail else "")
            continue
        if proc.returncode == 0:
            log.info("@%s: nahráno na Drive: %s", streamer, dest)
            if not keep:
                try:
                    src.unlink()
                except OSError as ex:
                    log.warning("@%s: %s je na Drivu, ale na Pi ho nejde smazat: %s", streamer, src.name, ex)
            return True
        log.warning("@%s: nahrání %s selhalo (rclone kód %s): %s", streamer, src.name, proc.returncode,
                    " | ".join(err_tail)[-500:])
        if attempt < attempts:
            await asyncio.sleep(30 * attempt)
    return False


GITHUB_API = "https://api.github.com"
OVERLAY_WORKFLOW = "overlay.yml"


async def github_dispatch(job: str, remote: str) -> bool:
    """Spustí GitHub Actions workflow overlay.yml (GITHUB_DISPATCH_TOKEN = fine-grained token jen s Actions: write).
    Bez tokenu úloha počká na nejbližší plánovaný běh workflow (každých 6 h)."""
    token = (os.getenv("GITHUB_DISPATCH_TOKEN") or "").strip()
    repo = (os.getenv("GITHUB_REPO") or "KubaN5/tiktok_giftboard").strip()
    if not token:
        log.info("GITHUB_DISPATCH_TOKEN není nastavený – overlay vyrobí nejbližší plánovaný běh na GitHubu (do 6 h)")
        return False
    err = ""
    for attempt in range(4):
        try:
            async with httpx.AsyncClient(timeout=20) as http:
                r = await http.post(f"{GITHUB_API}/repos/{repo}/actions/workflows/{OVERLAY_WORKFLOW}/dispatches",
                                    headers={"Authorization": f"Bearer {token}",
                                             "Accept": "application/vnd.github+json",
                                             "X-GitHub-Api-Version": "2022-11-28"},
                                    json={"ref": os.getenv("GITHUB_BRANCH") or "main",
                                          "inputs": {"job": job, "remote": remote}})
            if r.status_code == 204:
                log.info("GitHub Actions spuštěno – overlay se vyrábí (%s)", job)
                return True
            err = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (401, 403, 404, 422):     # špatný token / repo / workflow – opakování nepomůže
                break
        except Exception as ex:
            err = f"{type(ex).__name__}: {ex}"
        await asyncio.sleep(10 * (attempt + 1))
    log.warning("GitHub Actions se nepodařilo spustit (%s) – úlohu zpracuje plánovaný běh (do 6 h)", err)
    notify(f"⚠️ <b>GitHub Actions se nepodařilo spustit</b>\n<code>{tg_escape(job)}</code>\n{tg_escape(err)}\n"
           "Overlay vyrobí plánovaný běh (do 6 h), nebo ho spusť ručně na GitHubu (Actions → Overlay videí).")
    return False


OVERLAY_TASKS: set[asyncio.Task] = set()
BACKGROUND: set[asyncio.Task] = set()
OVERLAY_LOCK = asyncio.Lock()
BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if sys.platform == "win32" else 0


async def render_overlays(streamer: str, videos: list[Path], events: Path, cfg: RecordConfig,
                          store: "Store | None" = None, stream_id: int | None = None,
                          combine: str | None = None, cleanup: list[Path] | None = None) -> list[Path]:
    """Na pozadí (a se sníženou prioritou) vyrobí *_overlay.mp4 přes overlay.py – jedno video po druhém.
    combine = díly jednoho vysílání: všechny se vyrobí ve stejném rozměru a spojí do <combine>_overlay.mp4.
    S YOUTUBE_PREP=1 hotové video přesune do složky pro YouTube (+ .txt s názvem a popisem), s Telegramem pošle zprávu.
    cleanup = pracovní soubory (díly), které se po úspěchu smažou. Vrací hotová videa (prázdné = nepovedlo se)."""
    script = Path(__file__).resolve().with_name("overlay.py")
    size = None
    alltime_file: Path | None = None                     # celkový žebříček před vysíláním → celkové top 3 v overlayi
    if store is not None and stream_id is not None and hasattr(store, "alltime_before"):
        try:
            rows = await store.alltime_before(streamer, stream_id)
            if rows:
                alltime_file = events.with_name(events.name.replace(".events.jsonl", "") + ".alltime.json")
                alltime_file.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except Exception as ex:
            log.warning("@%s: celkový žebříček pro overlay se nepodařilo načíst: %s", streamer, ex)
            alltime_file = None
    stats_file: Path | None = None                       # rekord, nováčci → lišta k rekordu, NOVÁČEK, závěrečná karta
    if store is not None and stream_id is not None and hasattr(store, "overlay_stats"):
        try:
            st = await store.overlay_stats(streamer, stream_id)
            if st:
                stats_file = events.with_name(events.name.replace(".events.jsonl", "") + ".stats.json")
                stats_file.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except Exception as ex:
            log.warning("@%s: statistiky pro overlay se nepodařilo načíst: %s", streamer, ex)
    playable = []                                        # 3. 12.: díl jen se zvukem (TikTok chvíli neposílal obraz)
    for v in videos:                                     # overlay bez obrazu neudělá – díl se vynechá, ne celá úloha
        if (await media_info(cfg.ffmpeg, v)).get("video"):
            playable.append(v)
        else:
            log.warning("@%s: %s nemá obraz (jen zvuk) – do videa s overlayem se nedá, vynechávám", streamer, v.name)
    if not playable:
        return []
    videos = playable
    if combine:                                          # rozměr nejdelšího dílu (největší soubor)
        info = await media_info(cfg.ffmpeg, max(videos, key=lambda v: v.stat().st_size))
        if info.get("video"):
            size = f"{info['video'][1]}x{info['video'][2]}"
    async with OVERLAY_LOCK:
        rendered: list[tuple[Path, Path]] = []           # (zdrojové video, overlay)
        failed = False
        chapters: list[dict] = []                        # kapitoly pro popis na YouTube (čas ve výsledném videu)
        thumb_moments: list[dict] = []                   # momenty pro miniaturu (čas ve výsledném videu)
        thumb_rate, thumb_coins = 0.005 * 22.35, 0     # Kč za coin (overlay pošle aktuální kurz), coinů ve videu
        thumb_span: tuple[float, float] | None = None    # úsek se záznamem (bez úvodu a závěrečné karty)
        thumb_top: list[dict] = []                       # top dárci vysílání + profilovky (karta TOP 3)
        thumb_muted: list[dict] = []                     # ztlumení diváci ze všech dílů (karta ZTLUMENO)
        thumb_views: list = []                           # kde je v overlayi obraz (miniatura ho posune na střed)
        thumb_canvas = None
        anim_bad: dict[str, dict] = {}                   # 22. 12.: animace darů, které nešly použít
        part_sync: dict[Path, dict] = {}                 # 14. 12.: úsek videa každého dílu (odkazy na webu)
        offset = 0.0
        for idx, video in enumerate(videos):
            out = cfg.out_dir / streamer / f"{video.stem}_overlay.mp4"
            extra = [*(["--stats", str(stats_file)] if stats_file else []),
                     *(["--intro"] if idx == 0 else []), *(["--outro"] if idx == len(videos) - 1 else [])]
            log.info("@%s: vyrábím video s dary a komentáři → %s (může trvat dlouho)", streamer, out.name)
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(script), str(video), "--events", str(events), "--out", str(out),
                    "--ffmpeg", cfg.ffmpeg, *(["--size", size] if size else []),
                    *(["--alltime", str(alltime_file)] if alltime_file else []), *extra, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                    creationflags=NO_WINDOW | BELOW_NORMAL)
                _, err = await proc.communicate()
                if proc.returncode != 0 or not out.exists():
                    failed = True
                    log.warning("@%s: overlay se nepovedl: %s", streamer, err.decode(errors="replace")[-500:])
                    notify(f"⚠️ <b>Video s overlayem se nepovedlo</b>\n@{tg_escape(streamer)} · "
                           f"<code>{tg_escape(video.name)}</code>\nPodrobnosti v logu sběrače.")
                    continue
                rendered.append((video, out))
                side = out.with_suffix(".chapters.json")
                if side.exists():
                    try:
                        for c in json.loads(side.read_text(encoding="utf-8")):
                            chapters.append({**c, "t": float(c["t"]) + offset})
                    except (OSError, ValueError, KeyError) as ex:
                        log.debug("kapitoly %s: %s", side.name, ex)
                    side.unlink(missing_ok=True)
                side = out.with_suffix(".anims.json")       # 22. 12.: animace darů, které nešly použít
                if side.exists():
                    try:
                        for p_ in json.loads(side.read_text(encoding="utf-8")):
                            anim_bad.setdefault(str(p_.get("gift_id")), p_)
                    except (OSError, ValueError, AttributeError) as ex:
                        log.debug("animace %s: %s", side.name, ex)
                    side.unlink(missing_ok=True)
                side = out.with_suffix(".sync.json")        # 14. 12.: čas vysílání → čas ve videu
                if side.exists():
                    try:
                        sy = json.loads(side.read_text(encoding="utf-8"))
                        base, ln = float(sy["base"]), float(sy["len"])
                        part_sync[out] = {"a": round(base, 3), "b": round(base + ln, 3), "o": round(offset, 3)}
                    except (OSError, ValueError, KeyError, TypeError) as ex:
                        log.debug("sync %s: %s", side.name, ex)
                    side.unlink(missing_ok=True)
                side = out.with_suffix(".thumbs.json")      # momenty pro miniaturu (thumbs.py)
                if side.exists():
                    try:
                        info = json.loads(side.read_text(encoding="utf-8"))
                        thumb_moments.extend({**m, "t": float(m["t"]) + offset} for m in info.get("moments") or [])
                        thumb_rate = float(info.get("czk_per_coin") or thumb_rate)
                        thumb_coins = max(thumb_coins, int(info.get("coins") or 0))
                        if info.get("span"):
                            s0, s1 = (float(x) + offset for x in info["span"])
                            thumb_span = (thumb_span[0] if thumb_span else s0, s1)
                        if info.get("top"):                 # dárci do konce dílu → platí poslední díl
                            thumb_top = []
                            for row in info["top"]:
                                img = None
                                if row.get("av"):
                                    try:
                                        from PIL import Image
                                        with Image.open(out.with_name(row["av"])) as im:
                                            img = im.convert("RGBA")
                                    except Exception as ex:
                                        log.debug("profilovka pro miniaturu: %s", ex)
                                thumb_top.append({"who": row.get("who"), "coins": int(row.get("coins") or 0),
                                                  "img": img})
                        for row in info.get("muted") or []:        # ztlumení – každý díl má své
                            img = None
                            if row.get("av"):
                                try:
                                    from PIL import Image
                                    with Image.open(out.with_name(row["av"])) as im:
                                        img = im.convert("RGBA")
                                except Exception as ex:
                                    log.debug("profilovka ztlumeného pro miniaturu: %s", ex)
                            thumb_muted.append({"who": row.get("who"), "text": row.get("text") or "",
                                                "t": float(row.get("t") or 0), "img": img})
                        thumb_views.extend([float(v[0]) + offset, float(v[1]) + offset, v[2]]
                                           for v in info.get("views") or [])
                        thumb_canvas = info.get("canvas") or thumb_canvas
                    except (OSError, ValueError, KeyError, TypeError) as ex:
                        log.debug("miniatury %s: %s", side.name, ex)
                    side.unlink(missing_ok=True)
                for pat in (f"{out.stem}.av*.png", f"{out.stem}.mu*.png"):   # profilovky pro karty (už v paměti)
                    for av in out.parent.glob(pat):
                        av.unlink(missing_ok=True)
                offset += await video_duration(cfg.ffmpeg, out) or 0.0
            except Exception as ex:
                failed = True
                log.warning("@%s: overlay %s selhal: %s", streamer, video.name, ex)
                notify(f"⚠️ <b>Video s overlayem se nepovedlo</b>\n@{tg_escape(streamer)} · "
                       f"<code>{tg_escape(video.name)}</code>\n{tg_escape(str(ex)[:300])}")
        if anim_bad:                                     # 22. 12.: ať se nový typ animace nezjistí až z videa
            rows = "\n".join(f"• {tg_escape(str(p_.get('gift') or '?'))} ({int(p_.get('unit') or 0)} coinů, "
                             f"id {tg_escape(str(p_.get('gift_id')))}, typ {p_.get('type')}) – {tg_escape(p_.get('why') or '')}"
                             for p_ in anim_bad.values())
            log.warning("@%s: animace darů nešly použít: %s", streamer, ", ".join(str(p_.get("gift")) for p_ in anim_bad.values()))
            notify(f"⚠️ <b>Dar bez animace TikToku</b>\n@{tg_escape(streamer)} · <code>{tg_escape(videos[0].stem)}</code>\n"
                   f"{rows}\nV renderu je místo animace oznámení uprostřed.")
        if combine and len(rendered) > 1 and not failed:  # všechny díly hotové → jedno video
            merged = await concat_videos(cfg.ffmpeg, [o for _, o in rendered],
                                         cfg.out_dir / streamer / f"{combine}_overlay.mp4", streamer)
            if merged:
                for _, o in rendered:
                    o.unlink(missing_ok=True)
                part_sync = {merged: [dict(x) for x in part_sync.values()]}
                rendered = [(cfg.out_dir / streamer / f"{combine}.mp4", merged)]
        done: list[Path] = []
        for video, out in rendered:
            try:
                if cfg.youtube_dir:
                    dest = await prepare_youtube(streamer, video, out, cfg, store, stream_id,
                                                 chapters if len(rendered) == 1 else None)
                    if dest:
                        done.append(dest)
                        segs = part_sync.get(out)
                        if segs:                         # samostatný díl začíná v čase 0
                            segs = segs if isinstance(segs, list) else [{**segs, "o": 0.0}]
                            try:
                                dest.with_suffix(".sync.json").write_text(json.dumps(
                                    {"stream_id": stream_id, "segments": segs}), encoding="utf-8")
                            except OSError as ex:
                                log.debug("sync %s: %s", dest.name, ex)
                        if len(rendered) == 1 and env_thumbs():
                            await youtube_thumbnails(streamer, dest, cfg, store, stream_id,
                                                     thumb_moments, thumb_rate, thumb_coins, thumb_span,
                                                     thumb_top, thumb_muted, thumb_views, thumb_canvas)
                    continue
                if cfg.share_dir:
                    dest = cfg.share_dir / streamer / out.name
                    await asyncio.to_thread(shutil.move, str(out), str(dest))
                    out = dest
                done.append(out)
                log.info("@%s: video s overlayem hotové: %s", streamer, out)
                notify(f"🎬 <b>Video s overlayem hotové</b>\n@{tg_escape(streamer)}\n"
                       f"📁 <code>{tg_escape(str(out))}</code>")
            except Exception as ex:
                log.warning("@%s: přesun overlaye %s selhal: %s", streamer, out.name, ex)
        if done and cfg.youtube_dir and env_shorts():    # krátké klipy na výšku z nejlepších momentů
            try:
                done.extend(await render_shorts(streamer, videos, events, cfg, stats_file, thumb_rate))
            except Exception as ex:
                log.warning("@%s: krátký klip (Shorts) se nepovedl: %s", streamer, ex)
        if cleanup and not failed:                       # díly už nejsou potřeba (jsou ve spojeném videu)
            for f in cleanup:
                f.unlink(missing_ok=True)
        elif cleanup:
            log.info("@%s: díly pro ruční overlay zůstávají v %s", streamer, cleanup[0].parent)
        return [] if failed else done


# --------------------------------------------------------------------------
# Příprava pro YouTube (YOUTUBE_PREP=1) – nahrává se ručně přes YouTube Studio
# (automatický upload přes API z neověřeného projektu by video natrvalo zamkl jako soukromé)
# --------------------------------------------------------------------------

def fmt_int(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ")


def fmt_duration(sec: float | None) -> str:
    if not sec:
        return "?"
    s = int(round(sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def fmt_duration_words(sec: float | None) -> str:
    """Délka slovy ('30 min 50 s') – YouTube v popisu mění každé 'mm:ss' na odkaz na čas ve videu, což tu nechceme."""
    if not sec:
        return "?"
    s = int(round(sec))
    return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{s // 60} min {s % 60:02d} s"


def yt_clean(text: str) -> str:
    """YouTube nepovolí v názvu ani popisu znaky < a >."""
    return str(text or "").replace("<", "‹").replace(">", "›")


async def video_duration(ffmpeg: str, video: Path) -> float | None:
    """Délka videa z výpisu `ffmpeg -i` (stačí ffmpeg, ffprobe není potřeba)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-i", str(video), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
        _, err = await proc.communicate()
        for line in err.decode(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("Duration:"):
                h, m, s = line.split(",")[0].split()[1].split(":")
                return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception as ex:
        log.debug("délka videa %s: %s", video.name, ex)
    return None


def video_meta(video_stem: str) -> tuple[datetime | None, int]:
    """Z názvu záznamu RRRR-MM-DD_HH-MM[_dilN] vytáhne začátek nahrávání a číslo dílu."""
    base, part = video_stem, 1
    if "_dil" in video_stem:
        base, _, n = video_stem.rpartition("_dil")
        part = int(n) if n.isdigit() else 1
    try:
        return datetime.strptime(base, "%Y-%m-%d_%H-%M"), part
    except ValueError:
        return None, part


def youtube_title(template: str, streamer: str, start: datetime | None, part: int) -> str:
    # 19. 12. (Jakub): datum bez mezer (12.12.2026); párování videí (YT_DATE) zvládne oba zápisy
    values = {"ucet": streamer, "datum": f"{start.day}.{start.month}.{start.year}" if start else "",
              "cas": start.strftime("%H:%M") if start else "", "dil": str(part)}
    try:
        title = template.format_map(values)
    except (KeyError, ValueError, IndexError) as ex:
        log.warning("YOUTUBE_TITLE má chybu (%s) – použit výchozí název", ex)
        title = DEFAULT_YT_TITLE.format_map(values)
    if part > 1 and "{dil}" not in template:
        title += f" (díl {part})"
    return yt_clean(" ".join(title.split()))[:100]


def fmt_ts(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


_CH_TITLE = re.compile(r"^@(?P<who>.+) je nový (?P<ttl>\S+)$")
_CH_GIFT = re.compile(r"^.+ x\d+ od @(?P<who>.+) \(.+\)$")


def _merge_chapter(a: dict, b: dict) -> dict | None:
    """Dar a nový titul (RICO/PONGO/CHARLEY) od stejného dárce do 15 s → „Dar xN od @X (N coinů) – nový TITUL“.
    Jinak None (menší kapitola ustoupí jako dřív)."""
    for t, g in ((a, b), (b, a)):
        mt, mg = _CH_TITLE.match(str(t.get("title", ""))), _CH_GIFT.match(str(g.get("title", "")))
        if mt and mg and mt["who"] == mg["who"] and " – nový " not in g["title"]:
            return {"t": min(float(a["t"]), float(b["t"])), "title": f"{g['title']} – nový {mt['ttl']}",
                    "prio": max(int(a.get("prio", 1)), int(b.get("prio", 1)))}
    return None


_CH_COINS = re.compile(r"\((\d[\d\s\u00a0\u202f]*) coin")


def _chapter_coins(c: dict) -> int:
    """Kolik coinů kapitola představuje (u darů; jinak 0) – z pole coins, u starších overlayů z názvu."""
    if c.get("coins"):
        return int(c["coins"])
    m = _CH_COINS.search(str(c.get("title", "")))
    return int(re.sub(r"\D", "", m[1])) if m else 0


def _is_duel(c: dict) -> bool:
    return c.get("kind") == "duel" or str(c.get("title", "")).startswith("Duel")


def youtube_chapters(chapters: list[dict], duration: float | None) -> list[str]:
    """Kapitoly pro popis videa podle pravidel YouTube: první 0:00, aspoň 3, každá aspoň 10 s dlouhá.
    Z kandidátů bere nejvýš 25: závěr, rekord, nové tituly a dary (větší napřed), duely jen do zbylých míst."""
    end = duration or float("inf")
    # 9. 12. (Jakub): nejdřív závěr, rekord, tituly a VŠECHNY dary (větší napřed), duely až do zbylých míst.
    # Dřív měly duely přednost a při stejné důležitosti rozhodovalo pořadí → Corgi za 299 coinů v 1:39:00 vypadl.
    cand = sorted((c for c in chapters if 10 <= float(c.get("t", 0)) <= end - 10),
                  key=lambda c: (_is_duel(c), -int(c.get("prio", 1)), -_chapter_coins(c)))
    picked: list[dict] = []
    for c in cand:                                       # důležitější napřed; menší ustoupí, když je moc blízko
        if len(picked) >= 24:
            break
        near = [p for p in picked if abs(float(c["t"]) - float(p["t"])) < 15]
        if not near:
            picked.append(dict(c))
            continue
        merged = _merge_chapter(near[0], c)               # 6. 12.: dar a nový titul téhož dárce → jedna kapitola
        if merged:
            near[0].update(merged)
    picked.sort(key=lambda c: float(c["t"]))
    if len(picked) < 2:
        return []
    return ["0:00 Začátek vysílání"] + [f"{fmt_ts(float(c['t']))} {yt_clean(c['title'])[:90]}" for c in picked]


def youtube_description(streamer: str, start: datetime | None, part: int, duration: float | None,
                        top: list[dict], totals: dict, link: str, chapters: list[str] | None = None) -> str:
    when = f" z {start.day}.{start.month}.{start.year} v {start.hour} h {start.minute:02d} min" if start else ""   # ne 'HH:MM' – YouTube by z toho udělal odkaz na čas
    lines = [f"Záznam TikTok LIVE @{streamer}{when}" + (f", díl {part}" if part > 1 else "")
             + (f" (délka {fmt_duration_words(duration)})." if duration else ".")]
    if top:
        lines += ["", "🏆 Top dárci vysílání:"]
        for i, r in enumerate(top, 1):
            nick, handle = (r.get("nickname") or "").strip(), r.get("unique_id") or r.get("user_id") or "?"
            who = f"{nick} (@{handle})" if nick and nick != handle else f"@{handle}"
            lines.append(f"{r.get('rank') or i}. {who} – {fmt_int(r.get('diamonds'))} {coins_word(r.get('diamonds'))}")
        if totals.get("diamonds"):
            lines += ["", f"Celkem {fmt_int(totals['diamonds'])} {coins_word(totals['diamonds'])} od {fmt_int(totals.get('donors'))} dárců."]
    if chapters:
        lines += ["", "Kapitoly:", *chapters]
    if link:
        lines += ["", f"Celý žebříček dárců: {link}"]
    if yt_hashtags():
        lines += ["", yt_hashtags()]
    return yt_clean("\n".join(lines))[:4900]


async def prepare_youtube(streamer: str, source: Path, rendered: Path, cfg: RecordConfig,
                          store: "Store | None", stream_id: int | None,
                          chapters: list[dict] | None = None) -> Path | None:
    """Přesune hotové video s overlayem do YOUTUBE_DIR, uloží vedle něj .txt s názvem a popisem
    a pošle upozornění na Telegram. Když něco selže, video zůstane, kde bylo (nic se neztratí)."""
    start, part = video_meta(source.stem)
    duration = await video_duration(cfg.ffmpeg, rendered)
    size = f"{rendered.stat().st_size / 1e9:.2f} GB".replace(".", ",")
    top, totals = [], {}
    if store is not None and stream_id is not None:
        try:
            top, totals = await store.stream_top(streamer, stream_id)
        except Exception as ex:
            log.warning("@%s: top dárce pro popis videa se nepodařilo načíst: %s", streamer, ex)
    title = youtube_title(cfg.youtube_title, streamer, start, part)
    desc = youtube_description(streamer, start, part, duration, top, totals, cfg.youtube_link,
                               youtube_chapters(chapters or [], duration))
    try:
        cfg.youtube_dir.mkdir(parents=True, exist_ok=True)
        dest = cfg.youtube_dir / f"{streamer}_{rendered.name}"
        info = dest.with_suffix(".txt")
        # .txt napřed – sync klient ho nahraje dřív než video, takže je u videa hned po jeho objevení
        info.write_text(f"NÁZEV:\n{title}\n\nPOPIS:\n{desc}\n\n---\nSoubor: {dest.name}\n"
                        f"Délka: {fmt_duration(duration)} · {size}\n", encoding="utf-8-sig")
        await asyncio.to_thread(shutil.move, str(rendered), str(dest))
    except Exception as ex:
        log.warning("@%s: přesun videa do složky pro YouTube selhal (%s) – zůstává %s", streamer, ex, rendered)
        notify(f"⚠️ <b>Video je hotové, ale přesun do složky pro YouTube selhal</b>\n"
                     f"📁 <code>{tg_escape(str(rendered))}</code>\n{tg_escape(str(ex)[:300])}")
        return None
    log.info("@%s: video připravené k nahrání na YouTube: %s", streamer, dest)
    if YT_AUTO:
        return dest
    when = f" · {start.day}. {start.month}. {start.year} {start:%H:%M}" if start else ""
    notify(f"🎬 <b>Nové video k nahrání na YouTube</b>\n@{tg_escape(streamer)}{when}"
                 f"{' · díl ' + str(part) if part > 1 else ''} · {fmt_duration(duration)} · {size}\n"
                 f"📁 <code>{tg_escape(str(dest))}</code>\n\nNázev (klepnutím zkopíruješ):\n"
                 f"<code>{tg_escape(title)}</code>",
           f"Popis:\n<pre>{tg_escape(desc[:3500])}</pre>")
    return dest


def env_thumbs() -> bool:
    """YOUTUBE_THUMBS=0 vypne kandidáty na miniaturu (jinak se s YOUTUBE_PREP vyrábí automaticky)."""
    return (os.getenv("YOUTUBE_THUMBS") or "1").strip().lower() not in ("0", "off", "no", "ne", "false")


async def youtube_thumbnails(streamer: str, video: Path, cfg: RecordConfig, store: "Store | None",
                             stream_id: int | None, moments: list[dict], rate: float, coins: int,
                             span: tuple[float, float] | None = None, top: list[dict] | None = None,
                             muted: list[dict] | None = None, views: list | None = None,
                             canvas: list | None = None) -> list[Path]:
    """3. 12.: 4 kandidáti na miniaturu (snímky z nejlepších momentů + částka vysílání v Kč) do <sdílená>/_miniatury
    a na Telegram jako album. Částka = součet vysílání z databáze (jako na webu), jinak součet z overlaye.
    Selhání nevadí – video je hotové i bez miniatur."""
    import thumbs
    try:
        if store is not None and stream_id is not None:
            try:
                _, totals = await store.stream_top(streamer, stream_id, 1)
                coins = int(totals.get("diamonds") or 0) or coins
            except Exception as ex:
                log.debug("@%s: součet vysílání pro miniaturu: %s", streamer, ex)
        if coins <= 0:
            log.info("@%s: miniatura bez částky se nedělá (vysílání bez darů)", streamer)
            return []
        amount = thumbs.kc_text(coins, rate)
        folder = (cfg.share_dir or video.parent.parent) / "_miniatury"
        duration = await video_duration(cfg.ffmpeg, video)
        cards = [{"who": r["who"], "czk": round(r["coins"] * rate), "img": r.get("img")}
                 for r in (top or []) if r.get("coins")][:3]
        files = await asyncio.to_thread(thumbs.make, cfg.ffmpeg, video, moments, amount, folder, duration,
                                        span=span, top=cards, muted=muted, views=views, canvas=canvas)
    except Exception as ex:
        log.warning("@%s: kandidáty na miniaturu se nepodařilo vyrobit: %s", streamer, ex)
        return []
    if not files:
        log.warning("@%s: z videa se nepodařilo vytáhnout žádný snímek na miniaturu", streamer)
        return []
    log.info("@%s: kandidáti na miniaturu (%s): %s", streamer, amount, ", ".join(f.name for f in files))
    notify_photos([(f.name, f.read_bytes()) for f in files],
                  f"🖼 <b>Kandidáti na miniaturu</b> · {tg_escape(amount)}\n"
                  f"📁 <code>{tg_escape(str(folder))}</code>",
                  meta={"video": video.name, "files": [f.name for f in files]})
    return files


def env_flag(name: str, default: str = "1") -> bool:
    return (os.getenv(name) or default).strip().lower() not in ("0", "off", "no", "ne", "false")


def env_shorts() -> bool:
    """YOUTUBE_SHORTS=0 vypne krátký klip na výšku (jinak se s YOUTUBE_PREP vyrábí automaticky)."""
    return (os.getenv("YOUTUBE_SHORTS") or "1").strip().lower() not in ("0", "off", "no", "ne", "false")


def env_int(name: str, default: int, low: int = 0) -> int:
    try:
        return max(low, int((os.getenv(name) or str(default)).strip()))
    except ValueError:
        return default


def env_shorts_max() -> int:
    """YOUTUBE_SHORTS_MAX = pojistka – nejvíc klipů z jednoho vysílání (výchozí 20)."""
    return env_int("YOUTUBE_SHORTS_MAX", 20, 1)


def gift_value(e: dict) -> int:
    return int(e.get("unit") or 0) * max(int(e.get("count") or 1), 1)


def best_gifts(events: list[dict], streamer: str, limit: int | None = None) -> list[dict]:
    """Dary vysílání pro Shorts (události daru) v časovém pořadí (6. 12., Jakub):
    1) každý dar za aspoň YOUTUBE_SHORTS_COINS coinů (výchozí 500);
    2) když jich je míň než YOUTUBE_SHORTS_MIN (výchozí 3), doplní se další největší dary (≥ BIG_GIFT).
    Dar do 30 s od už vybraného je v jeho klipu (nový se nedělá). Nejvýš `limit` (YOUTUBE_SHORTS_MAX).
    Duely se už nevybírají (nejtěsnější duel zrušen 6. 12.)."""
    import overlay
    limit = env_shorts_max() if limit is None else limit
    every = env_int("YOUTUBE_SHORTS_COINS", 500, 1)
    fill = env_int("YOUTUBE_SHORTS_MIN", 3)
    gifts = [e for e in events if e.get("type") == "gift" and not e.get("streak")]
    gifts.sort(key=lambda e: (-gift_value(e), e.get("t") or 0))
    picked: list[dict] = []
    for g in gifts:
        total = gift_value(g)
        if len(picked) >= limit or total < overlay.BIG_GIFT or (total < every and len(picked) >= fill):
            break
        if any(abs(g["t"] - p["t"]) < 30 for p in picked):
            continue
        picked.append(g)
    picked.sort(key=lambda g: g["t"])
    return picked


def best_moments(events: list[dict], streamer: str, limit: int | None = None) -> list[tuple[float, float, str]]:
    """Momenty pro Shorts: [(začátek epoch, konec epoch, popisek ve videu)] – klip = 12 s před a 16 s po daru."""
    import overlay
    return [(g["t"] - 12, g["t"] + 16,
             f"{overlay.name_of(g)}: {overlay.clean(g.get('gift'), 20) or 'dar'} x{g.get('count') or 1}!")
            for g in best_gifts(events, streamer, limit)]


def channel_name(template: str, streamer: str) -> str:
    """Jméno do názvu Shortu z šablony YOUTUBE_TITLE („Shopaholic Adel – TikTok LIVE {datum}“ → Shopaholic Adel)."""
    head = re.split(r"\s[–—-]\s|\{|\|", template or "", maxsplit=1)[0].strip()
    return head or f"@{streamer}"


def short_meta(g: dict, czk_per_coin: float) -> dict:
    """14. 12.: údaje o daru ve Shortu (pro název a týdenní kompilaci) – uloží se vedle klipu jako .json."""
    import overlay
    coins = gift_value(g)
    return {"t": g.get("t"), "uid": str(g.get("uid") or ""), "user": g.get("user") or "",
            "who": overlay.name_of(g), "gift": overlay.clean(g.get("gift"), 30) or "dar",
            "gift_id": str(g.get("gift_id") or ""), "count": max(int(g.get("count") or 1), 1),
            "coins": coins, "kc": round(coins * czk_per_coin)}


def short_title(meta: dict, channel: str) -> str:
    """14. 12. (Jakub): název Shortu = kdo, co a za kolik – „Pepa poslal(a) Lion za 3 350 Kč 😱 | Shopaholic Adel #shorts“."""
    import overlay
    who = overlay.clean(meta.get("who"), 28) or "Někdo"
    gift = meta.get("gift") or "dar"
    if int(meta.get("count") or 1) > 1:
        gift += f" ×{meta['count']}"
    kc = f"{fmt_int(meta['kc'])} Kč" if meta.get("kc") else f"{fmt_int(meta.get('coins'))} coinů"
    tail = f" | {channel} #shorts"
    head = f"{who} poslal(a) {gift} za {kc} 😱"
    return yt_clean(head[:100 - len(tail)] + tail)


async def render_shorts(streamer: str, videos: list[Path], events: Path, cfg: RecordConfig,
                        stats_file: Path | None = None, czk_per_coin: float = 0.005 * 22.35) -> list[Path]:
    """Krátké klipy na výšku z nejlepších momentů (viz best_gifts) → složka pro YouTube."""
    import overlay
    evs = overlay.load_events(events)
    gifts = best_gifts(evs, streamer)
    if not gifts:
        log.info("@%s: Shorts – žádný velký dar, klip se nevyrábí", streamer)
        return []
    res: list[Path] = []
    for n, g in enumerate(gifts, 1):
        moment = (g["t"] - 12, g["t"] + 16,
                  f"{overlay.name_of(g)}: {overlay.clean(g.get('gift'), 20) or 'dar'} x{g.get('count') or 1}!")
        try:
            dest = await render_short(streamer, videos, events, cfg, stats_file, moment, n, evs,
                                      short_meta(g, czk_per_coin))
        except Exception as ex:
            log.warning("@%s: krátký klip %s se nepovedl: %s", streamer, n, ex)
            continue
        if dest:
            res.append(dest)
    return res


async def render_short(streamer: str, videos: list[Path], events: Path, cfg: RecordConfig,
                       stats_file: Path | None, moment: tuple[float, float, str], n: int, evs: list[dict],
                       meta: dict | None = None) -> Path | None:
    """Jeden krátký klip na výšku (1080×1920) → složka pro YouTube + .txt + zpráva na Telegram."""
    import overlay
    ws, we, title = moment
    for video in videos:                                 # díl, ve kterém moment je
        try:
            t0 = overlay.part_start(evs, video)
        except SystemExit:
            continue
        dur = await video_duration(cfg.ffmpeg, video) or 0.0
        if t0 <= ws < t0 + dur or (videos[-1] == video and t0 <= ws):
            start = max(ws - t0, 0.0)
            length = max(min(we - t0, dur) - start, 0.0) if dur else we - ws
            break
    else:
        return None
    if length < 8:
        return None
    out = cfg.out_dir / streamer / f"{video.stem}_short{'' if n == 1 else n}.mp4"
    script = Path(__file__).resolve().with_name("overlay.py")
    log.info("@%s: vyrábím krátký klip (Shorts) – %s, %.0f s", streamer, title, length)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(script), str(video), "--events", str(events), "--out", str(out), "--ffmpeg", cfg.ffmpeg,
        "--short", "--start", f"{start:.2f}", "--duration", f"{length:.2f}", "--short-title", title,
        *(["--stats", str(stats_file)] if stats_file else []),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        creationflags=NO_WINDOW | BELOW_NORMAL)
    _, err = await proc.communicate()
    if proc.returncode != 0 or not out.exists():
        log.warning("@%s: krátký klip se nepovedl: %s", streamer, err.decode(errors="replace")[-400:])
        return None
    side = out.with_suffix(".thumbs.json")               # 14. 12.: kdy je v klipu animace daru (miniatura kompilace)
    if side.exists():
        try:
            if meta is not None:
                meta["thumb_t"] = round(float(json.loads(side.read_text(encoding="utf-8"))["t"]), 2)
        except (OSError, ValueError, KeyError, TypeError) as ex:
            log.debug("thumbs %s: %s", side.name, ex)
        side.unlink(missing_ok=True)
    start_dt, _ = video_meta(video.stem)
    when = f" {start_dt.day}.{start_dt.month}.{start_dt.year}" if start_dt else ""
    if meta:
        yt_title = short_title(meta, channel_name(cfg.youtube_title, streamer))
    else:
        yt_title = yt_clean(f"{title} · @{streamer}{when} #shorts")[:100]
    desc = yt_clean(f"Moment z TikTok LIVE @{streamer}{when}." + (f"\nCelý žebříček dárců: {cfg.youtube_link}"
                                                                   if cfg.youtube_link else "") + "\n\n" + yt_hashtags(short=True))
    try:
        cfg.youtube_dir.mkdir(parents=True, exist_ok=True)
        dest = cfg.youtube_dir / f"{streamer}_{out.name}"
        if meta:                                         # 14. 12.: údaje pro týdenní kompilaci (weekly.py)
            dest.with_suffix(".json").write_text(json.dumps(
                {**meta, "streamer": streamer, "stream_start": start_dt.isoformat() if start_dt else None,
                 "clip_lead": round(ws + 12 - t0 - start, 2), "length": round(length, 2)}, ensure_ascii=False), encoding="utf-8")
        dest.with_suffix(".txt").write_text(f"NÁZEV:\n{yt_title}\n\nPOPIS:\n{desc}\n\n---\nSoubor: {dest.name}\n"
                                            f"Délka: {fmt_duration(length)} · klip na výšku (YouTube Shorts)\n",
                                            encoding="utf-8-sig")
        await asyncio.to_thread(shutil.move, str(out), str(dest))
    except Exception as ex:
        log.warning("@%s: přesun krátkého klipu selhal: %s", streamer, ex)
        return None
    if meta and env_flag("YOUTUBE_SHORTS_CLEAN") and cfg.share_dir:   # 14. 12.: bez popisku pro kompilaci
        clean = cfg.out_dir / streamer / f"{video.stem}_short{'' if n == 1 else n}_cisty.mp4"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(script), str(video), "--events", str(events), "--out", str(clean), "--ffmpeg",
            cfg.ffmpeg, "--short", "--no-caption", "--start", f"{start:.2f}", "--duration", f"{length:.2f}",
            *(["--stats", str(stats_file)] if stats_file else []),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            creationflags=NO_WINDOW | BELOW_NORMAL)
        _, err = await proc.communicate()
        clean.with_suffix(".thumbs.json").unlink(missing_ok=True)
        if proc.returncode == 0 and clean.exists():
            try:
                folder = cfg.share_dir / "_kompilace" / "klipy"
                folder.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.move, str(clean), str(folder / dest.name))
            except Exception as ex:
                log.warning("@%s: klip bez popisku pro kompilaci se nepřesunul: %s", streamer, ex)
        else:
            log.warning("@%s: klip bez popisku pro kompilaci se nepovedl (kompilace použije Short s popiskem): %s",
                        streamer, err.decode(errors="replace")[-300:])
    if not YT_AUTO:
        notify(f"📱 <b>Krátký klip na YouTube Shorts</b>\n@{tg_escape(streamer)} · {tg_escape(title)} · "
               f"{fmt_duration(length)}\n📁 <code>{tg_escape(str(dest))}</code>\n\nNázev:\n<code>{tg_escape(yt_title)}</code>")
    log.info("@%s: krátký klip připravený: %s", streamer, dest)
    return dest


# --------------------------------------------------------------------------
# Telegram – upozornění (volitelné, TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID)
# --------------------------------------------------------------------------

TELEGRAM_API = "https://api.telegram.org"


def tg_escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token, self.chat_id = token, chat_id

    @classmethod
    def from_env(cls) -> "Telegram | None":
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if token and not chat:
            log.warning("TELEGRAM_BOT_TOKEN je vyplněný, ale chybí TELEGRAM_CHAT_ID – zjistíš ho: "
                        "python tracker.py --telegram-test")
        return cls(token, chat) if token and chat else None

    async def send(self, html: str, retries: int = 3, markup: dict | None = None) -> bool:
        """Pošle zprávu (HTML). Při výpadku sítě to zkusí znovu (po 10 s, 1 min, 5 min); selhání nevadí."""
        delays = [10, 60, 300]
        for attempt in range(retries + 1):
            try:
                async with httpx.AsyncClient(timeout=20) as http:
                    r = await http.post(f"{TELEGRAM_API}/bot{self.token}/sendMessage",
                                        json={"chat_id": self.chat_id, "text": html, "parse_mode": "HTML",
                                              "disable_web_page_preview": True,
                                              **({"reply_markup": markup} if markup else {})})
                if r.status_code == 200:
                    return True
                err = f"HTTP {r.status_code}: {r.text[:200]}"
                if r.status_code in (400, 401, 403, 404):   # špatný token / chat / text – opakování nepomůže
                    log.warning("Telegram zprávu odmítl (%s)", err)
                    return False
            except Exception as ex:
                err = f"{type(ex).__name__}: {ex}"
            if attempt < retries:
                await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
        log.warning("Zprávu na Telegram se nepodařilo poslat: %s", err)
        return False

    async def send_photos(self, photos: list[tuple[str, bytes]], caption: str = "", retries: int = 3) -> bool:
        """Pošle 2–10 fotek jako album (sendMediaGroup), jednu fotku přes sendPhoto; popisek (HTML) u první."""
        photos = photos[:10]
        if not photos:
            return False
        delays = [10, 60, 300]
        err = ""
        for attempt in range(retries + 1):
            try:
                files = {f"p{i}": (name, data, "image/jpeg") for i, (name, data) in enumerate(photos)}
                async with httpx.AsyncClient(timeout=60) as http:
                    if len(photos) == 1:
                        r = await http.post(f"{TELEGRAM_API}/bot{self.token}/sendPhoto",
                                            data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML"},
                                            files={"photo": files["p0"]})
                    else:
                        media = [{"type": "photo", "media": f"attach://p{i}",
                                  **({"caption": caption, "parse_mode": "HTML"} if i == 0 and caption else {})}
                                 for i in range(len(photos))]
                        r = await http.post(f"{TELEGRAM_API}/bot{self.token}/sendMediaGroup",
                                            data={"chat_id": self.chat_id, "media": json.dumps(media)}, files=files)
                if r.status_code == 200:
                    return True
                err = f"HTTP {r.status_code}: {r.text[:200]}"
                if r.status_code in (400, 401, 403, 404):
                    log.warning("Telegram fotky odmítl (%s)", err)
                    return False
            except Exception as ex:
                err = f"{type(ex).__name__}: {ex}"
            if attempt < retries:
                await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
        log.warning("Fotky na Telegram se nepodařilo poslat: %s", err)
        return False


TELEGRAM: Telegram | None = None


def notify(*messages: str) -> None:
    """Pošle zprávy na Telegram na pozadí (v daném pořadí) – nečeká se na ně, takže opakované pokusy
    při výpadku sítě nezdržují další práci (např. výrobu dalšího videa)."""
    if TELEGRAM is None or not messages:
        return

    async def _send() -> None:
        for m in messages:
            await TELEGRAM.send(m)

    task = asyncio.create_task(_send())
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)


def notify_photos(photos: list[tuple[str, bytes]], caption: str = "", meta: dict | None = None) -> None:
    """Album fotek na Telegram na pozadí (jako notify). render_job.py ho přesměruje, ať jde až po nahrání na Drive."""
    if TELEGRAM is None or not photos:
        return
    task = asyncio.create_task(TELEGRAM.send_photos(photos, caption))
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)



# --------------------------------------------------------------------------
# Týdenní souhrn návštěvnosti webu -> Telegram (jen se secret klíčem a zapnutým Telegramem)
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Archiv záznamů: videa z YouTube kanálu → vysílání (YOUTUBE_CHANNEL_ID; veřejný RSS, bez API klíče)
# --------------------------------------------------------------------------

YT_FEED = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
YT_EVERY = 1800                       # s; jak často kontrolovat kanál
YT_DATE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
YT_TIME = re.compile(r"(?<![\d.])(\d{1,2}):(\d{2})(?!\d)")
YT_PART = re.compile(r"(?:díl|část)\s*(\d+)|(\d+)\.\s*(?:díl|část)|"
                     r"(první|druh[áý]|třetí|čtvrt[áý]|pát[áý])\s+(?:díl|část)", re.I)
YT_PART_WORDS = {"první": 1, "druhá": 2, "druhý": 2, "třetí": 3, "čtvrtá": 4, "čtvrtý": 4, "pátá": 5, "pátý": 5}


def yt_part(title: str) -> int:
    """Díl záznamu z názvu videa: „díl 2“, „2. část“, „DRUHÁ ČÁST“ (1. 12.: druhé video vysílání bylo díl 1)."""
    m = YT_PART.search(title or "")
    if not m:
        return 1
    if m.group(1) or m.group(2):
        return int(m.group(1) or m.group(2))
    return YT_PART_WORDS.get(m.group(3).lower(), 1)


def yt_parse(xml_text: str) -> list[dict]:
    """Položky RSS kanálu: id videa, název, datum zveřejnění."""
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    out = []
    for e in ET.fromstring(xml_text).findall("a:entry", ns):
        vid, title = e.findtext("yt:videoId", "", ns), e.findtext("a:title", "", ns)
        if vid:
            out.append({"id": vid, "title": title, "published": e.findtext("a:published", "", ns)})
    return out


def yt_match(videos: list[dict], streams: list[dict]) -> list[tuple[dict, int, int]]:
    """Spáruje videa s vysíláním podle data (a času, je-li v názvu) – název z YOUTUBE_TITLE: {datum} [{cas}] [díl N].
    Víc vysílání v jeden den bez času v názvu nejde spárovat jednoznačně → přeskočí se."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Prague")
    by_day: dict[date, list[tuple[datetime, int]]] = {}
    for st in streams:
        start = datetime.fromisoformat(str(st["started_at"]).replace("Z", "+00:00")).astimezone(tz)
        by_day.setdefault(start.date(), []).append((start, int(st["id"])))
    out = []
    for v in videos:
        if "#shorts" in (v["title"] or "").lower():       # krátké klipy z vysílání nejsou záznam vysílání
            continue
        m = YT_DATE.search(v["title"] or "")
        if not m:
            continue
        try:
            day = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue
        cands = by_day.get(day, [])
        if not cands:                                     # těsně kolem půlnoci: vedlejší den, je-li jediný
            near = by_day.get(day - timedelta(days=1), []) + by_day.get(day + timedelta(days=1), [])
            cands = near if len(near) == 1 else []
        tm = YT_TIME.search((v["title"] or "")[m.end():])
        part = yt_part(v["title"] or "")
        if tm and cands:
            want = datetime.combine(day, dtime(int(tm.group(1)) % 24, int(tm.group(2)) % 60), tz)
            start, sid = min(cands, key=lambda c: abs((c[0] - want).total_seconds()))
            if abs((start - want).total_seconds()) <= 3 * 3600:
                out.append((v, sid, part))
        elif len(cands) == 1:
            out.append((v, cands[0][1], part))
    return out


async def video_sync_from_drive(store: "Store", vid: str) -> None:
    """14. 12.: k videu spárovanému s vysíláním načte z Drivu _youtube/<id>.sync.json (render_job) a zapíše ho
    do databáze → web u darů ukáže ▶️ odkaz přímo na okamžik ve videu. Starší videa soubor nemají (nevadí)."""
    if store.token or not (os.getenv("RECORD_UPLOAD") or "").strip():
        return
    import youtube_api
    try:
        data = json.loads(await asyncio.to_thread(drive_cat, youtube_api.sync_map_name(vid)))
        segs = [{"a": float(x["a"]), "b": float(x["b"]), "o": float(x["o"])} for x in data.get("segments") or []]
    except Exception as ex:
        log.debug("Archiv záznamů: %s bez časování pro web (%s)", vid, str(ex)[:120])
        return
    if segs:
        try:
            await store._req("POST", "/rpc/set_video_sync", json={"p_video_id": vid, "p_segments": segs})
            log.info("Archiv záznamů: video %s – časování darů pro web uloženo", vid)
        except Exception as ex:
            log.warning("Archiv záznamů: časování %s se nepodařilo uložit (spuštěný supabase/video_sync.sql?): %s",
                        vid, ex)


async def youtube_sync(store: "Store", streamer: str) -> None:
    channel = (os.getenv("YOUTUBE_CHANNEL_ID") or "").strip()
    if not channel:
        return
    log.info("Archiv záznamů: hlídám YouTube kanál %s (videa → vysílání @%s)", channel, streamer)
    done: dict[str, int] = {}                     # video → vysílání (už zapsané v tomto běhu)
    warned: set[str] = set()
    while True:
        try:
            async with httpx.AsyncClient(timeout=20, headers={"User-Agent": BROWSER_UA}) as http:
                r = await http.get(YT_FEED.format(channel))
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            videos = yt_parse(r.text)
            streams = await store.public_rpc("list_streams", p_streamer=streamer) or []
            matched = yt_match(videos, streams)
            for v, sid, part in matched:
                if done.get(v["id"]) == sid:
                    continue
                await store.set_stream_video(v["id"], sid, part, v["title"], v["published"] or now_iso())
                done[v["id"]] = sid
                await video_sync_from_drive(store, v["id"])
                log.info("Archiv záznamů: video „%s“ → vysílání %s", v["title"], sid)
            for v in videos:
                if v["id"] not in done and v["id"] not in warned and YT_DATE.search(v["title"] or ""):
                    warned.add(v["id"])
                    log.info("Archiv záznamů: video „%s“ nejde spárovat s vysíláním (víc vysílání ten den? "
                             "přidej {cas} do YOUTUBE_TITLE)", v["title"])
        except Exception as ex:
            log.warning("Archiv záznamů: kanál se nepodařilo načíst: %s", ex)
        await asyncio.sleep(YT_EVERY)


# --------------------------------------------------------------------------
# Obrázek pro náhled odkazu (WhatsApp, Messenger…): top 3 → Supabase Storage og/<účet>.png (jen se secret klíčem)
# --------------------------------------------------------------------------

OG_EVERY = 900                         # s; jak často zkontrolovat, jestli se top 3 změnila
OG_SIZE = (1200, 630)


def og_clean(text: str | None, limit: int = 22) -> str:
    """Přezdívky s emoji / ozdobnými znaky → jen znaky, které font umí."""
    import unicodedata
    s = unicodedata.normalize("NFKC", text or "")
    s = "".join(ch for ch in s if ord(ch) <= 0xFFFF and unicodedata.category(ch) not in ("So", "Cs", "Co", "Cn", "Cf", "Mn"))
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def og_font(size: int, bold: bool = True):
    from PIL import ImageFont
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf"]
    for d in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation", "C:/Windows/Fonts"):
        for n in names + (["arialbd.ttf"] if bold else ["arial.ttf"]):
            path = Path(d) / n
            if path.exists():
                return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


def render_og(top: list[dict], totals: dict, avatars: dict[str, bytes]) -> bytes:
    """PNG 1200×630: nadpis, top 3 ve „věncích“ (zlatá / stříbrná / bronzová), součet coinů."""
    import io
    from PIL import Image, ImageDraw, ImageFilter
    W, H = OG_SIZE
    img = Image.new("RGB", (W, H), (15, 17, 21))
    glow = Image.new("RGB", (W, H), (15, 17, 21))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-260, -300, 520, 380), fill=(120, 22, 48))
    gd.ellipse((760, 330, 1500, 980), fill=(14, 96, 98))
    img = Image.blend(img, glow.filter(ImageFilter.GaussianBlur(120)), 0.9)
    d = ImageDraw.Draw(img)
    # nadpis s přechodem růžová → tyrkysová
    f_title = og_font(84)
    title = "GALERIE HANBY"
    tw = d.textlength(title, font=f_title)
    mask = Image.new("L", (W, 110), 0)
    ImageDraw.Draw(mask).text(((W - tw) / 2, 0), title, font=f_title, fill=255)
    grad = Image.new("RGB", (W, 110))
    gpx = ImageDraw.Draw(grad)
    x0, x1 = (W - tw) / 2, (W + tw) / 2
    for x in range(W):
        t = min(1, max(0, (x - x0) / max(1, x1 - x0)))
        c = (int(254 + (37 - 254) * t), int(44 + (244 - 44) * t), int(85 + (238 - 85) * t))
        gpx.line([(x, 0), (x, 110)], fill=c)
    img.paste(grad, (0, 40), mask)
    f_sub = og_font(34)
    sub = "Shopaholic Adel · žebříček dárců"
    d.text(((W - d.textlength(sub, font=f_sub)) / 2, 138), sub, font=f_sub, fill=(232, 234, 237))
    medals = {1: ((255, 213, 74), (200, 146, 12), "RICO"), 2: ((222, 228, 236), (140, 150, 162), "PONGO"),
              3: ((233, 165, 108), (156, 90, 38), "CHARLEY")}
    slots = {2: (230, 300, 150), 1: (600, 270, 180), 3: (970, 300, 150)}   # střed x, y avataru, průměr
    f_ttl, f_name, f_coin, f_num = og_font(26), og_font(30), og_font(36), og_font(30)
    for r in top[:3]:
        rank = int(r["rank"])
        cx, cy, dia = slots[rank]
        light, dark, ttl = medals[rank]
        rad = dia // 2
        d.ellipse((cx - rad - 12, cy - 12, cx + rad + 12, cy + dia + 12), fill=dark)
        d.ellipse((cx - rad - 7, cy - 7, cx + rad + 7, cy + dia + 7), fill=light)
        av = None
        raw = avatars.get(str(r["user_id"]))
        if raw:
            try:
                av = Image.open(io.BytesIO(raw)).convert("RGB").resize((dia, dia))
            except Exception:
                av = None
        if av is None:                               # bez fotky: písmeno na barevném kruhu
            av = Image.new("RGB", (dia, dia), (58, 63, 75))
            ini = (og_clean(r.get("unique_id") or r.get("nickname") or "?", 30)[:1] or "?").upper()
            fi = og_font(int(dia * .45))
            ImageDraw.Draw(av).text(((dia - fi.getlength(ini)) / 2, dia * .22), ini, font=fi, fill=(220, 224, 230))
        m = Image.new("L", (dia, dia), 0)
        ImageDraw.Draw(m).ellipse((0, 0, dia - 1, dia - 1), fill=255)
        img.paste(av, (cx - rad, cy), m)
        d.text((cx - d.textlength(ttl, font=f_ttl) / 2, cy - 48), ttl, font=f_ttl, fill=light,
               stroke_width=3, stroke_fill=(15, 17, 21))
        nb = 23
        d.ellipse((cx - nb, cy + dia - nb + 4, cx + nb, cy + dia + nb + 4), fill=light, outline=(15, 17, 21), width=3)
        num = f"{rank}."
        d.text((cx - d.textlength(num, font=f_num) / 2, cy + dia - 13), num, font=f_num, fill=(21, 22, 28))
        name = "@" + og_clean(r.get("unique_id") or r.get("user_id"), 18)
        d.text((cx - d.textlength(name, font=f_name) / 2, cy + dia + 38), name, font=f_name, fill=(255, 255, 255))
        coins = f"{int(r.get('diamonds') or 0):,}".replace(",", " ") + " " + coins_word(r.get("diamonds"))
        d.text((cx - d.textlength(coins, font=f_coin) / 2, cy + dia + 78), coins, font=f_coin, fill=light)
    f_foot = og_font(26, bold=False)
    foot = f"Celkem {int(totals.get('diamonds') or 0):,} {coins_word(totals.get('diamonds'))} od {int(totals.get('donors') or 0):,} dárců · galeriehanby.netlify.app".replace(",", " ")
    d.text(((W - d.textlength(foot, font=f_foot)) / 2, H - 52), foot, font=f_foot, fill=(170, 176, 186))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


async def og_worker(store: "Store", streamer: str) -> None:
    if store.token or (os.getenv("OG_IMAGE") or "1").strip().lower() in ("0", "off", "no", "ne", "false"):
        return
    try:
        import PIL  # noqa: F401
    except ImportError:
        log.info("Obrázek pro sdílení odkazu vypnutý – chybí knihovna Pillow (pip install pillow)")
        return
    last, warned = None, False
    while True:
        try:
            top = await store.public_rpc("leaderboard", p_streamer=streamer, p_period="all", p_limit=3) or []
            tot = (await store.public_rpc("leaderboard_totals", p_streamer=streamer) or [{}])[0]
            sig = json.dumps([[r["user_id"], r["diamonds"], r.get("avatar_ver"), r.get("unique_id")] for r in top]
                             + [tot.get("diamonds"), tot.get("donors")])
            if top and sig != last:
                avatars: dict[str, bytes] = {}
                async with httpx.AsyncClient(timeout=20) as http:
                    for r in top:
                        if r.get("avatar_ver"):
                            a = await http.get(f"{store.url}/storage/v1/object/public/avatars/{r['user_id']}?v={r['avatar_ver']}")
                            if a.status_code == 200:
                                avatars[str(r["user_id"])] = a.content
                png = await asyncio.to_thread(render_og, top, tot, avatars)
                up = await store.storage.post(f"/object/og/{streamer}.png", content=png,
                                              headers={"Content-Type": "image/png", "x-upsert": "true",
                                                       "cache-control": "max-age=3600"})
                if up.status_code >= 400:
                    raise RuntimeError(f"úložiště {up.status_code}: {up.text[:200]}")
                log.info("Obrázek pro sdílení odkazu aktualizován (top 3 @%s, %s kB)", streamer, len(png) // 1024)
                last, warned = sig, False
        except Exception as ex:
            if not warned:
                log.warning("Obrázek pro sdílení odkazu se nepodařilo vyrobit: %s", ex)
            warned = True
        await asyncio.sleep(OG_EVERY)


REPORT_HOUR = 8                      # v pondělí od této hodiny (čas PC) se pošle souhrn minulého týdne
CZ_DAYS = ["Po", "Út", "St", "Čt", "Pá", "So", "Ne"]


def fmt_day(d: date) -> str:
    return f"{d.day}. {d.month}."


def visits_message(cur: dict, prev: dict, start: date, end: date) -> str:
    by_day = {date.fromisoformat(x["day"]): x for x in cur.get("per_day", [])}
    days = []
    for i in range(7):
        d = start + timedelta(days=i)
        days.append(f"{CZ_DAYS[d.weekday()]} {by_day[d]['visitors'] if d in by_day else 0}")
    return (f"📊 <b>Návštěvnost webu</b> {fmt_day(start)} – {fmt_day(end)}\n"
            f"Návštěvníků: <b>{cur['visitors']}</b> (noví: {cur['new_visitors']}, minulý týden: {prev['visitors']})\n"
            f"Návštěv celkem: {cur['hits']}\n"
            f"Po dnech: {' · '.join(days)}")


async def weekly_visits_report(store: "Store") -> None:
    """Každé pondělí po REPORT_HOUR pošle souhrn minulého týdne. Když byl sběrač v pondělí vypnutý,
    pošle se při dalším spuštění (stav je v tabulce visit_reports, takže nikdy dvakrát)."""
    if store.token or TELEGRAM is None:      # tokenový sběrač tabulky nečte; bez Telegramu není kam psát
        return
    while True:
        try:
            now = datetime.now()
            monday = now.date() - timedelta(days=now.weekday())
            start, end = monday - timedelta(days=7), monday - timedelta(days=1)
            if now >= datetime.combine(monday, dtime(REPORT_HOUR)):
                r = await store._req("GET", "/visit_reports", params={"week_start": f"eq.{start}", "select": "week_start"})
                if not r.json():
                    async def summary(a: date, b: date) -> dict:
                        rr = await store._req("POST", "/rpc/visits_summary", json={"p_from": str(a), "p_to": str(b)})
                        return rr.json()
                    cur = await summary(start, end)
                    first = cur.get("first_day")
                    # Měření začalo až po konci hlášeného týdne -> nic nehlásit (jen označit jako vyřízené)
                    ok = True
                    if first and date.fromisoformat(first) <= end:
                        prev = await summary(start - timedelta(days=7), end - timedelta(days=7))
                        ok = await TELEGRAM.send(visits_message(cur, prev, start, end))
                    if ok:
                        await store._req("POST", "/visit_reports", params={"on_conflict": "week_start"},
                                         headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
                                         json={"week_start": str(start)})
        except Exception as ex:
            log.warning("Týdenní souhrn návštěvnosti se nepovedl (zkusím za hodinu): %s", ex)
        await asyncio.sleep(3600)


# --------------------------------------------------------------------------
# Kontrola s TikLeap (2. 12.): každé ráno se bot zeptá, kolik TikLeap ukazuje za předchozí den; odpověď jde
# do tabulky tikleap_checks a web ukazuje rozdíl. TikLeap (TikTok) má den do 23:00 našeho času (půlnoc UTC+2) –
# počítá to databáze (_tikleap_ours). Jen se secret klíčem a zapnutým Telegramem.
# --------------------------------------------------------------------------

TIKLEAP_HOUR = int(os.getenv("TIKLEAP_HOUR", "9"))            # v kolik se bot ptá (čas PC / kontejneru)
TIKLEAP_URL = "https://www.tikleap.com/profile/{ucet}"
TIKLEAP_TOL = (0.02, 50)                                       # ✅ do 2 % nebo do 50 coinů


def tikleap_verdict(ours: int, theirs: int) -> str:
    diff = ours - theirs
    pct = abs(diff) / theirs * 100 if theirs else (0.0 if not diff else 100.0)
    ok = abs(diff) <= TIKLEAP_TOL[1] or pct <= TIKLEAP_TOL[0] * 100
    sign = "+" if diff > 0 else ("−" if diff < 0 else "±")
    return f"{'✅' if ok else '⚠️'} rozdíl {sign}{tl_num(abs(diff))} ({pct:.1f} %)".replace(".", ",")


def tl_num(n: int) -> str:
    return f"{int(n):,}".replace(",", "\u00a0")


def tikleap_parse(text: str, today: date) -> tuple[date | None, int | None, bool] | None:
    """Odpověď na dotaz: „12580“ (diamanty), „62,9 $“ / „$62.9“ (dolary × 200), „ok“ (sedí s naším číslem);
    volitelně s datem na začátku „1.12. 12580“ (doplnění / oprava jiného dne). → (den | None, diamanty | None, ok?)"""
    t = text.strip().lower().replace(" ", " ")
    day = None
    m = re.match(r"^(\d{1,2})\.\s*(\d{1,2})\.?(?:\s*(\d{4}))?\s+(.*)$", t)
    if m:
        y = int(m.group(3)) if m.group(3) else today.year
        try:
            day = date(y, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
        if day > today:                                  # „31.12.“ v lednu = loňský rok
            day = date(y - 1, day.month, day.day)
        t = m.group(4).strip()
    if t in ("ok", "sedí", "sedi", "souhlasí", "souhlasi", "✅", "👍"):
        return day, None, True
    dollars = "$" in t or "usd" in t
    num = re.sub(r"[^\d,.k]", "", t.replace(" ", ""))
    mult = 1000 if num.endswith("k") else 1             # „12,6k“ = 12 600
    num = num.rstrip("k")
    if not num or not num[0].isdigit():
        return None
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) and mult == 1:
        num = re.sub(r"[.,]", "", num)                   # „12.580“ / „12,580“ = tisíce
    else:
        num = num.replace(",", ".")
    try:
        val = float(num) * mult
    except ValueError:
        return None
    if dollars or ("." in num and mult == 1):            # desetinné číslo = dolary (diamanty jsou celé)
        val *= 200                                       # 1 diamant = 0,005 $
    return day, int(round(val)), False


async def tikleap_check(store: "Store", streamers: list[str]) -> None:
    if store.token or TELEGRAM is None:
        return
    ucet = streamers[0]
    api = f"{TELEGRAM_API}/bot{TELEGRAM.token}"
    offset = None
    pending: date | None = None                          # na který den se bot naposledy ptal (odpověď bez data)

    async def day_info(d: date) -> dict:
        r = await store._req("POST", "/rpc/tikleap_day", json={"p_streamer": ucet, "p_day": str(d)})
        return r.json() or {}

    async def save(d: date, **row) -> None:
        await store._req("POST", "/tikleap_checks", params={"on_conflict": "streamer,day"},
                         headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                         json={"streamer": ucet, "day": str(d), **row})

    def fmt_day(d: date) -> str:
        return f"{d.day}. {d.month}."

    async def ask(d: date, info: dict) -> None:
        nonlocal pending
        ours = int(info.get("ours") or 0)
        url = TIKLEAP_URL.format(ucet=ucet)
        usd = f"{ours * 0.005:.2f}".replace(".", ",")
        ok = await TELEGRAM.send(
            f"🔎 <b>Kontrola s TikLeap</b> – {fmt_day(d)} (den do 23:00)\n"
            f"Podle nás: <b>{tl_num(ours)}</b> 💎 (≈ {usd} $)\n"
            + f'<a href="{url}">Otevřít profil na TikLeap</a>\n'
            "Odpověz číslem (diamanty, nebo dolary se znakem $), případně <code>ok</code>, když sedí.\n"
            "Jiný den: <code>1.12. 12580</code>")
        if ok:
            pending = d
            await save(d, asked_at=datetime.now(timezone.utc).isoformat())

    async def handle(text: str) -> None:
        nonlocal pending
        today = datetime.now().date()
        parsed = tikleap_parse(text, today)
        if parsed is None:
            await TELEGRAM.send("Nerozumím – pošli číslo (např. <code>12580</code> nebo <code>62,9 $</code>), "
                                "<code>ok</code>, nebo s datem <code>1.12. 12580</code>.")
            return
        d, val, same = parsed
        d = d or pending or (today - timedelta(days=1))
        info = await day_info(d)
        ours = int(info.get("ours") or 0)
        if same:
            val = ours
        await save(d, tikleap=val, answered_at=datetime.now(timezone.utc).isoformat())
        if d == pending:
            pending = None
        await TELEGRAM.send(f"Uloženo {fmt_day(d)}: TikLeap <b>{tl_num(val)}</b> 💎, podle nás {tl_num(ours)} → "
                            f"{tikleap_verdict(ours, val)}")

    last_check = 0.0
    while True:
        try:
            # 1) ráno se zeptat na včerejšek (jen když se ve dni vysílalo a ještě se neptal)
            if time.time() - last_check > 600 and datetime.now().hour >= TIKLEAP_HOUR:
                last_check = time.time()
                d = datetime.now().date() - timedelta(days=1)
                info = await day_info(d)
                if (int(info.get("ours") or 0) or int(info.get("streams") or 0)) \
                        and info.get("asked_at") is None and info.get("tikleap") is None:
                    await ask(d, info)
                elif info.get("asked_at") and info.get("tikleap") is None:
                    pending = pending or d
            # 2) odpovědi (dlouhé čekání na zprávy; jen z Jakubova chatu)
            async with httpx.AsyncClient(timeout=70) as http:
                r = await http.get(f"{api}/getUpdates", params={"timeout": 50, **({"offset": offset} if offset else {}),
                                                                "allowed_updates": json.dumps(["message", "callback_query"])})
            for u in (r.json().get("result") or []) if r.status_code == 200 else []:
                offset = u["update_id"] + 1
                if u.get("callback_query"):              # tlačítko pod zprávou (výběr miniatury na YouTube)
                    await telegram_button(u["callback_query"])
                    continue
                msg = u.get("message") or {}
                if str((msg.get("chat") or {}).get("id")) != str(TELEGRAM.chat_id) or not msg.get("text"):
                    continue
                if msg["text"].startswith("/"):
                    continue
                await handle(msg["text"])
            if r.status_code != 200:
                await asyncio.sleep(60)
        except Exception as ex:
            log.warning("Kontrola s TikLeap: %s (zkusím za minutu)", ex)
            await asyncio.sleep(60)


async def telegram_button(cq: dict) -> None:
    """Klepnutí na tlačítko v Telegramu. ytt:<id videa>:<n> = nastavit n-tého kandidáta jako miniaturu na YouTube.
    Kandidáty najde na Drivu (<RECORD_UPLOAD>/_youtube/<id>.json → _miniatury/…), přístup ke kanálu z .env."""
    api = f"{TELEGRAM_API}/bot{TELEGRAM.token}"
    msg = cq.get("message") or {}

    async def answer(text: str = "", alert: bool = False) -> None:
        try:
            async with httpx.AsyncClient(timeout=20) as http:
                await http.post(f"{api}/answerCallbackQuery",
                                json={"callback_query_id": cq["id"], "text": text[:190], "show_alert": alert})
        except Exception as ex:
            log.debug("answerCallbackQuery: %s", ex)

    if str((msg.get("chat") or {}).get("id")) != str(TELEGRAM.chat_id):
        await answer()
        return
    data = cq.get("data") or ""
    p = re.fullmatch(r"(ytpa?):([\w-]{6,20})", data)
    if p:                                                # 14. 12.: Zveřejnit (ytp = video, ytpa = video + Shorts)
        await answer("Zveřejňuji…")
        await publish_button(p.group(2), p.group(1) == "ytpa", msg)
        return
    m = re.fullmatch(r"ytt:([\w-]{6,20}):(\d{1,2})", data)
    if not m:
        await answer()
        return
    vid, n = m.group(1), int(m.group(2))
    await answer(f"Nastavuji miniaturu {n}…")
    try:
        await set_youtube_thumbnail(vid, n)
    except Exception as ex:
        log.warning("Miniatura %s pro YouTube %s: %s", n, vid, ex)
        await TELEGRAM.send(f"⚠️ Miniaturu {n} se nepodařilo nastavit: {tg_escape(str(ex)[:400])}")
        return
    import youtube_api
    log.info("YouTube %s: nastavena miniatura %s", vid, n)
    await TELEGRAM.send(f"✅ Miniatura <b>{n}</b> nastavena · <a href=\"{youtube_api.studio_url(vid)}\">YouTube Studio</a>")


def drive_cat(path: str) -> bytes:
    """Soubor z Drivu (<RECORD_UPLOAD>/path) přes rclone – pro tlačítka v Telegramu."""
    import youtube_api
    remote = (os.getenv("RECORD_UPLOAD") or "").strip().rstrip("/")
    rclone = os.getenv("RCLONE_PATH") or shutil.which("rclone")
    if not remote or not rclone:
        raise youtube_api.YouTubeError("chybí RECORD_UPLOAD nebo rclone – soubor na Drivu nenajdu")
    r = subprocess.run([rclone, "cat", f"{remote}/{path}"], capture_output=True, timeout=180,
                       creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise youtube_api.YouTubeError(f"na Drivu chybí {path} ({r.stderr.decode(errors='replace')[-200:].strip()})")
    return r.stdout


async def publish_button(vid: str, everything: bool, msg: dict) -> None:
    """14. 12.: tlačítko „Zveřejnit“ – video (a u „Zveřejnit vše“ i jeho Shorts) přepne na veřejné.
    Po úspěchu tlačítka pod zprávou zmizí a místo nich je „✅ Zveřejněno“."""
    import youtube_api
    yt = youtube_api.YouTube.from_env()
    if yt is None:
        await TELEGRAM.send("⚠️ Nejde zveřejnit: na malině chybí YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / "
                            "YOUTUBE_REFRESH_TOKEN v .env")
        return
    videos = [vid]
    if everything:
        try:
            videos = json.loads(await asyncio.to_thread(drive_cat, youtube_api.publish_map_name(vid))).get("videos") \
                or [vid]
        except Exception as ex:
            log.warning("Zveřejnění %s: seznam Shorts se nepodařilo načíst: %s", vid, ex)
            await TELEGRAM.send(f"⚠️ Seznam Shorts k videu se nepodařilo načíst ({tg_escape(str(ex)[:300])}) – "
                                "zveřejňuji aspoň hlavní video.")
    ok, failed = 0, []
    for v in videos:
        try:
            before = await yt.set_privacy(v, "public")
            ok += 1
            log.info("YouTube %s: zveřejněno (předtím %s)", v, before)
        except Exception as ex:
            log.warning("YouTube %s: zveřejnění selhalo: %s", v, ex)
            failed.append(f"{v}: {ex}")
    if ok and msg.get("message_id"):                      # tlačítka pryč, ať se neklepne dvakrát
        try:
            async with httpx.AsyncClient(timeout=20) as http:
                await http.post(f"{TELEGRAM_API}/bot{TELEGRAM.token}/editMessageReplyMarkup",
                                json={"chat_id": TELEGRAM.chat_id, "message_id": msg["message_id"],
                                      "reply_markup": {"inline_keyboard": [[{"text": "✅ Zveřejněno",
                                                                             "callback_data": "noop"}]]}})
        except Exception as ex:
            log.debug("editMessageReplyMarkup: %s", ex)
    what = "Video je" if len(videos) == 1 else f"Zveřejněno {ok} z {len(videos)} videí"
    text = (f"🌍 <b>{what + ' veřejné' if len(videos) == 1 else what}</b> · "
            f"<a href=\"{youtube_api.watch_url(vid)}\">otevřít</a>") if ok else "⚠️ <b>Zveřejnění se nepovedlo</b>"
    if failed:
        text += "\n" + "\n".join(tg_escape(f[:300]) for f in failed[:5])
    await TELEGRAM.send(text)


async def set_youtube_thumbnail(vid: str, n: int) -> None:
    import youtube_api
    yt = youtube_api.YouTube.from_env()
    if yt is None:
        raise youtube_api.YouTubeError("na malině chybí YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / "
                                       "YOUTUBE_REFRESH_TOKEN v .env")
    remote = (os.getenv("RECORD_UPLOAD") or "").strip().rstrip("/")
    rclone = os.getenv("RCLONE_PATH") or shutil.which("rclone")
    if not remote or not rclone:
        raise youtube_api.YouTubeError("chybí RECORD_UPLOAD nebo rclone – kandidáty na Drivu nenajdu")

    def cat(path: str) -> bytes:
        r = subprocess.run([rclone, "cat", f"{remote}/{path}"], capture_output=True, timeout=180,
                           creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise youtube_api.YouTubeError(f"na Drivu chybí {path} ({r.stderr.decode(errors='replace')[-200:].strip()})")
        return r.stdout

    info = json.loads(await asyncio.to_thread(cat, youtube_api.thumb_map_name(vid)))
    thumbs = info.get("thumbs") or []
    if not 1 <= n <= len(thumbs):
        raise youtube_api.YouTubeError(f"kandidát {n} neexistuje (jsou {len(thumbs)})")
    data = await asyncio.to_thread(cat, thumbs[n - 1])
    await yt.set_thumbnail(vid, data)


async def telegram_test() -> int:
    """--telegram-test: bez TELEGRAM_CHAT_ID vypíše chaty, které botovi napsaly; s ním pošle zkušební zprávu."""
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        print("Chybí TELEGRAM_BOT_TOKEN v .env – bota založíš v Telegramu u @BotFather (/newbot).")
        return 1
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    async with httpx.AsyncClient(timeout=20) as http:
        if not chat:
            r = await http.get(f"{TELEGRAM_API}/bot{token}/getUpdates")
            if r.status_code != 200:
                print(f"Telegram odmítl token (HTTP {r.status_code}): {r.text[:200]}")
                return 1
            chats = {}
            for upd in r.json().get("result", []):
                msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
                c = msg.get("chat") or {}
                if c.get("id") is not None:
                    chats[c["id"]] = c.get("title") or " ".join(
                        x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("username") or ""
            if not chats:
                print("Bot zatím nemá žádnou zprávu. Otevři ho v Telegramu, pošli mu cokoli (např. /start) "
                      "a spusť test znovu.")
                return 1
            print("Doplň do .env jeden z těchto řádků:")
            for cid, name in chats.items():
                print(f"  TELEGRAM_CHAT_ID={cid}    ({name})")
            return 0
    ok = await Telegram(token, chat).send("✅ Sběrač TikTok Giftboard: Telegram funguje, o nových videích "
                                          "k nahrání ti dám vědět.", retries=0)
    print("Zkušební zpráva odeslána." if ok else "Zprávu se nepodařilo poslat – viz chyba výše.")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# Hlídání účtu: upozornění, když TikTok účet nezná (přejmenování?), když spojení dlouho nefunguje
# a když dlouho nebylo LIVE. Zprávy jdou na Telegram (bez Telegramu jen do logu).
# --------------------------------------------------------------------------

def env_num(name: str, default: float) -> float:
    try:
        return max(float((os.getenv(name) or "").strip().replace(",", ".") or default), 0.0)
    except ValueError:
        return default


class AccountHealth:
    REMIND = 24 * 3600      # trvající problém připomenout jednou za den

    def __init__(self, streamer: str, last_live: float | None = None, now: float | None = None):
        self.streamer = streamer
        self.not_found_after = env_num("ALERT_NOT_FOUND_MIN", 30) * 60     # 0 = vypnuto
        self.error_after = env_num("ALERT_ERROR_MIN", 60) * 60
        self.quiet_after = env_num("ALERT_NO_LIVE_DAYS", 3) * 86400
        now = time.time() if now is None else now
        self.last_live = last_live or now   # bez historie počítat od spuštění sběrače
        self.err_kind: str | None = None    # "not_found" / "error"
        self.err_since = 0.0
        self.err_text = ""
        self.err_alerted = 0.0              # kdy šlo poslední upozornění (0 = nešlo)
        self.quiet_alerted = 0.0

    def _send(self, msg: str) -> None:
        log.warning("@%s: %s", self.streamer, re.sub(r"<[^>]+>", "", msg).replace("\n", " · "))
        notify(msg)

    def live(self, now: float | None = None) -> None:
        """Účet právě vysílá (nebo vysílání skončilo) – počítadlo „dlouho bez LIVE“ od nuly."""
        now = time.time() if now is None else now
        if self.quiet_alerted:
            self._send(f"🟢 <b>@{tg_escape(self.streamer)} zase vysílá</b>")
        self.last_live, self.quiet_alerted = now, 0.0

    def ok(self, live: bool, now: float | None = None) -> None:
        """Kontrola u TikToku proběhla bez chyby."""
        now = time.time() if now is None else now
        if self.err_alerted:
            what = "Účet je zase k nalezení" if self.err_kind == "not_found" else "Spojení s TikTokem zase funguje"
            self._send(f"✅ <b>{what}</b>\n@{tg_escape(self.streamer)} · sběrač hlídá dál")
        self.err_kind, self.err_alerted = None, 0.0
        if live:
            self.live(now)
            return
        quiet = now - self.last_live
        if self.quiet_after and quiet >= self.quiet_after and (
                not self.quiet_alerted or now - self.quiet_alerted >= self.quiet_after):
            self.quiet_alerted = now
            self._send(f"😴 <b>@{tg_escape(self.streamer)} nevysílá už {fmt_days(quiet)}</b>\n"
                       f"Jestli to nesedí (vysílala, ale web nic neukazuje), zkontroluj sběrač a jméno účtu.")

    def error(self, ex: Exception, now: float | None = None) -> None:
        now = time.time() if now is None else now
        kind = "not_found" if type(ex).__name__ == "UserNotFoundError" else "error"
        if kind != self.err_kind:            # nový druh problému → počítat znovu
            self.err_kind, self.err_since, self.err_alerted = kind, now, 0.0
        self.err_text = f"{type(ex).__name__}: {ex}"[:300]
        limit = self.not_found_after if kind == "not_found" else self.error_after
        if not limit or now - self.err_since < limit:
            return
        if self.err_alerted and now - self.err_alerted < self.REMIND:
            return
        again = " (stále)" if self.err_alerted else ""
        self.err_alerted = now
        dur = fmt_span(now - self.err_since)
        s = tg_escape(self.streamer)
        if kind == "not_found":
            self._send(f"🚨 <b>TikTok nezná účet @{s}{again}</b>\nUž {dur} hlásí „uživatel nenalezen“. "
                       f"Nepřejmenovala se? Najdi nové jméno, v Supabase spusť "
                       f"<code>select rename_streamer('{s}', 'nove_jmeno');</code> "
                       f"a v .env na Pi změň STREAMERS + restart sběrače.")
        else:
            self._send(f"⚠️ <b>Sběrač se nemůže spojit s TikTokem{again}</b>\n@{s} · už {dur}\n"
                       f"<code>{tg_escape(self.err_text)}</code>")


def fmt_days(sec: float) -> str:
    d = int(sec // 86400)
    if d >= 1:
        return f"{d} {'den' if d == 1 else 'dny' if d < 5 else 'dní'}"
    return fmt_span(sec)


def fmt_span(sec: float) -> str:
    m = int(sec // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


async def last_live_time(store: "Store", streamer: str) -> float | None:
    """Kdy naposledy vysílala (podle DB) – aby restart sběrače nenuloval upozornění „dlouho bez LIVE“."""
    try:
        rows = await store.public_rpc("list_streams", p_streamer=streamer) or []
    except Exception as ex:
        log.debug("@%s: historii vysílání se nepodařilo načíst: %s", streamer, ex)
        return None
    if not rows:
        return None
    r = rows[0]
    if not r.get("ended_at"):
        return time.time()
    return datetime.fromisoformat(r["ended_at"].replace("Z", "+00:00")).timestamp()


# --------------------------------------------------------------------------
# Hlídání LIVE
# --------------------------------------------------------------------------

# zprávy, které sběrač zpracovává sám nebo které jsou jen šum – do „sys“ se nezapisují
SYS_SKIP = {"WebcastChatMessage", "WebcastGiftMessage", "WebcastLikeMessage", "WebcastMemberMessage",
            "WebcastRoomUserSeqMessage", "WebcastSocialMessage", "WebcastLinkMicBattle", "WebcastLinkMicArmies",
            "WebcastImDeleteMessage"}                   # smazání komentářů má vlastní událost „delete“
SYS_MAX = 3000           # nejvýš tolik „sys“ záznamů na jedno spojení
SYS_PER_METHOD = 300     # z jednoho typu zprávy nejvýš tolik (zbytek se jen spočítá do souhrnu)


def sys_decode(method: str, payload: bytes) -> dict:
    """Ostatní zprávy TikToku pro pozdější zpracování (overlay: filtry, boost karty, pauza…):
    typ, který knihovna zná → rozložená pole („data“); neznámý typ → surová data base64 („b64“, jde rozložit
    i bez schématu). Velké zprávy se ořežou, ať soubor událostí nebobtná."""
    import base64
    try:
        from TikTokLive.events.proto_events import EVENT_MAPPINGS
        cls = EVENT_MAPPINGS.get(method)
    except Exception:
        cls = None
    if cls is not None:
        try:
            d = cls().parse(payload).to_dict()
            d.pop("common", None)
            js = json.dumps(d, ensure_ascii=False, default=str)
            if len(js) <= 12000:
                return {"data": d}
        except Exception:
            pass
    return {"b64": base64.b64encode(payload[:8000]).decode(), "len": len(payload)}


def coins_word(n) -> str:
    """1 coin, 2–4 coiny, 5+ coinů (dřív „mince“)."""
    n = abs(int(n or 0))
    return "coin" if n == 1 else "coiny" if 2 <= n <= 4 else "coinů"


def payload_text(b: bytes, limit: int = 300) -> str:
    """Čitelné kousky textu ze surové zprávy protobuf (bez dekódování schématu)."""
    runs = re.findall(r"[^\x00-\x1f\x7f\ufffd]{4,}", b.decode("utf-8", "ignore"))
    return " | ".join(r.strip() for r in runs if r.strip() and not r.strip().isdigit())[:limit]


# Přihlášené připojení (TIKTOK_SESSIONID + TIKTOK_TARGET_IDC v .env, nejlépe vedlejší účet): TikTok přihlášeným
# divákům posílá víc komentářů (1. 12.: o ~20 % víc, anonymní sběr neměl navíc nic). Když cookie přestane platit
# nebo se s ní nejde připojit, sběr se sám vrátí na anonymní režim a pošle zprávu na Telegram.
SESSION_OFF: set[str] = set()      # účty, u kterých se přihlášení vzdalo (do restartu)


def session_cookies() -> tuple[str, str] | None:
    sid = (os.getenv("TIKTOK_SESSIONID") or "").strip()
    idc = (os.getenv("TIKTOK_TARGET_IDC") or "").strip()
    return (sid, idc) if sid and idc else None


def apply_session(client, streamer: str) -> bool:
    """Nastaví cookie na klienta (když jsou v .env a přihlášení nebylo vzdáno). Vrací, zda se použije."""
    ck = session_cookies()
    if ck is None or streamer in SESSION_OFF:
        return False
    # knihovna cookie bez výslovného souhlasu nepustí (posílá ji i podpisovému serveru Euler Stream)
    os.environ.setdefault("WHITELIST_AUTHENTICATED_SESSION_ID_HOST", "api.eulerstream.com")
    client.web.set_session(*ck)
    return True


def continue_gap() -> float:
    """6. 12. (Jakub): když po konci vysílání do STREAM_CONTINUE_GAP s (výchozí 120) začne nové (TikTok založil
    novou místnost), je to pořád jedno vysílání: stejné vysílání v DB, stejný záznam (další díl), jeden render.
    0 = vypnuto."""
    try:
        return max(float((os.getenv("STREAM_CONTINUE_GAP") or "120").strip()), 0.0)
    except ValueError:
        return 120.0


def resume_grace() -> float:
    """RECORD_RESUME_GRACE (s, výchozí 300): jak dlouho po odpojení sběrače nechat záznam běžet a čekat na
    znovupřipojení do stejného LIVE – pak se pokračuje ve stejném souboru a vznikne jedno video. 0 = vypnuto."""
    try:
        return max(float((os.getenv("RECORD_RESUME_GRACE") or "300").strip()), 0.0)
    except ValueError:
        return 300.0


def park_recorder(streamer: str, rec: "Recorder") -> None:
    """Po odpojení (ne konci LIVE) záznam neukončovat hned: ffmpeg nahrává dál z vlastního spojení. Když se sběrač
    do resume_grace() s připojí do stejné místnosti, převezme ho (_on_connect); jinak se záznam dokončí.
    1. 12.: odpojení po duelu → dva záznamy a dvě videa jednoho vysílání."""
    old = PARKED.get(streamer)
    if old is not None and old is not rec:
        t = asyncio.create_task(old.stop())
        BACKGROUND.add(t)
        t.add_done_callback(BACKGROUND.discard)
    PARKED[streamer] = rec
    grace = resume_grace()
    log.info("@%s: odpojeno – záznam nechávám běžet, %.0f s čekám na znovupřipojení", streamer, grace)

    async def expire() -> None:
        await asyncio.sleep(grace)
        if PARKED.get(streamer) is rec:
            del PARKED[streamer]
            log.info("@%s: znovupřipojení se nekonalo – dokončuji záznam", streamer)
            await rec.stop()

    t = asyncio.create_task(expire())
    BACKGROUND.add(t)
    t.add_done_callback(BACKGROUND.discard)


STALLED: set[str] = set()     # účty, u kterých stall_guard zrušil zaseknuté spojení (✅ po obnovení)


async def watch(streamer: str, store: Store, interval: int, rec_cfg: RecordConfig | None = None) -> None:
    from TikTokLive import TikTokLiveClient
    from TikTokLive.events import (CommentEvent, ConnectEvent, DisconnectEvent, GiftEvent, LinkMicArmiesEvent,
                                   LinkMicBattleEvent, LiveEndEvent, RoomUserSeqEvent)
    from TikTokLive.events import WebsocketResponseEvent, EmoteChatEvent
    from TikTokLive.events import FollowEvent, ShareEvent, JoinEvent
    try:
        from TikTokLive.events import ImDeleteEvent         # smazaný komentář / ztlumený divák (2. 12.)
    except ImportError:
        ImDeleteEvent = None

    session_logged: dict[str, bool] = {}
    session_fails = 0       # po sobě jdoucí pokusy s cookie, které skončily dřív než připojením
    had_error = False       # po chybě (výpadek spojení) jednou zalogovat, že zase hlídá
    close_pending = True    # při startu i po každém LIVE: až účet nevysílá, uzavřít visící vysílání v DB
    health = AccountHealth(streamer, await last_live_time(store, streamer))
    while True:
        client = TikTokLiveClient(unique_id="@" + streamer)
        # Známá chyba TikTokLive/TikTokLiveProto: zprávy o bitvách (RivalExtra s hashtagem) nejdou přečíst
        # ('bytes' object has no attribute 'HashtagNamespace'). Dary se netýká → jen do debug logu.
        if hasattr(client, "parse_error_ignorelist"):
            client.parse_error_ignorelist.append("HashtagNamespace")
        state: dict = {"stream_id": None, "rec": None, "owner": None, "battles": {}, "connected": False}
        use_session = apply_session(client, streamer)
        if use_session and not session_logged.get(streamer):
            session_logged[streamer] = True
            log.info("@%s: připojuji se přihlášeným účtem (víc komentářů)", streamer)

        # state=state: finish patří k TOMUTO připojení. 1. 12. doběhl finish z DisconnectEvent až po dokončení
        # nahrávání (~80 s), mezitím se sběrač znovu připojil do stejné místnosti – finish pak sáhl na nový `state`,
        # uzavřel znovu otevřené vysílání (konec 09:06 místo 09:27) a vynuloval stream_id → další dary se zahazovaly.
        # Proto taky nejdřív uzavřít vysílání a teprve pak čekat na dokončení záznamu.
        async def finish(*args, state=state):
            ended = any(isinstance(a, LiveEndEvent) for a in args)
            counts = state.pop("sys_counts", None)
            if counts:          # přehled ostatních zpráv TikToku za spojení (podklad pro další události v overlayi)
                log.info("@%s: ostatní zprávy TikToku: %s", streamer,
                         ", ".join(f"{m.replace('Webcast', '')} {n}×" for m, n in counts.most_common(25)))
            LIVE.discard(streamer)
            if state.get("room"):
                LAST_END[streamer] = {"t": time.time(), "room": state["room"], "db_room": state.get("db_room")}
            rec, state["rec"] = state["rec"], None
            sid, state["stream_id"] = state["stream_id"], None
            if sid is not None:
                try:
                    await store.close_stream(sid)
                except Exception as ex:
                    log.warning("@%s: nepodařilo se uzavřít vysílání: %s", streamer, ex)
            if rec is not None:
                if ended and continue_gap() > 0 and rec.task is not None and not rec.task.done():
                    pass        # záznam se dokončí sám po continue_gap(), pokud vysílání nepokračuje (_wait_continue)
                elif ended or rec.task is None or rec.task.done() or resume_grace() <= 0:
                    await rec.stop()
                else:
                    park_recorder(streamer, rec)

        try:
            live_now = await client.is_live()
            health.ok(live_now)
            if not live_now:
                if streamer in STALLED:                     # po zaseknutí už nevysílá
                    STALLED.discard(streamer)
                    notify(f"ℹ️ @{tg_escape(streamer)}: vysílání mezitím skončilo, sběrač hlídá dál")
                if had_error:
                    log.info("@%s: spojení s TikTokem zase funguje – nevysílá, hlídám dál", streamer)
                    had_error = False
                if close_pending:
                    try:
                        await store.close_open_streams(streamer)
                        close_pending = False
                    except Exception as ex:
                        log.warning("@%s: nepodařilo se uzavřít staré vysílání: %s", streamer, ex)
                last = LAST_END.get(streamer)               # těsně po konci častěji – pokračování v nové místnosti
                wait = min(interval, 10) if last and time.time() - last["t"] <= continue_gap() else interval
                log.debug("@%s nevysílá, další kontrola za %ss", streamer, wait)
                await asyncio.sleep(wait)
                continue

            async def room_start(stream_id: int, cont: bool = False) -> None:
                if client.room_id:                          # obrázky všech darů z nabídky (1× za 24 h)
                    task = asyncio.create_task(store.sync_gift_images(client, client.room_id))
                    BACKGROUND.add(task)
                    task.add_done_callback(BACKGROUND.discard)
                try:
                    info = await fetch_room_info_any(client, streamer)
                except Exception as ex:
                    log.info("@%s: room info se nepodařilo načíst (adresa videa pro web chybí): %s", streamer, ex)
                    return
                try:
                    started = float(info.get("create_time") or info.get("start_time") or 0)
                    if started > 1e12:                       # ms → s
                        started /= 1000
                    if started > 0 and not cont:     # pokračování: začátek zůstává z první místnosti
                        await store.set_room_start(stream_id, started)
                except Exception as ex:
                    log.debug("@%s: začátek vysílání se nepodařilo zjistit: %s", streamer, ex)
                owner = info.get("owner") or {}
                try:                                        # 14. 12.: banner na webu – název LIVE a profilovka
                    av = ((owner.get("avatar_thumb") or owner.get("avatar_medium") or {}).get("url_list") or [""])[0]
                    live_st["battle_id"] = None
                    live_push(True, title=str(info.get("title") or "")[:150], avatar=av if av.startswith("https://") else "",
                              nick=str(owner.get("nickname") or "")[:60], battle=None)
                except Exception as ex:
                    log.debug("@%s: stav LIVE (připojení): %s", streamer, ex)
                if owner:                                   # strana hostitelky v duelu (historie duelů)
                    state["owner"] = str(owner.get("id_str") or owner.get("id") or "") or None
                if owner and feed_on:                       # kdo je hostitelka (strana v duelu na webu)
                    store.add_feed(stream_id, "owner", {"id": str(owner.get("id_str") or owner.get("id") or ""),
                                                        "display_id": owner.get("display_id") or streamer,
                                                        "nick": owner.get("nickname") or ""})
                # video pro web: výchozí hd (540p) šetří data divákům; WEB_QUALITY=off přehrávač vypne
                quality = (os.getenv("WEB_QUALITY") or "off").strip().lower()   # přehrávač z webu odebrán 2. 12.
                if quality in ("0", "off", "ne", "no"):
                    return
                url = pick_stream_url(info, quality if quality in QUALITIES else "hd")
                if url and url.startswith("https://"):
                    try:
                        await store.set_play_url(stream_id, url)
                        log.info("@%s: adresa videa pro web uložena (%s)", streamer, url.split("/")[2])
                    except Exception as ex:
                        log.warning("@%s: adresu videa pro web se nepodařilo uložit: %s", streamer, ex)
                else:
                    log.info("@%s: adresa videa pro web nenalezena", streamer)

            @client.on(ConnectEvent)
            async def _on_connect(ev: ConnectEvent):
                room = str(ev.room_id)
                last = LAST_END.get(streamer)
                cont = (room not in ROOM_ALIAS and last is not None and last["room"] != room
                        and continue_gap() > 0 and time.time() - last["t"] <= continue_gap())
                if cont:                                    # 6. 12.: nová místnost do 2 min po konci = totéž vysílání
                    ROOM_ALIAS[room] = last.get("db_room") or last["room"]
                    LIVE_NOTIFIED.add(room)
                    log.info("@%s: nová místnost %s %.0f s po konci předchozí – pokračování téhož vysílání",
                             streamer, room, time.time() - last["t"])
                db_room = ROOM_ALIAS.get(room, room)
                state["room"], state["db_room"] = room, db_room
                state["stream_id"] = await store.open_stream(streamer, db_room)
                state["connected"] = True
                state["connected_at"] = time.time()
                if streamer in STALLED:                     # nové spojení po zaseknutí – ✅ pošle první zpráva
                    STALLED.discard(streamer)
                    state["stalled"] = True
                nonlocal session_fails
                session_fails = 0
                LIVE.add(streamer)
                health.live()
                task = asyncio.create_task(room_start(state["stream_id"], cont=db_room != room))
                BACKGROUND.add(task)
                task.add_done_callback(BACKGROUND.discard)
                log.info("@%s je LIVE (room %s) – sbírám dary", streamer, ev.room_id)
                if str(ev.room_id) not in LIVE_NOTIFIED and (os.getenv("ALERT_LIVE_START") or "1").strip().lower() not in ("0", "off", "ne", "no"):
                    LIVE_NOTIFIED.add(str(ev.room_id))      # po restartu sběrače uprostřed vysílání přijde zpráva jednou znovu
                    notify(f"🔴 <b>Vysílá se!</b>\n@{tg_escape(streamer)} právě začala LIVE\n"
                           f"https://www.tiktok.com/@{tg_escape(streamer)}/live")
                task = asyncio.create_task(store.load_donors(streamer))
                BACKGROUND.add(task)
                task.add_done_callback(BACKGROUND.discard)
                waiting = RESUMABLE.pop(streamer, None) if rec_cfg and state["rec"] is None else None
                if waiting is not None and db_room != room and waiting.task and not waiting.task.done():
                    waiting.resume(client, room, state["stream_id"])   # pokračování → další díl téhož záznamu
                    state["rec"] = waiting
                    log.info("@%s: pokračuji ve stejném záznamu (%s) dalším dílem", streamer, waiting.base)
                elif waiting is not None:                   # jiné vysílání → čekající záznam dokončit
                    t = asyncio.create_task(waiting.stop())
                    BACKGROUND.add(t)
                    t.add_done_callback(BACKGROUND.discard)
                if rec_cfg and state["rec"] is None:
                    old = PARKED.pop(streamer, None)
                    if old is not None and old.room_id == str(ev.room_id) and old.task and not old.task.done():
                        old.client, old.stream_id = client, state["stream_id"]   # stejné LIVE → stejný záznam
                        state["rec"] = old
                        log.info("@%s: znovu připojeno do stejného LIVE – pokračuji ve stejném záznamu (%s)",
                                 streamer, old.base)
                    else:
                        if old is not None:                 # jiné LIVE → starý záznam dokončit na pozadí
                            t = asyncio.create_task(old.stop())
                            BACKGROUND.add(t)
                            t.add_done_callback(BACKGROUND.discard)
                        state["rec"] = Recorder(streamer, client, rec_cfg, str(ev.room_id),
                                                stream_id=state["stream_id"], store=store)
                        state["rec"].start()

            feed_on = env_feed()

            def feed(kind: str, data: dict, ev=None) -> None:
                if feed_on:
                    st = getattr(getattr(ev, "common", None), "create_time", 0) if ev is not None else 0
                    store.add_feed(state["stream_id"], kind, data, int(st) if st else None)

            live_st: dict = {"sent": 0.0, "data": {}, "busy": False}   # 14. 12.: banner „je LIVE“ na webu

            def live_push(force: bool = False, **changes) -> None:
                """Změny stavu LIVE pro web – posílá se nejvýš 1× za 15 s (duel začal / skončil hned)."""
                live_st["data"].update(changes)
                sid = state["stream_id"]
                if sid is None or live_st["busy"] or not live_st["data"]:
                    return
                if not force and time.time() - live_st["sent"] < 15:
                    return
                data, live_st["data"] = live_st["data"], {}
                live_st["sent"], live_st["busy"] = time.time(), True

                async def send() -> None:
                    try:
                        await store.set_live_state(sid, data)
                    except Exception as ex:
                        log.debug("@%s: stav LIVE pro web: %s", streamer, ex)
                    finally:
                        live_st["busy"] = False
                task = asyncio.create_task(send())
                BACKGROUND.add(task)
                task.add_done_callback(BACKGROUND.discard)

            def live_battle(bid: str, finished: bool = False) -> None:
                """Duel pro banner: soupeřka a skóre z pohledu hostitelky; po konci se smaže."""
                if finished:
                    live_push(True, battle=None)
                    return
                b = state["battles"].get(bid)
                if not b:
                    return
                ids = set(b["anchors"]) | set(b["scores"])
                ours = next((k for k in ids if (b["anchors"].get(k, {}).get("display_id") or "").lower() == streamer),
                            state["owner"] if state["owner"] in ids else None)
                others = [k for k in ids if k != ours]
                if not others:
                    return
                opp = max(others, key=lambda k: b["scores"].get(k, 0))
                a = b["anchors"].get(opp, {})
                new = {"id": bid, "opp": a.get("display_id") or "", "opp_nick": a.get("nick") or "",
                       "our": int(b["scores"].get(ours, 0)) if ours else 0, "their": int(b["scores"].get(opp, 0)),
                       "end_ms": b.get("end_ms") or 0}
                first = (live_st.get("battle_id") != bid)
                live_st["battle_id"] = bid
                live_push(first, battle=new)

            def rec_event(data: dict, ev=None) -> None:
                rec = state["rec"]
                if rec is not None:
                    st = getattr(getattr(ev, "common", None), "create_time", 0) if ev is not None else 0
                    rec.event({**data, "st": int(st or 0)} if st else data)

            user_sig: dict[str, str] = {}      # uid → podpis odznaků (událost „user“ jen při změně)

            def rec_user(u) -> str:
                """Zapíše odznaky a profilovku komentujícího (jednou / při změně) a stáhne fotku. Vrací uid."""
                info = user_extra(u)
                uid = info["uid"]
                rec = state["rec"]
                if not uid or rec is None:
                    return uid
                sig = json.dumps({k: v for k, v in info.items() if k != "av"}, sort_keys=True, ensure_ascii=False)
                if user_sig.get(uid) != sig:
                    user_sig[uid] = sig
                    rec.event({"type": "user", **info})
                rec.avatar_uids.add(uid)
                if info.get("av") and uid not in AVATAR_DL:
                    AVATAR_DL.add(uid)
                    task = asyncio.create_task(save_avatar(rec.folder, uid, info["av"]))
                    BACKGROUND.add(task)
                    task.add_done_callback(BACKGROUND.discard)
                return uid

            def battle_track(data: dict, final: bool = False, cut_short: bool = False) -> None:
                """Průběh duelu (účastníci, skóre); po konci zapíše výsledek z pohledu hostitelky do DB."""
                bid, sid = data.get("battle_id"), state["stream_id"]
                if not bid or bid == "0" or sid is None:
                    return
                b = state["battles"].setdefault(bid, {"anchors": {}, "scores": {}, "started": 0.0, "saved": False})
                b["anchors"].update(data.get("anchors") or {})
                b["scores"].update(data.get("scores") or {})
                if data.get("start_ms") and not b["started"]:
                    b["started"] = data["start_ms"] / 1000
                if not final or b["saved"]:
                    return
                scores = {k: int(v.get("score", 0)) for k, v in (data.get("result") or {}).items()} or dict(b["scores"])
                ids = set(scores) | set(b["anchors"])
                ours = next((k for k in ids if (b["anchors"].get(k, {}).get("display_id") or "").lower() == streamer),
                            state["owner"] if state["owner"] in ids else None)
                others = sorted((k for k in ids if k != ours), key=lambda k: -scores.get(k, 0))
                if not ours or not others:
                    log.info("@%s: duel %s – nepoznám strany, do historie se nezapíše", streamer, bid)
                    return
                if not any(scores.values()):
                    # 1. 12.: duel ve třech (Adél + 2 hosté) – TikTok skóre vůbec neposlal (všech 87 zpráv prázdných),
                    # v historii pak byla falešná remíza 0:0. Bez jediného bodu výsledek neznáme → nezapisovat.
                    b["saved"] = True
                    log.info("@%s: duel %s – TikTok neposlal skóre, do historie se nezapíše", streamer, bid)
                    return
                opp = others[0]
                our, their = scores.get(ours, 0), scores.get(opp, 0)
                verdict = "win" if our > their else "lose" if our < their else "draw"
                # 2. 12.: u předčasně ukončeného duelu (výpadek spojení Adél) TikTok určí výsledek sám – prohra
                # i při vedení (82:18 → LOSE). U běžného konce výsledek TikToku vždy sedí se skóre → přednost má TikTok.
                tk = str(((data.get("result") or {}).get(ours) or {}).get("result") or "").upper()
                if tk in ("WIN", "LOSE", "DRAW"):
                    verdict = tk.lower()
                b["saved"] = True
                row = {"stream_id": sid, "battle_id": bid, "started": b["started"] or 0, "ended": time.time(),
                       "opponent": b["anchors"].get(opp, {}).get("display_id") or "",
                       "opponent_nick": b["anchors"].get(opp, {}).get("nick") or "",
                       "our_score": our, "their_score": their,
                       "result": verdict, "cut_short": cut_short,
                       "anchors": {k: {**b["anchors"].get(k, {}), "score": scores.get(k, 0)} for k in ids}}

                async def save() -> None:
                    for attempt in range(3):
                        try:
                            await store.add_battle(row)
                            log.info("@%s: duel uložen do historie (%s %s:%s @%s)", streamer, row["result"].upper(),
                                     our, their, row["opponent"] or "?")
                            return
                        except Exception as ex:
                            if attempt == 2:
                                log.warning("@%s: duel se nepodařilo uložit: %s", streamer, ex)
                            await asyncio.sleep(10 * (attempt + 1))
                task = asyncio.create_task(save())
                BACKGROUND.add(task)
                task.add_done_callback(BACKGROUND.discard)

            @client.on(CommentEvent)
            async def _on_comment(ev: CommentEvent):
                try:
                    if ev.user is not None:
                        mid = str(getattr(getattr(ev, "common", None), "msg_id", "") or "")
                        rec_event({"type": "comment", "uid": rec_user(ev.user), "user": ev.user.unique_id,
                                   "nick": ev.user.nickname, "text": ev.content, **({"mid": mid} if mid else {})}, ev)
                        feed("comment", {"uid": str(ev.user.id), "user": ev.user.unique_id, "nick": ev.user.nickname,
                                         "av": avatar_url(ev.user), "text": (ev.content or "")[:300]}, ev)
                        uid = str(ev.user.id)
                        if state["stream_id"] is not None and uid in store.donors.get(streamer, ()) and ev.content:
                            common = getattr(ev, "common", None)
                            store.add_comment({"stream_id": state["stream_id"], "user_id": uid,
                                               "ts": int(getattr(common, "create_time", 0) or 0),
                                               "text": ev.content[:500],
                                               "msg_id": str(getattr(common, "msg_id", "") or "") or None})
                except Exception as ex:
                    log.debug("komentář: %s", ex)

            if ImDeleteEvent is not None:
                @client.on(ImDeleteEvent)
                async def _on_delete(ev):
                    """Smazaný komentář (delete_msg_ids) nebo ztlumený / zablokovaný divák (delete_user_ids – zmizí všechny
                    jeho komentáře). Do záznamu jako „delete“ (overlay komentář přeškrtne) a komentáře dárců se označí
                    v databázi (web je ukáže přeškrtnuté). Kdo mazal (Adél / moderátor / filtr TikToku), zpráva neříká."""
                    try:
                        mids = [str(x) for x in (getattr(ev, "delete_msg_ids", None) or []) if x][:200]
                        uids = [str(x) for x in (getattr(ev, "delete_user_ids", None) or []) if x][:200]
                        if not mids and not uids:
                            return
                        rec_event({"type": "delete", "mids": mids, "uids": uids}, ev)
                        if state["stream_id"] is not None:
                            donors = store.donors.get(streamer, ())
                            du = [u for u in uids if u in donors]
                            if mids or du:                      # stejná fronta jako komentáře → smazání až po zápisu
                                store.add_comment({"del": 1, "stream_id": state["stream_id"],
                                                   "msg_ids": mids, "user_ids": du})
                    except Exception as ex:
                        log.debug("smazání komentáře: %s", ex)

            # Ostatní zprávy TikToku (systémové: nastavení místnosti, oznámení…) do souboru událostí jako „sys“.
            # Slouží k zjištění, kterou zprávou TikTok oznamuje vypnutí / zapnutí komentářů (29. 11. je Adél vypnula
            # a overlay nechal poslední komentáře viset do konce). Stejná zpráva se stejným textem nejvýš 1× za 10 min.
            sys_seen: dict[tuple, float] = {}
            sys_state = {"raw": None, "n": 0, "methods": set(), "fail": 0}

            @client.on(WebsocketResponseEvent)
            async def _on_raw(ev):
                state["last_msg"] = time.time()             # hlídač zaseknutého spojení (stall_guard)
                if state.pop("stalled", None):
                    log.info("@%s: zprávy od TikToku zase chodí", streamer)
                    notify(f"✅ <b>Sběr zase běží</b>\n@{tg_escape(streamer)} · zprávy od TikToku chodí")
                try:
                    raw = getattr(ev, "raw", None)
                    if raw is None or raw is sys_state["raw"]:       # událost chodí pro každou zprávu dávky zvlášť
                        return
                    sys_state["raw"] = raw
                    now = time.time()
                    for m in getattr(raw, "messages", None) or []:
                        method = getattr(m, "method", "") or ""
                        if method == "WebcastChatMessage":
                            # Komentář, který se nepodařilo přečíst (knihovna ho tiše zahodí) – 29. 11. chyběl „Lada je borec“,
                            # i když ho TikTok ukazoval. Zachytit surová data i důvod, ať jde chybu opravit.
                            payload = getattr(m, "payload", b"") or b""
                            try:
                                CommentEvent().parse(payload)
                            except Exception as ex:
                                if sys_state["fail"] < 100:
                                    sys_state["fail"] += 1
                                    import base64
                                    rec_event({"type": "chatfail", "err": f"{type(ex).__name__}: {ex}"[:300],
                                               "b64": base64.b64encode(payload[:3000]).decode(),
                                               "text": payload_text(payload)})
                                    if sys_state["fail"] <= 5:
                                        log.warning("@%s: komentář se nepodařilo přečíst (%s): %s", streamer,
                                                    type(ex).__name__, payload_text(payload)[:120])
                            continue
                        if not method or method in SYS_SKIP or sys_state["n"] >= SYS_MAX:
                            continue
                        payload = getattr(m, "payload", b"") or b""
                        key = (method, hash(payload))
                        if now - sys_seen.get(key, 0) < 600:            # stejná zpráva (bajt po bajtu) 1× za 10 min
                            continue
                        counts = state.setdefault("sys_counts", collections.Counter())
                        if counts[method] >= SYS_PER_METHOD:           # opakující se zprávy (bannery, žebříčky)
                            counts[method] += 1
                            continue
                        sys_seen[key] = now
                        counts[method] += 1
                        sys_state["n"] += 1
                        text = payload_text(payload)
                        if method not in sys_state["methods"]:
                            sys_state["methods"].add(method)
                            log.debug("@%s: zpráva TikToku %s: %s", streamer, method, text[:160])
                        rec_event({"type": "sys", "method": method, "text": text, **sys_decode(method, payload)})
                except Exception as ex:
                    log.debug("sys: %s", ex)

            social_seen: dict[tuple, float] = {}

            async def _on_social(ev, kind: str) -> None:
                """Sledování / sdílení do záznamu (overlay je ukáže mezi komentáři). Stejný člověk a druh
                nejvýš 1× za 10 min (sdílí se i opakovaně)."""
                try:
                    u = getattr(ev, "user", None)
                    if u is None or state["rec"] is None:
                        return
                    key, now = (kind, str(u.id)), time.time()
                    if now - social_seen.get(key, 0) < 600:
                        return
                    social_seen[key] = now
                    rec_event({"type": "social", "kind": kind, "uid": rec_user(u), "user": u.unique_id,
                               "nick": u.nickname}, ev)
                except Exception as ex:
                    log.debug("social: %s", ex)

            join_seen: dict[str, float] = {}

            @client.on(JoinEvent)
            async def _on_join(ev):
                """Příchod do místnosti – jen dárci (overlay ukáže příchod top dárců celkového žebříčku);
                stejný člověk nejvýš 1× za 30 min."""
                try:
                    u = getattr(ev, "user", None)
                    if u is None or state["rec"] is None:
                        return
                    uid = str(u.id)
                    if uid not in store.donors.get(streamer, ()) or time.time() - join_seen.get(uid, 0) < 1800:
                        return
                    join_seen[uid] = time.time()
                    rec_event({"type": "join", "uid": rec_user(u), "user": u.unique_id, "nick": u.nickname}, ev)
                except Exception as ex:
                    log.debug("join: %s", ex)

            client.add_listener(FollowEvent, lambda ev: _on_social(ev, "follow"))
            client.add_listener(ShareEvent, lambda ev: _on_social(ev, "share"))

            @client.on(EmoteChatEvent)
            async def _on_emote(ev: EmoteChatEvent):
                """Nálepka / emote místo textu: do záznamu jako komentář s adresami obrázků (overlay je ukáže v panelu)."""
                try:
                    if ev.user is None:
                        return
                    urls = [u for em in (ev.emote_list or []) if (u := image_url(em, ("image",)))][:4]
                    if urls:
                        rec_event({"type": "comment", "uid": rec_user(ev.user), "user": ev.user.unique_id,
                                   "nick": ev.user.nickname, "text": "", "emotes": urls}, ev)
                except Exception as ex:
                    log.debug("emote: %s", ex)

            viewers_rec = {"n": 0, "t": 0.0}                # poslední počet diváků zapsaný do záznamu

            @client.on(RoomUserSeqEvent)
            async def _on_viewers(ev: RoomUserSeqEvent):
                try:                                        # 14. 12.: počet diváků pro banner na webu
                    n = int(getattr(ev, "total", 0) or 0)
                    if n > 0:
                        live_push(viewers=n)
                        # 15. 12. (Jakub): počet diváků i do záznamu (overlay: dlaždice „diváci“) – nejvýš 1× za
                        # 10 s, a jen když se změnil
                        now = time.time()
                        if n != viewers_rec["n"] and now - viewers_rec["t"] >= 10:
                            viewers_rec.update(n=n, t=now)
                            rec_event({"type": "viewers", "n": n}, ev)
                except Exception as ex:
                    log.debug("diváci: %s", ex)

            @client.on(LinkMicBattleEvent)
            async def _on_battle(ev: LinkMicBattleEvent):
                try:
                    bs = ev.battle_settings
                    anchors = {}
                    for w in ev.anchors_info or []:
                        u = getattr(w.value, "user", None) if w.value else None
                        if u is not None:
                            av = getattr(u, "avatar_thumb", None)        # 9. 12.: profilovka pro úvod duelu v overlayi
                            urls = list(getattr(av, "url_list", None) or []) if av else []
                            anchors[str(w.key)] = {"display_id": u.display_id, "nick": u.nick_name,
                                                   **({"avatar": urls[0]} if urls else {})}
                    data = {"type": "battle", "battle_id": str(ev.battle_id),
                            "action": getattr(ev.action, "name", str(ev.action)),
                            "start_ms": int(getattr(bs, "start_time_ms", 0) or 0) if bs else 0,
                            "duration": int(getattr(bs, "duration", 0) or 0) if bs else 0,
                            "end_ms": int(getattr(bs, "end_time_ms", 0) or 0) if bs else 0,
                            "anchors": anchors,
                            "scores": {str(w.key): int(w.value.hostscore) for w in ev.armies or [] if w.value},
                            "result": {str(k): {"score": int(v.score), "result": getattr(v.result, "name", str(v.result))}
                                       for k, v in (ev.battle_result or {}).items()},
                            # série výher v řadě, jak ji počítá TikTok („WIN x8“)
                            "combo": {str(k): int(v.combo_count) for k, v in (ev.battle_combo_v2 or {}).items()}}
                    rec_event(data, ev)
                    top = {str(w.key): army_top(w.value) for w in ev.armies or [] if w.value}
                    feed("battle", {**data, "top": {k: v for k, v in top.items() if v}}, ev)
                    action = getattr(ev.action, "name", str(ev.action))
                    battle_track(data, final=action == "FINISH" or "CUT_SHORT" in action, cut_short="CUT_SHORT" in action)
                    if data["end_ms"] and data["battle_id"] in state["battles"]:
                        state["battles"][data["battle_id"]]["end_ms"] = data["end_ms"]
                    live_battle(data["battle_id"], finished=action == "FINISH" or "CUT_SHORT" in action)
                    label = {"OPEN": "Duel ZAČAL", "ACCEPT": "Duel ZAČAL", "FINISH": "Duel SKONČIL",
                             "LINK_MIC_BATTLE_BATTLE_ACTION_CUT_SHORT": "Duel SKONČIL (předčasně)"}.get(action,
                                                                                                  f"Duel: {action}")
                    who = ", ".join("@" + a["display_id"] for a in anchors.values())
                    log.info("@%s: %s%s", streamer, label, f" ({who})" if who else "")
                except Exception as ex:
                    log.warning("@%s: událost bitvy se nepodařilo zpracovat: %s", streamer, ex)

            @client.on(LinkMicArmiesEvent)
            async def _on_armies(ev: LinkMicArmiesEvent):
                try:
                    scores = {str(k): int(v.hostscore) for k, v in (ev.armies or {}).items()}
                    rec_event({"type": "score", "battle_id": str(ev.battle_id), "scores": scores}, ev)
                    if not scores:
                        # 2. 12.: ligový zápas / trojduel (Adél + 2) – armies chodí prázdné (693× za zápas), skóre musí
                        # být jinde (team_armies, fuzzy_display_config_v2, enigma_battle_extra_info…). Celou zprávu
                        # uložit do záznamu, nejvýš 1× za 3 s, ať jde rozluštit.
                        now = time.time()
                        if now - state.get("armies_raw_at", 0) >= 3:
                            state["armies_raw_at"] = now
                            try:
                                d = ev.to_dict()
                                d.pop("common", None)
                                d.pop("giftIconImage", None)
                                js = json.dumps(d, ensure_ascii=False, default=str)
                                rec_event({"type": "armies_raw", "battle_id": str(ev.battle_id),
                                           **({"data": d} if len(js) <= 20000 else {"text": js[:20000]})}, ev)
                            except Exception as ex2:
                                log.debug("armies_raw: %s", ex2)
                    battle_track({"battle_id": str(ev.battle_id), "scores": scores})
                    if scores and live_st.get("battle_id") == str(ev.battle_id):
                        live_battle(str(ev.battle_id))
                    top = {str(k): army_top(v) for k, v in (ev.armies or {}).items()}
                    feed("score", {"battle_id": str(ev.battle_id), "scores": scores,
                                   "top": {k: v for k, v in top.items() if v}}, ev)
                except Exception as ex:
                    log.warning("@%s: skóre bitvy se nepodařilo zpracovat: %s", streamer, ex)

            asset_seen: set[tuple] = set()          # 3. 12.: animační balíček dárku zapsat jednou za vysílání

            def proto_dict(obj) -> object:
                """Část zprávy TikToku jako slovník (betterproto2) – prázdná / chybějící = None."""
                if obj is None:
                    return None
                for fn in ("to_dict", "to_pydict"):
                    f = getattr(obj, fn, None)
                    if f:
                        try:
                            d = f()
                            return d or None
                        except Exception:
                            pass
                return str(obj)[:4000] or None

            def rec_gift_asset(ev) -> None:
                """3. 12.: co TikTok posílá k animaci dárku (pole asset / gift_effect / primary_effect_id zprávy
                o daru) – jen čte zprávu, která už přišla. Podle toho se pak rozhodne, jestli jde do renderu dát
                originální animaci místo vlastního efektu."""
                key = (state["stream_id"], ev.gift.id)
                if key in asset_seen:
                    return
                asset_seen.add(key)
                data = {"type": "gift_asset", "gift_id": ev.gift.id, "gift": ev.gift.name,
                        "unit": int(ev.gift.diamond_count or 0),
                        "primary_effect_id": int(getattr(ev.gift, "primary_effect_id", 0) or 0)}
                for name in ("asset", "gift_effect", "asset_bundle", "effect_extra", "is_asset_bundle_gift",
                             "secondary_effect_info", "display_duration_ms"):
                    v = getattr(ev, name, None)
                    v = proto_dict(v) if not isinstance(v, (str, int, float, bool)) else v
                    if v not in (None, "", 0, False, {}, []):
                        data[name] = v
                for name in ("gift_resources", "gold_effect", "resource_id", "is_effect_befview"):
                    v = getattr(ev.gift, name, None)
                    v = proto_dict(v) if not isinstance(v, (str, int, float, bool)) and not isinstance(v, list) \
                        else ([proto_dict(x) if not isinstance(x, (str, int)) else x for x in v] if isinstance(v, list) else v)
                    if v not in (None, "", 0, False, {}, []):
                        data["gift_" + name] = v
                txt = json.dumps(data, ensure_ascii=False, default=str)
                if len(txt) > 60000:                        # pojistka proti obřím zprávám
                    data = {k: data[k] for k in ("type", "gift_id", "gift", "unit", "primary_effect_id")}
                    data["truncated"] = txt[:60000]
                rec_event(data, ev)

            @client.on(GiftEvent)
            async def _on_gift(ev: GiftEvent):
                if state["stream_id"] is None or ev.gift is None or ev.user is None:
                    return
                try:
                    rec_gift_asset(ev)
                except Exception as ex:
                    log.debug("animace dárku: %s", ex)
                store.donors.setdefault(streamer, set()).add(str(ev.user.id))   # od prvního daru i jeho komentáře
                try:                                        # pro overlay i průběh série (x1, x2, … x12)
                    rec_event({"type": "gift", "uid": str(ev.user.id), "user": ev.user.unique_id,
                               "nick": ev.user.nickname, "gift": ev.gift.name, "gift_id": ev.gift.id,
                               "count": max(int(ev.repeat_count or 1), 1), "unit": int(ev.gift.diamond_count or 0),
                               "streak": bool(ev.streaking)}, ev)
                    feed("gift", {"uid": str(ev.user.id), "user": ev.user.unique_id, "nick": ev.user.nickname,
                                  "av": avatar_url(ev.user), "gift": ev.gift.name, "gift_id": ev.gift.id,
                                  "img": gift_image_url(ev.gift), "count": max(int(ev.repeat_count or 1), 1),
                                  "unit": int(ev.gift.diamond_count or 0), "streak": bool(ev.streaking)}, ev)
                except Exception as ex:
                    log.debug("dar do událostí: %s", ex)
                # Streakovatelné dary (Rose…) chodí průběžně; počítá se až konec série,
                # který nese celkový repeat_count – jinak by se započítaly vícekrát.
                if ev.streaking:
                    return
                count = max(int(ev.repeat_count or 1), 1)
                msg_id = getattr(ev.common, "msg_id", 0) if ev.common else 0
                diamonds = count * int(ev.gift.diamond_count or 0)
                store.add_gift({
                    "stream_id": state["stream_id"], "streamer": streamer,
                    "user_id": str(ev.user.id), "unique_id": ev.user.unique_id,
                    "nickname": ev.user.nickname, "gift_id": ev.gift.id,
                    "gift_name": ev.gift.name, "count": count, "diamonds": diamonds,
                    "msg_id": str(msg_id) if msg_id else None,
                })
                log.info("@%s ← %s: %sx %s (%s 💎)", streamer, ev.user.unique_id,
                         count, ev.gift.name, diamonds)
                try:
                    store.add_avatar(str(ev.user.id), avatar_url(ev.user))
                    store.add_image("gift", ev.gift.id, gift_image_url(ev.gift))
                except Exception as ex:
                    log.debug("obrázky k daru: %s", ex)

            client.add_listener(LiveEndEvent, finish)
            client.add_listener(DisconnectEvent, finish)

            # 9. 12.: hlídač zaseknutého spojení – připojeno, ale od TikToku nepřišla žádná zpráva (ani počet
            # diváků, který chodí každých pár sekund) → upozornit na Telegram a připojit se znovu.
            async def stall_guard(state=state):
                limit = env_num("ALERT_STALL_MIN", 5) * 60     # 0 = vypnuto
                if not limit:
                    return
                while True:
                    await asyncio.sleep(30)
                    if not state["connected"]:
                        continue
                    last = state.get("last_msg") or state.get("connected_at") or time.time()
                    quiet = time.time() - last
                    if quiet < limit:
                        continue
                    log.warning("@%s: %.0f min bez zpráv od TikToku – spojení se zaseklo, připojuji znovu",
                                streamer, quiet / 60)
                    if not state.get("stalled"):
                        state["stalled"] = True
                        notify(f"⚠️ <b>Sběr se zasekl</b>\n@{tg_escape(streamer)} · {fmt_span(quiet)} nepřišla od "
                               f"TikToku žádná zpráva (ani dary) – připojuji se znovu")
                    STALLED.add(streamer)
                    try:
                        await client.disconnect()
                    except Exception as ex:
                        log.warning("@%s: odpojení po zaseknutí selhalo: %s", streamer, ex)
                    return

            close_pending = True
            guard = asyncio.create_task(stall_guard())
            try:
                await client.connect(fetch_live_check=False)   # blokuje do konce vysílání
            finally:
                guard.cancel()
            log.info("@%s: spojení ukončeno", streamer)
            health.live()                            # „dlouho bez LIVE“ se počítá od konce vysílání
            await finish()
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            for rec in (state["rec"], PARKED.pop(streamer, None)):
                if rec is not None and rec.proc is not None and rec.proc.returncode is None:
                    rec.proc.terminate()             # .ts zůstane přehratelný i bez dokončení
            raise
        except Exception as ex:  # TikTok občas změní API / sign server odmítne požadavek
            # 3. 12.: výpadek spojení (ReadTimeout, ConnectError…) není chyba cookie – dřív se mezi vysíláními sečetly
            # tři obyčejné timeouty kontroly „vysílá?“ → plané „Cookie nefunguje“ a anonymní sběr až do restartu
            name = type(ex).__name__
            network = isinstance(ex, (asyncio.TimeoutError, OSError)) or any(
                k in name for k in ("Timeout", "Connect", "Network", "Transport", "Protocol", "RemoteProtocol"))
            if use_session and not state["connected"] and not network:
                session_fails += 1
                auth_err = "Authenticated" in name or "session" in str(ex).lower() or "idc" in str(ex).lower()
                if auth_err or session_fails >= 3:
                    SESSION_OFF.add(streamer)
                    log.warning("@%s: přihlášení cookie se nepovedlo (%s: %s) – přepínám na anonymní sběr",
                                streamer, type(ex).__name__, str(ex)[:200])
                    notify(f"⚠️ <b>Cookie TikToku nefunguje</b>\n@{tg_escape(streamer)} – sběr běží anonymně "
                           f"(chybí ~20 % komentářů). Obnov <code>TIKTOK_SESSIONID</code> a "
                           f"<code>TIKTOK_TARGET_IDC</code> v .env a restartuj sběrač.\n"
                           f"<code>{tg_escape(type(ex).__name__)}</code>")
                    await asyncio.sleep(2)               # hned znovu, tentokrát anonymně
                    continue
            log.warning("@%s: %s: %s – zkusím znovu za %ss",
                        streamer, type(ex).__name__, ex, interval)
            had_error = True
            health.error(ex)
            try:
                await client.disconnect()
            except Exception:
                pass
            await finish()
            await asyncio.sleep(interval)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

async def run(usernames: list[str], interval: int) -> None:
    url, token = os.getenv("SUPABASE_URL"), (os.getenv("COLLECTOR_TOKEN") or "").strip() or None
    if token:   # sběrač u někoho jiného: veřejný klíč + token, secret klíč se nepoužije
        key = os.getenv("SUPABASE_PUBLISHABLE_KEY")
        if not url or not key:
            log.error("Chybí SUPABASE_URL nebo SUPABASE_PUBLISHABLE_KEY v .env (viz .env.example).")
            raise SystemExit(1)
    else:
        key = os.getenv("SUPABASE_SECRET_KEY")
        if not url or not key or key == "sb_secret_...":
            log.error("Chybí SUPABASE_URL a SUPABASE_SECRET_KEY (nebo COLLECTOR_TOKEN) v .env (viz .env.example).")
            raise SystemExit(1)
    if os.getenv("EULER_API_KEY"):
        from TikTokLive.client.web.web_settings import WebDefaults
        WebDefaults.tiktok_sign_api_key = os.getenv("EULER_API_KEY")

    global TELEGRAM
    TELEGRAM = Telegram.from_env()
    if TELEGRAM:
        log.info("Upozornění na Telegram zapnuto")
    rec_cfg = RecordConfig.from_env()
    if rec_cfg:
        log.info("Nahrávání videa zapnuto → %s (kvalita %s)%s", rec_cfg.out_dir, rec_cfg.quality,
                 f", hotová MP4 se přesunou do {rec_cfg.share_dir}" if rec_cfg.share_dir else "")
        if rec_cfg.youtube_dir:
            log.info("Příprava pro YouTube zapnuta → videa s overlayem + popis do %s", rec_cfg.youtube_dir)
        if rec_cfg.upload:
            log.info("Hotové záznamy se nahrají přes rclone na %s%s", rec_cfg.upload,
                     " – overlay vyrobí GitHub Actions" + (" (+ příprava pro YouTube)" if rec_cfg.youtube else "")
                     if rec_cfg.remote_overlay else "")
    store =Store(url, key, token)
    streamers = [norm(u) for u in usernames]
    try:
        token_name = await store.register(streamers)
    except RuntimeError as ex:
        if token and ("28000" in str(ex) or "42501" in str(ex)):
            log.error("Token sběrače nefunguje: %s – požádej vlastníka o nový token / povolení účtu.", ex)
            raise SystemExit(1)
        raise
    if token_name:
        log.info("Přihlášen tokenem jako sběrač „%s“", token_name)
    log.info("Hlídám: %s (kontrola každých %ss)", ", ".join("@" + s for s in streamers), interval)
    name = token_name or (os.getenv("COLLECTOR_NAME") or socket.gethostname() or "sběrač").strip()[:60]
    feed = [store.feed_writer()] if env_feed() else []
    if not feed:
        log.debug("Živé dění pro web (komentáře, dary, duely) vypnuto (LIVE_FEED=0)")
    async def resume_later() -> None:                    # nedokončené nahrávání z minula (restart, pád)
        await asyncio.sleep(30)
        try:
            await resume_uploads(rec_cfg, store)
        except Exception as ex:
            log.warning("Dohrání starých záznamů selhalo: %s", ex)

    resume = [resume_later()] if rec_cfg and rec_cfg.upload else []
    await asyncio.gather(store.writer(), store.image_worker(), store.comment_writer(), store.heartbeat(name, streamers, bool(rec_cfg)), *feed, *resume,
                         weekly_visits_report(store),
                         tikleap_check(store, streamers),
                         youtube_sync(store, norm(os.getenv("YOUTUBE_STREAMER") or streamers[0])),
                         og_worker(store, streamers[0]),
                         *(watch(s, store, interval, rec_cfg) for s in streamers))


def main() -> None:
    load_dotenv(Path(__file__).with_name(".env"))
    p = argparse.ArgumentParser(description="TikTok LIVE – sběr darů do Supabase")
    p.add_argument("usernames", nargs="*", help="účty k hlídání (nebo env STREAMERS=ucet1,ucet2)")
    p.add_argument("--interval", type=int, default=int(os.getenv("CHECK_INTERVAL", 60)),
                   help="jak často kontrolovat, jestli je účet LIVE (s)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--telegram-test", action="store_true",
                   help="ověří Telegram bota: vypíše TELEGRAM_CHAT_ID, nebo pošle zkušební zprávu")
    a = p.parse_args()
    if a.telegram_test:
        raise SystemExit(asyncio.run(telegram_test()))

    users = a.usernames or [u for u in os.getenv("STREAMERS", "").split(",") if u.strip()]
    if not users:
        p.error("zadej aspoň jeden účet")
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:                       # pythonw.exe (běh na pozadí) nemá konzoli
        handlers.append(logging.StreamHandler())
    if os.getenv("LOG_FILE"):                        # log do souboru, max 3× 5 MB
        from logging.handlers import RotatingFileHandler
        log_path = Path(os.getenv("LOG_FILE"))
        if not log_path.is_absolute():
            log_path = Path(__file__).with_name(log_path.name)
        handlers.append(RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, handlers=handlers or None,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not a.verbose:
        logging.getLogger("TikTokLive").setLevel(logging.WARNING)
    try:
        asyncio.run(run(users, a.interval))
    except KeyboardInterrupt:
        log.info("Ukončeno.")


if __name__ == "__main__":
    main()
