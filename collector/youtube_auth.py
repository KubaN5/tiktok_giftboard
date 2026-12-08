#!/usr/bin/env python3
"""
Jednorázové přihlášení ke YouTube → YOUTUBE_REFRESH_TOKEN
---------------------------------------------------------
Spusť na počítači s prohlížečem (stačí čistý Python 3, žádné balíčky):

    python youtube_auth.py client_secret.json
    (nebo bez souboru – vezme YOUTUBE_CLIENT_ID / _SECRET z .env vedle skriptu, jinak se zeptá)
    Na malině bez prohlížeče: adresu otevřeš na PC/mobilu a adresu z konce přihlášení vložíš zpět (8. 12.).

client_secret.json = stažený OAuth klient typu „Desktop app“ z Google Cloud Console.
Otevře se prohlížeč, přihlas se účtem, kterému patří kanál @Galeriehanby (u více kanálů vyber ten správný).
Skript vypíše název kanálu a tři hodnoty pro GitHub secrets / .env na malině.
Refresh token je tajný jako heslo – neposílej ho do chatu ani necommituj.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
# 8. 12.: + youtube (správa kanálu) – zařazení nahraného videa do playlistu (YOUTUBE_PLAYLIST); upload ani readonly na to nestačí
SCOPES = ("https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly "
          "https://www.googleapis.com/auth/youtube")


def load_client(argv: list[str]) -> tuple[str, str]:
    import os
    env_id, env_secret = (os.getenv("YOUTUBE_CLIENT_ID") or "").strip(), (os.getenv("YOUTUBE_CLIENT_SECRET") or "").strip()
    env_file = Path(__file__).with_name(".env")
    if len(argv) <= 1 and not (env_id and env_secret) and env_file.exists():   # 8. 12.: malina – údaje z .env
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            k, _, v = line.partition("=")
            v = v.split(" #")[0].strip().strip('"').strip("'")
            if k.strip() == "YOUTUBE_CLIENT_ID" and v:
                env_id = v
            elif k.strip() == "YOUTUBE_CLIENT_SECRET" and v:
                env_secret = v
    if len(argv) <= 1 and env_id and env_secret:
        print("Client ID a secret beru z .env.")
        return env_id, env_secret
    if len(argv) > 1:
        data = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        c = data.get("installed") or data.get("web") or data
        return c["client_id"], c["client_secret"]
    return input("Client ID: ").strip(), input("Client secret: ").strip()


def post(url: str, fields: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as ex:
        raise SystemExit(f"Google odmítl požadavek: HTTP {ex.code} {ex.read().decode(errors='replace')[:300]}")


def main() -> int:
    client_id, client_secret = load_client(sys.argv)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if q.get("state") != state:
                self.send_response(400)
                self.end_headers()
                return
            result.update(q)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            ok = "code" in q
            self.wfile.write(("<h2>" + ("Hotovo – vrať se do okna s příkazem." if ok else
                                        f"Přihlášení se nepovedlo: {q.get('error', '?')}") + "</h2>").encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPES,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    print("Otevírám prohlížeč. Kdyby se neotevřel, zkopíruj tuhle adresu:\n" + url + "\n")
    print("Google ukáže „Google tuto aplikaci neověřil“ → Pokročilé / Advanced → Přejít na … (nebezpečné) – "
          "je to tvoje vlastní aplikace.\n")
    import os
    headless = sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
    if headless:                                # 8. 12.: malina bez prohlížeče – adresu otevřít na PC/mobilu
        print("Tady není prohlížeč: adresu výše otevři na PC nebo mobilu a přihlas se. Na konci prohlížeč ukáže chybu\n"
              "„Nelze se připojit“ / „This site can’t be reached“ – to je v pořádku. Zkopíruj CELOU adresu z adresního\n"
              "řádku té chybové stránky (začíná http://127.0.0.1:…) a vlož ji sem.\n")
        pasted = input("Adresa: ").strip()
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(pasted).query))
        if q.get("state") != state:
            raise SystemExit("Adresa nepatří k tomuhle přihlášení (jiný state) – spusť skript znovu a vlož adresu z něj.")
        result.update(q)
    else:
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()
    server.timeout = 1                          # Ctrl+C na Windows zabere hned, ne až po další návštěvě
    deadline = time.monotonic() + 600
    try:
        while "code" not in result and "error" not in result:
            if time.monotonic() > deadline:
                raise SystemExit("Za 10 minut nepřišla odpověď z prohlížeče – spusť skript znovu.")
            server.handle_request()
    except KeyboardInterrupt:
        raise SystemExit("Přerušeno (Ctrl+C). Pokud prohlížeč ukázal „Přístup zablokován“, aplikace je ještě v režimu "
                         "Testing – v Google Cloud: Audience → Publish app, pak skript spusť znovu.")
    finally:
        server.server_close()
    if "error" in result:
        raise SystemExit(f"Přihlášení zrušeno / odmítnuto: {result['error']}")

    tok = post(TOKEN_URL, {"client_id": client_id, "client_secret": client_secret, "code": result["code"],
                           "code_verifier": verifier, "grant_type": "authorization_code",
                           "redirect_uri": redirect})
    refresh = tok.get("refresh_token")
    if not refresh:
        raise SystemExit("Google nevrátil refresh token – odeber aplikaci na myaccount.google.com/permissions "
                         "a spusť skript znovu.")
    req = urllib.request.Request("https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
                                 headers={"Authorization": f"Bearer {tok['access_token']}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            items = json.loads(r.read()).get("items") or []
    except urllib.error.HTTPError:
        items = []
    if items:
        sn = items[0]["snippet"]
        print(f"✅ Přihlášeno ke kanálu: {sn.get('title')} ({sn.get('customUrl', '')}, id {items[0]['id']})")
    else:
        print("⚠️ Účet nemá YouTube kanál (nebo jsi vybral jiný) – zkontroluj, že jde o @Galeriehanby.")
    print("\nVlož do GitHub (Settings → Secrets and variables → Actions → New repository secret)"
          " a stejné řádky do .env na malině:\n")
    print(f"YOUTUBE_CLIENT_ID={client_id}")
    print(f"YOUTUBE_CLIENT_SECRET={client_secret}")
    print(f"YOUTUBE_REFRESH_TOKEN={refresh}")
    print("\nTyhle hodnoty jsou tajné – neposílej je do chatu ani je necommituj.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
