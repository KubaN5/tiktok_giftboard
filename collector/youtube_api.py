"""
Nahrávání na YouTube přes YouTube Data API v3 (od 6. 12. 2026)
--------------------------------------------------------------
Od 2. 11. 2026 YouTube už nezamyká videa z neověřených API projektů jako soukromá, takže sběrač může
hotová videa s overlayem (a Shorts) nahrát sám. Používá jen httpx (žádná knihovna Googlu).

Přístup ke kanálu (proměnné prostředí – GitHub secrets / .env na malině, NIKDY do repa ani do chatu):
    YOUTUBE_CLIENT_ID       OAuth klient typu „Desktop app“ z Google Cloud Console
    YOUTUBE_CLIENT_SECRET   jeho tajný klíč
    YOUTUBE_REFRESH_TOKEN   jednorázově z: python youtube_auth.py

Funkce:
    YouTube.from_env()                       → None, když přístup není nastavený
    await yt.upload(soubor, název, popis, "unlisted")   → ID videa (resumable upload po 64 MB, navazuje po výpadku)
    await yt.set_thumbnail(id, jpeg_bytes)   → vlastní miniatura (kanál musí být ověřený telefonem)
    await yt.add_to_playlist(id, "název nebo ID")  → zařazení do playlistu (8. 12.; potřebuje oprávnění youtube)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path

import httpx

log = logging.getLogger("collector")

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
THUMB_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
API_URL = "https://www.googleapis.com/youtube/v3"
CHUNK = 64 * 1024 * 1024            # násobek 256 KiB (podmínka YouTube)
PRIVACY = ("private", "unlisted", "public")
CATEGORY_ENTERTAINMENT = "24"


def yt_tags() -> list[str]:
    """9. 12.: štítky videa z YOUTUBE_TAGS (oddělené čárkou). „Výchozí nastavení nahrávání“ v YouTube Studiu
    platí jen pro nahrávání přes web, ne přes API – proto je posíláme sami. YouTube dovolí celkem 500 znaků."""
    tags, total = [], 0
    for t in (os.getenv("YOUTUBE_TAGS") or "").split(","):
        t = t.strip().strip('"').replace("<", "").replace(">", "")
        if not t:
            continue
        cost = len(t) + (2 if " " in t else 0) + (1 if tags else 0)   # YouTube počítá i uvozovky a čárky
        if total + cost > 500:
            break
        tags.append(t)
        total += cost
    return tags


class YouTubeError(Exception):
    """Chyba, kterou má smysl ukázat Jakubovi (česky, bez tajných údajů)."""


def privacy_from_env(value: str | None) -> str | None:
    """YOUTUBE_UPLOAD → private / unlisted / public, jinak None (= nenahrávat)."""
    v = (value or "").strip().lower()
    aliases = {"1": "unlisted", "on": "unlisted", "ano": "unlisted", "yes": "unlisted", "true": "unlisted",
               "neverejne": "unlisted", "neveřejné": "unlisted", "soukrome": "private", "soukromé": "private",
               "verejne": "public", "veřejné": "public"}
    v = aliases.get(v, v)
    return v if v in PRIVACY else None


PRIVACY_CZ = {"private": "soukromé", "unlisted": "neveřejné", "public": "veřejné"}


def parse_info(txt: Path) -> tuple[str, str]:
    """Název a popis z .txt vedle videa (formát z prepare_youtube / render_short)."""
    text = txt.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    if not text.startswith("NÁZEV:\n") or "\n\nPOPIS:\n" not in text:
        raise YouTubeError(f"{txt.name}: nečekaný formát (chybí NÁZEV / POPIS)")
    head, desc = text[len("NÁZEV:\n"):].split("\n\nPOPIS:\n", 1)
    cut = desc.rfind("\n\n---\n")
    if cut >= 0:
        desc = desc[:cut]
    return head.strip()[:100], desc.strip()[:5000]


class YouTube:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.transport = transport                      # testy: httpx.MockTransport
        self._token: str | None = None

    @classmethod
    def from_env(cls) -> "YouTube | None":
        vals = [(os.getenv(k) or "").strip() for k in
                ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")]
        if all(vals):
            return cls(*vals)
        if any(vals):
            log.warning("YouTube: vyplněná jen část z YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / "
                        "YOUTUBE_REFRESH_TOKEN – nahrávání vypnuto")
        return None

    def _client(self, timeout: float = 60) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self.transport)

    async def access_token(self, force: bool = False) -> str:
        if self._token and not force:
            return self._token
        async with self._client(30) as http:
            r = await http.post(TOKEN_URL, data={"client_id": self.client_id, "client_secret": self.client_secret,
                                                 "refresh_token": self.refresh_token,
                                                 "grant_type": "refresh_token"})
        if r.status_code != 200:
            err = ""
            try:
                err = r.json().get("error") or ""
            except ValueError:
                pass
            if err == "invalid_grant":
                raise YouTubeError("přihlášení ke YouTube vypršelo nebo bylo zrušeno – spusť znovu "
                                   "python youtube_auth.py a nový YOUTUBE_REFRESH_TOKEN vlož do secrets / .env "
                                   "(je aplikace v Google Cloud přepnutá na „In production“?)")
            raise YouTubeError(f"Google odmítl přihlášení (HTTP {r.status_code} {err})".strip())
        self._token = r.json()["access_token"]
        return self._token

    async def _auth(self, force: bool = False) -> dict:
        return {"Authorization": f"Bearer {await self.access_token(force)}"}

    async def upload(self, video: Path, title: str, description: str, privacy: str = "unlisted",
                     retries: int = 8, sleep=asyncio.sleep) -> dict:
        """Resumable upload. Vrací {"id", "privacy"} – privacy je to, co YouTube skutečně nastavil."""
        if privacy not in PRIVACY:
            raise YouTubeError(f"neznámá viditelnost {privacy!r}")
        total = video.stat().st_size
        meta = {"snippet": {"title": title[:100], "description": description[:5000],
                            "categoryId": CATEGORY_ENTERTAINMENT,
                            "defaultLanguage": "cs", "defaultAudioLanguage": "cs",
                            **({"tags": yt_tags()} if yt_tags() else {})},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True}}
        session = await self._start(meta, total)
        sent, attempt, delay = 0, 0, 5.0
        with video.open("rb") as f:
            while True:
                try:
                    if sent < total:
                        f.seek(sent)
                        chunk = f.read(CHUNK)
                        end = sent + len(chunk) - 1
                        headers = {**await self._auth(), "Content-Range": f"bytes {sent}-{end}/{total}",
                                   "Content-Type": "video/mp4"}
                        async with self._client(600) as http:
                            r = await http.put(session, content=chunk, headers=headers)
                    else:                               # všechno odesláno, jen se zeptat na výsledek
                        r = await self._status(session, total)
                except (httpx.TransportError, httpx.TimeoutException) as ex:
                    r, err = None, f"{type(ex).__name__}: {ex}"
                if r is not None and r.status_code in (200, 201):
                    data = r.json()
                    return {"id": data["id"], "privacy": (data.get("status") or {}).get("privacyStatus")}
                if r is not None and r.status_code == 308:      # kus přijat → pokračovat od Range
                    sent = self._next_byte(r)
                    attempt, delay = 0, 5.0
                    continue
                if r is not None and r.status_code == 401:      # token vypršel (dlouhý upload)
                    await self.access_token(force=True)
                elif r is not None and r.status_code not in (500, 502, 503, 504, 429):
                    raise YouTubeError(f"YouTube upload odmítl: {self._reason(r)}")
                err = self._reason(r) if r is not None else err
                attempt += 1
                if attempt > retries:
                    raise YouTubeError(f"upload se nepovedl ani po {retries} pokusech ({err})")
                log.info("YouTube: upload přerušen (%s) – navazuji za %.0f s", err, delay)
                await sleep(delay)
                delay = min(delay * 2, 300)
                try:
                    st = await self._status(session, total)
                    if st.status_code in (200, 201):
                        data = st.json()
                        return {"id": data["id"], "privacy": (data.get("status") or {}).get("privacyStatus")}
                    if st.status_code == 308:
                        sent = self._next_byte(st)
                    elif st.status_code == 404:          # relace zanikla → začít znovu
                        session, sent = await self._start(meta, total), 0
                except (httpx.TransportError, httpx.TimeoutException):
                    pass

    async def _start(self, meta: dict, total: int) -> str:
        for force in (False, True):
            async with self._client() as http:
                r = await http.post(UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"},
                                    json=meta, headers={**await self._auth(force),
                                                        "X-Upload-Content-Length": str(total),
                                                        "X-Upload-Content-Type": "video/mp4"})
            if r.status_code == 401 and not force:
                continue
            if r.status_code == 200 and r.headers.get("location"):
                return r.headers["location"]
            raise YouTubeError(f"YouTube nezahájil upload: {self._reason(r)}")
        raise YouTubeError("YouTube nezahájil upload (401)")

    async def _status(self, session: str, total: int) -> httpx.Response:
        async with self._client() as http:
            return await http.put(session, headers={**await self._auth(), "Content-Range": f"bytes */{total}"})

    @staticmethod
    def _next_byte(r: httpx.Response) -> int:
        rng = r.headers.get("range")                    # „bytes=0-12345“
        return int(rng.rsplit("-", 1)[1]) + 1 if rng else 0

    @staticmethod
    def _reason(r: httpx.Response) -> str:
        try:
            e = r.json().get("error") or {}
            if isinstance(e, dict):
                why = ", ".join(x.get("reason", "") for x in e.get("errors") or [] if x.get("reason"))
                return f"HTTP {r.status_code} {why or ''} {e.get('message', '')}".strip()
        except ValueError:
            pass
        return f"HTTP {r.status_code} {r.text[:200]}".strip()

    async def set_thumbnail(self, video_id: str, data: bytes, mime: str = "image/jpeg") -> None:
        for force in (False, True):
            async with self._client() as http:
                r = await http.post(THUMB_URL, params={"videoId": video_id, "uploadType": "media"},
                                    content=data, headers={**await self._auth(force), "Content-Type": mime})
            if r.status_code == 401 and not force:
                continue
            if r.status_code == 200:
                return
            if r.status_code == 403:
                raise YouTubeError("YouTube nedovolil vlastní miniaturu – kanál musí být ověřený telefonem "
                                   "(youtube.com/verify)" + f" [{self._reason(r)}]")
            raise YouTubeError(f"miniatura se nenastavila: {self._reason(r)}")


    async def _api(self, method: str, path: str, **kw) -> httpx.Response:
        for force in (False, True):
            async with self._client() as http:
                r = await http.request(method, f"{API_URL}/{path}", headers=await self._auth(force), **kw)
            if r.status_code != 401 or force:
                return r
        return r

    async def find_playlist(self, name: str) -> str:
        """ID playlistu kanálu podle názvu (velikost písmen, pomlčky a mezery nevadí); ID (PL…) vrátí rovnou."""
        name = name.strip()
        if re.fullmatch(r"(PL|UU|FL|OL)[\w-]{10,}", name):
            return name
        norm = lambda t: re.sub(r"\s+", " ", re.sub(r"[‐-―−]", "-", t or "")).strip().casefold()
        page, seen = None, []
        while True:
            r = await self._api("GET", "playlists", params={"part": "snippet", "mine": "true", "maxResults": 50,
                                                            **({"pageToken": page} if page else {})})
            if r.status_code != 200:
                raise YouTubeError(self._playlist_error(r))
            data = r.json()
            for it in data.get("items") or []:
                title = (it.get("snippet") or {}).get("title") or ""
                seen.append(title)
                if norm(title) == norm(name):
                    return it["id"]
            page = data.get("nextPageToken")
            if not page:
                break
        raise YouTubeError(f"playlist „{name}“ na kanálu není (playlisty: {', '.join(seen) or 'žádné'})")

    async def add_to_playlist(self, video_id: str, playlist: str) -> str:
        """Zařadí video na konec playlistu. Vrací ID playlistu."""
        pid = await self.find_playlist(playlist)
        r = await self._api("POST", "playlistItems", params={"part": "snippet"},
                            json={"snippet": {"playlistId": pid, "resourceId": {"kind": "youtube#video",
                                                                                 "videoId": video_id}}})
        if r.status_code not in (200, 201):
            raise YouTubeError(self._playlist_error(r))
        return pid

    async def set_privacy(self, video_id: str, privacy: str = "public") -> str:
        """14. 12.: změna viditelnosti (tlačítko „Zveřejnit“ v Telegramu). videos.update s part=status vynechané
        embeddable / publicStatsViewable / license nastaví na výchozí → pošle se celý současný status. Vrací
        předchozí viditelnost."""
        if privacy not in PRIVACY:
            raise YouTubeError(f"neznámá viditelnost {privacy!r}")
        r = await self._api("GET", "videos", params={"part": "status", "id": video_id})
        if r.status_code != 200:
            raise YouTubeError(f"video se nepodařilo načíst: {self._reason(r)}")
        items = r.json().get("items") or []
        if not items:
            raise YouTubeError("video na kanálu není (smazané?)")
        cur = items[0].get("status") or {}
        before = cur.get("privacyStatus") or ""
        if before == privacy:
            return before
        status = {k: cur[k] for k in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids",
                                      "containsSyntheticMedia") if k in cur}
        status["privacyStatus"] = privacy
        r = await self._api("PUT", "videos", params={"part": "status"}, json={"id": video_id, "status": status})
        if r.status_code != 200:
            why = self._reason(r)
            if r.status_code == 403 and ("insufficient" in why.lower() or "scope" in why.lower()):
                raise YouTubeError("přístup ke kanálu neumí měnit videa – spusť znovu python youtube_auth.py "
                                   "client_secret.json a 3 nové řádky přepiš v GitHub secrets i v .env na malině")
            raise YouTubeError(f"viditelnost se nezměnila: {why}")
        got = ((r.json().get("status") or {}).get("privacyStatus")) or privacy
        if got != privacy:
            raise YouTubeError(f"YouTube nechal video jako {PRIVACY_CZ.get(got, got)}")
        return before

    def _playlist_error(self, r: httpx.Response) -> str:
        why = self._reason(r)
        if r.status_code == 403 and ("insufficient" in why.lower() or "scope" in why.lower()):
            return ("přístup ke kanálu neumí playlisty – spusť znovu python youtube_auth.py client_secret.json "
                    "a 3 nové řádky přepiš v GitHub secrets i v .env na malině")
        return f"playlist: {why}"


def watch_url(video_id: str, short: bool = False) -> str:
    return f"https://youtube.com/shorts/{video_id}" if short else f"https://youtu.be/{video_id}"


def studio_url(video_id: str) -> str:
    return f"https://studio.youtube.com/video/{video_id}/edit"


def thumb_map_name(video_id: str) -> str:
    """Soubor na Drivu (<cíl>/_youtube/<id>.json) se seznamem kandidátů na miniaturu – čte ho malina po klepnutí."""
    return f"_youtube/{video_id}.json"


def thumb_map(files: list[str], title: str) -> str:
    return json.dumps({"thumbs": files, "title": title}, ensure_ascii=False)


def sync_map_name(video_id: str) -> str:
    """<cíl>/_youtube/<id>.sync.json = jak čas vysílání odpovídá času ve videu (malina ho zapíše do databáze)."""
    return f"_youtube/{video_id}.sync.json"


def publish_map_name(video_id: str) -> str:
    """<cíl>/_youtube/<id>.publish.json = hlavní video + jeho Shorts (tlačítko „Zveřejnit vše“, obslouží malina)."""
    return f"_youtube/{video_id}.publish.json"


def publish_buttons(video_id: str, shorts: int = 0, short: bool = False) -> dict:
    """14. 12.: tlačítka pod zprávou o nahraném videu (callback ytp:<id> = jen toto video, ytpa:<id> = i jeho Shorts)."""
    row = [{"text": "🌍 Zveřejnit" if short or not shorts else "🌍 Zveřejnit video", "callback_data": f"ytp:{video_id}"}]
    if shorts and not short:
        row.append({"text": f"🌍 Zveřejnit vše (+{shorts} Shorts)", "callback_data": f"ytpa:{video_id}"})
    return {"inline_keyboard": [row]}


async def _selftest(privacy: str) -> int:
    """python youtube_api.py --test: 5s zkušební video (ffmpeg) → YouTube; ověří přístup i to, že video není zamčené."""
    import shutil
    import subprocess
    import tempfile
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    yt = YouTube.from_env()
    if yt is None:
        print("❌ Chybí YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN")
        return 1
    ffmpeg = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not ffmpeg:
        print("❌ Chybí ffmpeg")
        return 1
    with tempfile.TemporaryDirectory() as d:
        video = Path(d) / "test.mp4"
        subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=5",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", str(video)], check=True)
        try:
            await yt.access_token()
            print("✅ Přihlášení ke YouTube funguje")
            res = await yt.upload(video, "Test uploadu – Galerie hanby (smazat)",
                                  "Zkušební video z GitHub Actions, klidně ho smaž.", privacy)
        except YouTubeError as ex:
            print(f"❌ {ex}")
            return 1
    print(f"✅ Nahráno: {watch_url(res['id'])}  ·  Studio: {studio_url(res['id'])}")
    got = res.get("privacy")
    if got == privacy:
        print(f"✅ Viditelnost {PRIVACY_CZ.get(got, got)} = jak jsme chtěli – zámek neověřených projektů neplatí")
    else:
        print(f"⚠️ Chtěli jsme {PRIVACY_CZ.get(privacy, privacy)}, YouTube nastavil {PRIVACY_CZ.get(got, got)}")
    print("Zkontroluj za pár minut i v YouTube Studiu (zámek může přijít až po zpracování) a test video smaž.")
    return 0


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == "--test":
        sys.exit(asyncio.run(_selftest(privacy_from_env(sys.argv[2] if len(sys.argv) > 2 else "unlisted")
                                       or "unlisted")))
    print("Použití: python youtube_api.py --test [unlisted|private|public]")
