"""Zkušební sběr komentářů z PŘIHLÁŠENÉHO účtu – porovnání s anonymním sběračem.

Spuštění (vedle běžícího sběrače, třeba v jeho kontejneru):
    TIKTOK_SESSIONID=... TIKTOK_TARGET_IDC=eu-ttp2 python chat_probe.py a_d_e_ll_o_ff_i_c_i_a_l_ /recordings/probe.jsonl

Cookie sessionid a tt-target-idc se vezmou z prohlížeče, kde je přihlášený VEDLEJŠÍ účet.
Pozor: knihovna TikTokLive posílá sessionid i na podpisový server (Euler Stream). Používej jen vedlejší účet.
Zapisuje řádky {"t", "user", "nick", "text"}; čeká, až účet začne vysílat, a po konci vysílání skončí."""
import asyncio
import json
import os
import sys
import time


async def main(streamer: str, out_path: str) -> None:
    from TikTokLive import TikTokLiveClient
    from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent, LiveEndEvent

    sid = os.getenv("TIKTOK_SESSIONID", "").strip()
    idc = os.getenv("TIKTOK_TARGET_IDC", "").strip()
    if not sid or not idc:
        sys.exit("Chybí TIKTOK_SESSIONID nebo TIKTOK_TARGET_IDC")
    # knihovna to bez výslovného souhlasu zablokuje (sessionid jde na podpisový server)
    os.environ.setdefault("WHITELIST_AUTHENTICATED_SESSION_ID_HOST", "tiktok.eulerstream.com")
    out = open(out_path, "a", encoding="utf-8")
    count = 0

    while True:
        client = TikTokLiveClient(unique_id="@" + streamer)
        client.web.set_session(sid, idc)
        done = asyncio.Event()

        @client.on(ConnectEvent)
        async def on_connect(_):
            print(time.strftime("%H:%M:%S"), "připojeno (přihlášeně)", flush=True)

        @client.on(CommentEvent)
        async def on_comment(ev: CommentEvent):
            nonlocal count
            u = ev.user
            out.write(json.dumps({"t": time.time(), "user": getattr(u, "unique_id", ""),
                                  "nick": getattr(u, "nickname", ""), "text": ev.content},
                                 ensure_ascii=False) + "\n")
            out.flush()
            count += 1

        @client.on(LiveEndEvent)
        async def on_end(_):
            done.set()

        @client.on(DisconnectEvent)
        async def on_disc(_):
            print(time.strftime("%H:%M:%S"), f"odpojeno, komentářů zatím {count}", flush=True)

        try:
            if not await client.is_live():
                await asyncio.sleep(60)
                continue
            await client.connect()      # vrátí se po odpojení
        except Exception as e:          # síť, TikTok – zkusit znovu
            print(time.strftime("%H:%M:%S"), "chyba:", repr(e)[:300], flush=True)
            await asyncio.sleep(30)
            continue
        if done.is_set():
            print(f"Vysílání skončilo, komentářů {count} → {out_path}")
            return
        await asyncio.sleep(5)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1], sys.argv[2]))
