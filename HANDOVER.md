# Předávací protokol – TikTok Giftboard

Stav k 23. 11. 2026. Tento soubor je určený Claudovi (i Jakubovi) na začátek nového vlákna: co projekt je, kde co běží, co je hotové a na co si dát pozor.

## Účel
Osobní aplikace pro Jakuba. TikTok ukazuje žebříček dárců jen pro aktuální LIVE. Tahle aplikace sbírá dary
ze **všech vysílání** sledovaného účtu a skládá z nich dlouhodobý žebříček (celkem / 30 dní / 7 dní / 24 h /
poslední LIVE / konkrétní vysílání).

Sledovaný účet: **`a_d_e_ll_o_ff_i_c_i_a_l_`**. Komunikace s Jakubem: česky.

## Architektura
```
TikTok LIVE ──(WebSocket, knihovna TikTokLive)──► collector/tracker.py (Python, běží nepřetržitě)
                                                     │ PostgREST, secret klíč (service_role)
                                                     ▼
                                               Supabase Postgres
                                                     │ RPC (jen čtení), publishable klíč
                                                     ▼
                                        web/index.html na Netlify
```
Sběrač **nemůže běžet na Netlify** (Functions mají časový limit, spojení s LIVE trvá hodiny).

## Kde co je
| Co | Hodnota |
|---|---|
| GitHub | `KubaN5/tiktok_giftboard` (veřejné, větev `main`) |
| Supabase | org „Tiktok“, projekt `rkyewweuirnnzrfpazbf`, eu-west-1, URL `https://rkyewweuirnnzrfpazbf.supabase.co` |
| Supabase publishable klíč (veřejný, pro web) | `sb_publishable_sqHEZ6m0Wi-9Ae5vbhlZQQ_aGTFKzvP` |
| Supabase secret klíč | jen v `collector/.env` na Jakubově PC – **nikdy ho nečíst, nežádat do chatu ani necommitovat** |
| Netlify | tým `kuba-kuban5` (Free), projekt `tiktok-giftboard`, site id `f65d4943-30a6-4c84-a364-26c68c4243cc` |
| Web | https://galeriehanby.netlify.app – chráněno přihlášením do Netlify týmu (Visitor access / SSO), `?u=ucet` otevře účet |
| Netlify env proměnné | `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` (scope/context nastavovat nejde – Free plán vrací 403) |
| Sběrač | Jakubovo Windows PC: `C:\Users\Admin\Documents\tiktok\tiktok_giftboard\collector` |
| Návod pro Windows | Claude Doc „TikTok Giftboard – nasazení sběrače na Windows“ – https://claude.ai/artifact/Bhh615fNUiohb6xJnQjvJM |

## Struktura repa
| Cesta | Obsah |
|---|---|
| `supabase/schema.sql` | celé schéma, idempotentní (tabulky, RLS, granty, RPC funkce) |
| `collector/tracker.py` | sběrač: hlídání LIVE, zápis darů do Supabase přes frontu s retry, volitelné nahrávání videa |
| `collector/start.bat` + `start.ps1` | Windows: založí `.venv`, nainstaluje závislosti, spustí |
| `collector/install-task.ps1` | Windows Plánovač úloh (po přihlášení, `pythonw.exe`, restart při pádu); `-Remove` odebere |
| `collector/start.sh`, `Dockerfile`, `docker-compose.yml`, `tiktok-collector.service` | Raspberry Pi / Linux |
| `collector/render_job.py` + `.github/workflows/overlay.yml` | výroba overlaye v GitHub Actions z fronty na Google Drivu (Raspberry) |
| `collector/constraints.txt` | `pip<26`, `setuptools<81`, `packaging<26` (přes `PIP_CONSTRAINT`) |
| `collector/.env.example` | šablona `.env` (URL a účet předvyplněné) |
| `web/index.html` | statická stránka žebříčku, volá RPC přes `fetch` (žádná knihovna) |
| `scripts/build-config.sh` + `netlify.toml` | Netlify build vygeneruje `web/config.js` z env proměnných, publish `web/`; `ignore` = build jen při změně `web/`, `scripts/` nebo `netlify.toml` (od 29. 11., šetří kredity) |

## Databáze
- `streamers(name pk)` – sledované účty (web je bere odsud).
- `streams(id, streamer, room_id, started_at, ended_at)`, unique `(streamer, room_id)`; `ended_at null` = právě LIVE.
- `gifts(id, stream_id, streamer, ts, user_id, unique_id, nickname, gift_id, gift_name, count, diamonds, msg_id unique)`.
- `collectors(name pk, started_at, last_seen, streamers[], live[], recording[], record_enabled)` – heartbeat sběračů
  (sběrač upsertuje každých 30 s; `name` = `COLLECTOR_NAME` nebo hostname PC).
- RPC pro web (SECURITY DEFINER, execute pro anon): `list_streamers()`, `list_streams(p_streamer)`,
  `leaderboard(p_streamer, p_period, p_stream_id, p_limit)`, `collector_status()` (online = heartbeat < 2 min).
- Zabezpečení: RLS zapnuté bez politik → anon tabulky přímo nečte ani nezapisuje (ověřeno). Advisor hlásí
  „SECURITY DEFINER executable by anon“ – je to záměr.
- `service_role` potřebuje explicitní granty (tento projekt je nepřiděluje automaticky).
- Migrace: `init_gift_leaderboard`, `gifts_msg_id_dedup`, `grant_service_role`, `collector_heartbeat`, `collector_tokens`.

## Logika sběrače (důležité detaily)
- Dárce se páruje podle `user_id` (interní TikTok ID) → přejmenování účtu nerozbije součty; web ukazuje poslední známý @handle.
- Streakovatelné dary (Rose…) se počítají až na konci série (`ev.streaking == False`), `diamonds = repeat_count × gift.diamond_count`.
- `msg_id` (z `ev.common.msg_id`) + unique v DB + upsert `on_conflict=msg_id, ignore-duplicates` → dva souběžné
  sběrače (PC + Raspberry při přepnutí) nezapočítají dar dvakrát.
- Dary jdou přes `asyncio.Queue`, zápis po dávkách, při výpadku Supabase exponenciální retry (max 60 s).
- Konfigurace z `collector/.env`: `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, `STREAMERS`, `CHECK_INTERVAL`,
  `EULER_API_KEY` (volitelné, při `SignatureRateLimitError`), `LOG_FILE` (log do souboru, rotace 3× 5 MB).
- Nové klíče `sb_secret_…`/`sb_publishable_…` se posílají jen v hlavičce `apikey`; `Authorization: Bearer` jen u legacy JWT (`eyJ…`).

## Aktuální stav
- [x] Supabase schéma nasazené a otestované (RPC, RLS, dedup, granty service_role).
- [x] Web nasazený. Hlavička webu: „Galerie hanby – Shopaholic Adel“ (commit `e7e411e`).
- [x] Netlify blokoval buildy z gitu („Unrecognized Git contributor“ – Free plán u soukromého repa pouští jen commity
  člena týmu s propojeným GitHubem). Vyřešeno 23. 11.: repo `KubaN5/tiktok_giftboard` je **veřejné** → každý push do `main`
  se nasadí sám (ověřeno commitem `5bc94be`). Repo proto nesmí obsahovat tajné klíče (secret klíč je jen v `collector/.env`).
- [x] Sběrač na Windows PC nainstalovaný a spuštěný, spojení se Supabase funguje („Hlídám: …“).
- [ ] **Neověřeno na skutečném LIVE** – první vysílání účtu ukáže, jestli TikTokLive 7.0.1 a sign server fungují.
- [ ] Běh na pozadí přes `install-task.ps1` zatím nezaregistrovaný.
- [ ] Přechod na Raspberry Pi (Docker) – plánovaný později; postup v README a v návodu.
- [ ] Otevřená otázka v návodu: stačí běh po přihlášení, nebo má běžet i po odhlášení (pak služba)?

## Poučení z nasazení (ať se to neopakuje)
- **Windows PowerShell 5.1** čte `.ps1` bez BOM jako ANSI → čeština rozbije parser. `.ps1` držet **ASCII + UTF-8 BOM + CRLF** (`.gitattributes`).
- Jakub měl **Python 3.12.0b4** (beta z 2023; `winget install` ji považoval za nainstalovanou). Beta má chybu v possessive
  regex kvantifikátorech → `packaging` 26.x padá na `InvalidVersion: '0.dev0'` (i pip 26). Teď má stabilní Python;
  `constraints.txt` nechán jako pojistka.
- `protobuf3-to-dict` nemá wheel → staví se ze sdist; skripty ho instalují s `--no-build-isolation`.
- Supabase projekt nepřiděluje práva k tabulkám rolím `anon`/`service_role` automaticky → granty explicitně ve schématu.
- Netlify přes MCP: založení projektu a env proměnné jdou; deploy příkazem `npx @netlify/mcp` z workspace je blokovaný
  oprávněním → nasazuje se přes propojení s GitHubem. Na iPhonu OAuth GitHubu nevrátí výsledek do původní záložky – pomohlo obnovit stránku.
- Z workspace Claude nedosáhne na `*.supabase.co`, `netlify.app` ani TikTok (síťový allowlist) – testovat přes Supabase MCP (`execute_sql` v transakci s `rollback`) a lokální Postgres.

## Jak pracovat dál
- Změny kódu: upravit v repu, commit + push do `main` (web se nasadí sám). Jakub pak na PC: `git pull`, a pokud se měnil sběrač,
  restart (`.\start.bat`, nebo Stop/Start úlohy „TikTok Gift Collector“). Při změně závislostí:
  `.\.venv\Scripts\python.exe -m pip install -c constraints.txt -U -r requirements.txt`.
- Změny DB: `apply_migration` přes Supabase MCP **a** stejnou změnu do `supabase/schema.sql` (musí zůstat idempotentní); pak `get_advisors`.
- Kontrola nasazení webu: Netlify MCP `get-project` → `currentDeploy`, příp. `get-deploy-for-site`.
- Jakubovy chyby posílá jako screenshot z PowerShellu; log: `Get-Content .\collector.log -Tail 30`.

## Sběrače u jiných lidí – tokeny (od 23. 11. 2026)
- Cizí sběrač nemá secret klíč: v `.env` má `COLLECTOR_TOKEN` + veřejný `SUPABASE_PUBLISHABLE_KEY` a zapisuje jen přes RPC
  `collector_register / collector_open_stream / collector_close_stream / collector_close_streamer / collector_heartbeat / collector_add_gifts`
  (SECURITY DEFINER, execute jen pro `anon`). Každá ověří token přes `_collector_auth` (není veřejná).
- Tabulka `collector_tokens(name pk, token_hash sha256, streamers[] null = libovolný, revoked_at)`, RLS bez politik.
  Správa jen jako vlastník: `create_collector_token(name, streamers)` (vrátí token `gbc_…` jen jednou),
  `revoke_collector_token(name)`. Jméno na webu = jméno tokenu (ne `COLLECTOR_NAME`).
- `gifts.collector` = jméno tokenového sběrače (u sběrače vlastníka `null`) → `delete from gifts where collector = '…'`.
- `collector_add_gifts`: max 500 v dávce, dar jen k vysílání povoleného účtu, `ts` nesmí být v budoucnu, duplicitní `msg_id` se přeskočí.
- Migrace `collector_tokens`, `collector_close_streamer`. Sběrač při startu a po každém LIVE uzavře visící vysílání, jakmile účet nevysílá (výpadek sítě při konci LIVE). Otestováno: lokální Postgres + Supabase (jako `anon`, v transakci s rollbackem) a sběrač
  v režimu s tokenem proti mocku PostgREST. Na skutečném PC u druhého člověka zatím ne.

## Překryvná vrstva do videa (od 23. 11. 2026)
- Recorder zapisuje při `RECORD=1` do `recordings/<účet>/<base>.events.jsonl` (JSON na řádek, `t` = epoch PC):
  `meta`, `owner` (id hostitelky z room info), `part` (čas spuštění ffmpeg = čas 0 dílu), `gift` (každá zpráva vč.
  `streak` pro průběh série), `comment`, `battle` (LinkMicBattleEvent: action OPEN/FINISH…, start_ms, duration,
  anchors, scores, result), `score` (LinkMicArmiesEvent: hostscore podle anchor id); `st` = čas serveru TikTok (ms).
- `collector/overlay.py`: ASS titulky (libass) + `ffmpeg -filter_complex … -c:v libx264` → `<video>_overlay.mp4`. Volby
  `--start/--duration` (ukázka), `--frame` (PNG), `--delay`, `--from-db` (dary ze Supabase pro staré záznamy),
  `--alltime` (celkový žebříček před vysíláním), `--ass-only`. `overlay.bat` = přetažení MP4. `RECORD_OVERLAY=1` → po vysílání automaticky (BELOW_NORMAL priorita,
  jedno video po druhém, výsledek do `RECORD_SHARE_DIR`).
- Přezdívky: NFKC + vyhození emoji (font je nemá). Naše strana v bitvě: `owner` → display_id v anchors → heuristika.
- **Rozvržení 1920×1080 (od 29. 11. 2026, jako přehrávač na webu):** vlevo panel „Top dárci vysílání“ (průběžně
  po každém dokončeném daru, 9 řádků) + „Celkově – top 3“ s tituly RICO / PONGO / CHARLEY; uprostřed sloupec s videem
  (9:16 na celou výšku); vpravo panel „Komentáře“ (nové dole, starší se posouvají nahoru a nahoře plynule mizí).
  Ve videu zůstává pruh duelu, bubliny darů (vlevo dole), velké dary a vodoznak `OVERLAY_WATERMARK`
  (výchozí galeriehanby.netlify.app, prázdné = vypnuto). Geometrie v `Geo`, skládání `compose_graph()` (filter_complex:
  pozadí `color` → video `overlay` → výřezy → `ass`).
- **Co-host / duel:** `detect_crops()` projde jen klíčové snímky (`-skip_frame nokey` + cropdetect, rychlé i u 2 h)
  a najde úseky s černými pruhy (≥ `MIN_CROP` 6 s, okna svisle na středu); místo videa se ukáže výřez s okny roztažený
  na šířku sloupce (`overlay` s `enable='between(t,…)'`, nejvýš `MAX_CROPS` různých výřezů). Hranice ± rozestup
  klíčových snímků, konec úseku = poslední snímek s pruhy + 0,5 s (radši chvíli pruhy než přiblížený obraz jedné osoby).
  Pruh duelu se kreslí přes horní okraj výřezu. Riziko: tmavá scéna se světlým středem by se mohla splést s co-hostem.
- **Celkové top 3:** `Store.alltime_before()` = RPC `leaderboard` all (limit 150) mínus totéž pro `p_stream_id`;
  `render_overlays` ho uloží do `<base>.alltime.json` a předá `--alltime`; v Actions jde v úloze (`"alltime"` v JSON
  fronty, `JobStore.alltime_before`). Overlay přičítá dary z událostí (klíč `uid` = `gifts.user_id`). Bez dat se oddíl
  nekreslí a žebříček vysílání má 10 řádků. **Na ostrém LIVE zatím neověřeno.**
- Výstup má ~2× víc pixelů než dřív → výroba v Actions zhruba 1,5–2× delší. Díly jednoho vysílání mají vždy 1920×1080
  (`--size` sjednocuje jen rozměr zdrojového obrazu) → spojení `-c copy` funguje dál.
- Otestováno jen s ukázkovými daty (skutečné dary + vymyšlené komentáře/bitva). **Komentáře a bitvy z ostrého LIVE zatím
  neověřené** – parsování LinkMic zpráv v TikTokLive 7.0.1 může selhat (viz HashtagNamespace).

## Výpadky sběru (od 23. 11. 2026)
- Tabulka `coverage(collector, streamer, stream_id, started_at, last_seen)` – plní ji trigger `trg_track_coverage` na
  `collectors` (každý heartbeat s účtem v `live` prodlouží úsek; > 90 s bez heartbeatu = nový úsek). Funguje pro oba typy sběračů.
- `streams.room_started_at` (create_time z room info, sběrač po připojení přes `set_room_start` / `collector_room_start`)
  → vidět i výpadek na začátku; `streams.end_uncertain` + `_close_streamer`: visící vysílání se uzavře k poslednímu
  zachycenému okamžiku (+15 s). Vlastník: RPC `close_streamer` (service_role), token: `collector_close_streamer`.
- Web: RPC `stream_coverage(p_streamer, p_limit)` → u každého vysílání `total_seconds`, `missing_seconds`, `gaps`
  (≥ 60 s); karta „Výpadky sběru“ s časovou osou, ⚠️ ve výběru vysílání a upozornění nad žebříčkem. Migrace `collector_coverage`.
- Karta i upozornění se řídí filtrem: konkrétní vysílání / Poslední LIVE = detail jednoho vysílání; 24 h / 7 dní /
  30 dní / Celkem = souhrn za období (vysílání zasahující do období, bráno celé) + jen vysílání s výpadkem, ostatní
  sbalená v `<details>`. Web načítá `p_limit: 2000` a filtruje období v prohlížeči (strop funkce 2000, migrace
  `stream_coverage_limit_2000`).

## Odhad výdělku v Kč (od 23. 11. 2026)
- Jen web: `USD_PER_COIN = 0.005` × kurz USD/CZK (`api.frankfurter.dev`, záložně 22,35) – dlaždice „Výdělek ≈“
  a „≈ X Kč“ pod mincemi u každého dárce (na webu 🪙 „Mincí“, do 23. 11. ikona 💎). `diamonds` v DB = cena daru v mincích (`gift.diamond_count`).
- Žebříček: web ukazuje po 50 dárcích (tlačítko „Zobrazit dalších 50“, počet rozbalených drží i obnovení po 10 s),
  pole „Hledat dárce“ volá `leaderboard(..., p_search)` (pořadí zůstává celkové, max 50 výsledků). Součty nahoře
  (mince, Kč, dárců, max pro šířku pruhu) počítá `leaderboard_totals(p_streamer, p_period, p_stream_id)` ze všech darů.
  Strop `leaderboard` p_limit 5000. Migrace `leaderboard_search_and_totals` (stará 4parametrová verze dropnutá).

## Stav sběrače na webu (od 23. 11. 2026)
- Sběrač: `Store.heartbeat()` každých 30 s (globální množiny `LIVE`, `RECORDING`); chyba se loguje jen jednou, ne každých 30 s.
- Web: štítky v hlavičce (`#collectors`) – zelený „online · čeká na LIVE / sbírá LIVE / ⏺ nahrává“, červený „offline · před X“.
  Při chybě RPC se štítky jen schovají, žebříček běží dál. Sběrače starší než 30 dní se nezobrazují.

## Nahrávání videa (od 23. 11. 2026)
- `RECORD=1` v `collector/.env` → třída `Recorder` v `tracker.py` po `ConnectEvent` načte `client.web.fetch_room_info()`,
  vybere FLV URL podle `RECORD_QUALITY` a spustí **vlastní ffmpeg subprocess** (`-c copy -f mpegts` → `.ts`).
- Vestavěný `client.web.fetch_video_data` z TikTokLive záměrně nepoužitý: zastavuje ffmpeg přes `os.kill(SIGTERM)`,
  což na Windows = TerminateProcess → poškozené MP4. Tady se ffmpeg ukončí klávesou `q` přes stdin.
- Výpadek → nový díl `…_dilN.ts` (max 5 neúspěchů po sobě); `room_info.status == 4` = konec vysílání.
- Po konci: remux každého dílu na `.mp4` (`-movflags +faststart`), `.ts` se smaže; když remux selže, `.ts` zůstane.
- Windows: `CREATE_NO_WINDOW`, jinak by `pythonw.exe` (Plánovač úloh) otevíral okno konzole.
- Otestováno v workspace se simulovaným FLV streamem (nahrání, stop, výpadek + navázání, konec). Na skutečném LIVE zatím ne.
- Docker: ffmpeg v image, záznamy do volume `./recordings` (uid 10001).
- `RECORD_SHARE_DIR` (volitelné): hotové MP4 se po převodu přesune (`shutil.move`) do `<share>/<účet>/` – pro sdílení
  přes OneDrive/Google Drive. Do sync složky se záměrně nenahrává přímo (rostoucí `.ts`, zámky souborů).
  Jakub chce záznamy sdílet s dalším člověkem přes OneDrive/Google Drive (23. 11.); varianta „jen nahrávat bez
  Supabase klíče“ na druhém PC zatím neudělaná.

## Web vlna 1 + 2 (29. 11. 2026)
- **Vlna 1 (nasazeno):** `leaderboard` vrací `prev_rank` (pořadí ve stejném období bez posledního vysílání → šipky ▲/▼)
  a `is_new` (první dar vůbec v posledním vysílání → štítek NOVÁČEK); `donor_detail(streamer, user_id)` jsonb pro okno
  detailu dárce (klik na řádek / fotku v pódiu / dlaždici); `hall_of_shame(streamer)` = **Síň hanby** (název je running joke
  s Adél – nepřejmenovávat na „síň slávy“). Tmavý/světlý vzhled: `data-theme` na `<html>`, výchozí podle systému,
  volba v `localStorage.gb_theme`, přepínač ☀️/🌙 v hlavičce. Světlý: výraznější okraje/stíny, tituly věnců stroke 1.5px.
- **Vlna 2:** tabulky `battles` (zápis `add_battle` / `collector_add_battle`, web `battle_history` se stejnými filtry
  jako žebříček) a `stream_videos` (`set_stream_video` / `collector_stream_video`, web `stream_videos`); bucket `og`.
  Sběrač: `battle_track()` ve `watch()` (strana hostitelky = anchor s display_id == účet, jinak owner id z room info),
  `youtube_sync()` (RSS kanálu `YOUTUBE_CHANNEL_ID` á 30 min, párování `yt_match()` podle `{datum}` [+ `{cas}`, „díl N“]),
  `og_worker()` (Pillow, PNG 1200×630 top 3 → `og/<účet>.png`, jen se secret klíčem, při změně top 3, kontrola á 15 min).
  Web: sekce ⚔️ Duely, přehrávač 📼 záznamu z YouTube (youtube-nocookie) u jednoho vysílání, ▶ ve výběru vysílání,
  og:meta v `<head>` (obrázek z bucketu og). Docker: + pillow, fonts-dejavu-core, tzdata, `TZ=Europe/Prague`
  (dřív názvy záznamů v UTC!).
- **Komentáře dárců (29. 11.):** tabulka `donor_comments` (`add_comments` / `collector_add_comments`, unikátní msg_id).
  Sběrač při startu LIVE načte `donor_ids(streamer)` do `store.donors`, každý dar přidá dárce (od prvního daru),
  `_on_comment` ukládá jen komentáře dárců → `comment_writer()` po dávkách á 2 s (při výpadku sítě drží a opakuje).
  Web: `donor_comment_counts` (cache 60 s) → odkaz „💬 komentáře · N“ u dárce, okno `donor_comments` seskupené
  po vysíláních (nejnovější nahoře), z detailu dárce tlačítko + „← Zpět na detail“.
- Supabase MCP 29. 11. ztratil přístup k org „Tiktok“ (vidí jen jinou org) → SQL vlny 1 Jakub vložil ručně v SQL Editoru.

## Raspberry: Google Drive (rclone) + overlay v GitHub Actions (od 29. 11. 2026)
- Důvod: Pi 5 nemá HW enkodér H.264 (Pi 4 měl), Jakubovo Pi běží bez větráku; Jakub zvolil variantu „Pi jen nahrává,
  overlay dělá GitHub Actions“ (veřejné repo → standardní runnery zdarma, job max 6 h, ubuntu-24.04 = ffmpeg 6.1 jako workspace).
- `RECORD_UPLOAD=gdrive:Shopadel` → `Recorder._finalize_upload()`: `rclone moveto` hotových MP4 do `<cíl>/<účet>/`,
  události `copyto`. Při selhání soubory zůstanou v RECORD_DIR + Telegram. Nejde spolu s `RECORD_SHARE_DIR` (upload vyhrává)
  ani s lokálním overlayem (`RECORD_OVERLAY=1` se s uploadem ignoruje).
- `RECORD_OVERLAY=github`: úloha JSON (`videos`, `events`, `combine`, `cleanup`, `youtube{title,link}`, `top`, `totals`
  – top dárci se berou na Pi hned po vysílání) → `<cíl>/_fronta/<účet>_<base>.json`; víc dílů → díly do `_prace/<base>/`
  (spojené čisté video jde do složky účtu). Pak `github_dispatch()` → `workflow_dispatch` overlay.yml
  (`GITHUB_DISPATCH_TOKEN` fine-grained, jen Actions: write; `GITHUB_REPO`, `GITHUB_BRANCH`). Bez tokenu cron á 6 h.
- `render_job.py`: projde `_fronta`, stáhne, zavolá `tracker.render_overlays()` (vrací seznam hotových videí, prázdný =
  chyba) s `JobStore` (top z úlohy), `tracker.notify` dočasně sbírá zprávy a pošlou se až po `rclone move` výsledku;
  cesty ve zprávách přepsané na rclone cíl. Úspěch → `_fronta/hotovo/`, `_prace/<base>` purge; chyba → `attempts`+1,
  po 3 → `_fronta/chyba/` + Telegram s odkazem na log běhu. Concurrency group `overlay` (běhy za sebou).
- Secrets: `RCLONE_CONF` (celý rclone.conf, remote `gdrive`, scope drive), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`;
  proměnné (vars) volitelně `DRIVE_REMOTE`, `OVERLAY_PRESET`. Bez `RCLONE_CONF` workflow jen varuje a skončí zeleně.
- Docker image: + rclone, fonts-liberation, overlay.py (dřív se do image nekopíroval → lokální overlay na Pi by spadl);
  volume `./rclone:/config/rclone` (uid 10001), `RCLONE_CONFIG=/config/rclone/rclone.conf`.
- Otestováno ve workspace end-to-end s „Drivem“ jako lokální složkou (rclone umí lokální cesty): 1 díl i 2 díly
  (spojení), YouTube .txt, Telegram (mock), dispatch (mock 204), chybová větev 3×. Na skutečném Drivu / GitHubu zatím ne.

## Příprava pro YouTube + Telegram (od 24. 11. 2026)
- ~~Automatický upload zamítnut (zámek neověřených API projektů)~~ – **neplatí od 6. 12. 2026**: YouTube zámek zrušil
  2. 11. 2026 (revision history YouTube Data API), viz „Automatický upload na YouTube“ níže.
- `YOUTUBE_PREP=1` (jen s `RECORD_OVERLAY=1`, jinak varování a vypnuto): v `render_overlays` po úspěšném overlayi
  `prepare_youtube()` → `.txt` (UTF-8 BOM, název + popis) a přesun MP4 do `YOUTUBE_DIR` (výchozí `<share|out>/YouTube`)
  jako `<účet>_<stem>_overlay.mp4`. Popis: top 10 + součty z RPC `leaderboard` / `leaderboard_totals` s `p_stream_id`
  (veřejné RPC → funguje se secret klíčem i s tokenem). `Recorder` proto dostává `stream_id` a `store`.
  Název `YOUTUBE_TITLE` (`{ucet} {datum} {cas} {dil}`), díl > 1 se přidá sám; znaky `< >` nahrazeny (YouTube je nepovolí),
  název max 100 znaků. Délka z výpisu `ffmpeg -i`. Při chybě přesunu video zůstane na místě + Telegram varování.
- Telegram: `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`, `sendMessage` s `parse_mode=HTML` (`tg_escape`), název v `<code>`
  (klepnutím kopíruje), popis v `<pre>`. `notify()` posílá na pozadí (task v `BACKGROUND`), retry po 10 s / 1 min / 5 min,
  4xx se neopakuje. Zprávy: video k nahrání, overlay hotový (bez YOUTUBE_PREP), overlay selhal.
  `tracker.py --telegram-test`: bez chat id vypíše chaty z `getUpdates`, s ním pošle zkušební zprávu.
- Otestováno v workspace: skutečný overlay.py + ffmpeg na testovacím videu (2 díly), mock PostgREST + Telegram API.
  RPC s `p_stream_id` ověřeno přes Supabase MCP. **Na skutečném Telegramu / Google Drive zatím neověřeno.**

## Overlay – oprava pádu na prvním ostrém LIVE (24. 11. 2026)
- 24. 11. overlay 72min vysílání spadl po 45 s: ffmpeg „Error muxing a packet … Not yet implemented in FFmpeg, patches welcome“
  (Jakubův novější ffmpeg na Windows). Příčina: `-c:a copy` – stream TikToku mění uprostřed parametry zvuku (AAC extradata,
  typicky při bitvě / co-hostu) a muxer MP4 to při kopírování neumí.
- Oprava v `overlay.py`: zvuk se znovu kóduje (`-c:a aac -b:a 160k -ac 2 -ar 48000`), obraz se drží v pevném rozměru
  (`scale=w:h:force_original_aspect_ratio=decrease,pad=…,setsar=1` před `ass`). Ve workspace (ffmpeg 6.1) chyba nejde
  zopakovat, ověřeno jen, že nový příkaz projde i se změnou zvuku uprostřed (mono 44,1 kHz → stereo 48 kHz).
- Ruční pokus pak spadl znovu, chyba ale u obrazu (`vost#0:0/libx264 … Error submitting a packet to the muxer`).
  Ve zdrojácích FFmpeg (`libavformat/movenc.c`) je pro H.264 v běžném MP4 jediná cesta k AVERROR_PATCHWELCOME
  `mov_cts_out_of_range` → „pts/dts pair unsupported“ (rozdíl pts−dts mimo int32) – B-snímky + skok v časových značkách
  záznamu. Oprava: `-bf 0` (pts == dts) a `-loglevel warning`, ať je příčina příště vidět v logu.
- Třetí pokus (s warningy) ukázal skutečnou příčinu: kolem 45. s skok v časových značkách obrazu o desítky dní
  („Packet duration: 16759380582 / dts: 93596879691 … out of range“, „pts has no value“), zvuk mírně pozpátku
  („Non-monotonic DTS“). Oprava: obraz `setpts` – čas běží o skutečný rozdíl mezi snímky, nesmyslný skok (záporný,
  > 5 s, NaN) = +1/30 s; zvuk `aresample=48000,asetpts=N/SR/TB` (čas podle vzorků). Test ve workspace: video se skokem
  o ~35 dní (41264 s podle kontejneru) → výstup 65 s; běžné video beze změny délky.
- Čtvrtý pokus: „Application provided duration: 16901409231 … invalid“ – `setpts` mění jen pts, ne `frame->duration`;
  ffmpeg (fftools/ffmpeg_filter.c, VSYNC_VFR) bere délku snímku z dekodéru a libx264 ji předá do paketu.
  Oprava: za setpts filtr `fps=30` (vf_fps.c nastavuje `frame->duration = 1`, pracuje jen s pts) a v setpts se
  podezřele malé rozdíly (< 5 ms) berou taky jako skok. Novější ffmpeg ve workspace není (instalace zamítnuta),
  ověřeno na ffmpeg 6.1: skok o 35 dní → 65 s / 1950 snímků, běžné video 60 s.
- Pátý pokus doběhl, ale ve výpisu stálo `frame=1124` od 0:37 do 1:15 a `drop` 8 → 1140 (≈ 38 s obrazu zahozeno).
  Příčina: první snímek se poznával přes `isnan(PREV_INPTS)` – po snímku bez pts je PREV_INPTS NaN a výraz se vrátil
  na původní (rozbitý, o 38 s pozadu) čas. Oprava: první snímek = `eq(N,0)`.
- Výpis zaplavilo „fontselect: failed to find any fallback with glyph 0xAA04 for font: (Arial, 700, 0)“ (libass, u každého
  snímku) – ozdobné „srdíčko“ ꨄ z písma Cham v přezdívce/komentáři. `clean()` nahrazuje ꨄ / ᥫ᭡ → ♥ (`DECOR`),
  `run_ffmpeg()` propouští výpis ffmpeg a stejné fontselect varování ukáže jen jednou.

## Díly vysílání a jejich spojování (od 24. 11. 2026 večer)
- Večerní LIVE 24. 11. (19:01–20:13) se nahrálo do 7 dílů: TikTok ukončí pull stream při začátku/konci duelu
  (ffmpeg „kód 0“), ráno to samé místo dílů způsobilo skok časových značek. Všech 7 overlayů ale prošlo (opravy fungují).
- `Recorder._run`: po kódu 0 a dílu > 100 kB navázat za 0,5 s (dřív 5 s); `fetch_room_info` s limitem 30 s
  (15:00 visel dotaz při výpadku sítě a záznam se nikdy nedokončil).
- `Recorder._finalize`: díly < 100 kB pryč, `_remux` .ts → .mp4 lokálně (1. díl vícedílného záznamu = `<base>_dil1.mp4`,
  `overlay.part_start` to páruje s událostí `part` `<base>`), `concat_videos()` – concat demuxer `-c copy`, jen když
  `media_info()` (parsování `ffmpeg -i`) hlásí stejný kodek/rozměr/zvuk; jinak / při chybě díly zůstanou.
  Spojené video (nebo díly) do `RECORD_SHARE_DIR`; s overlayem zůstávají lokální díly do konce výroby overlaye.
- `render_overlays(..., combine=base, cleanup=díly)`: všechny díly s `--size` podle největšího dílu (overlay.py
  zmenší/doplní okraji a přepočte okna bitvy), pak concat → `<base>_overlay.mp4` → jedna YouTube příprava / jedna
  Telegram zpráva. Když některý díl selže: nespojuje se, díly zůstanou lokálně pro ruční overlay.
- Test: `/home/claude/tests/test_merge.py` (3 díly + prázdný pokus, různé rozměry, jeden díl, bez overlaye, YouTube).
- Watch: po chybě (ConnectTimeout…) jednou „spojení s TikTokem zase funguje – nevysílá, hlídám dál“.

## Overlay – změna rozlišení při duelu (25. 11. 2026)
- TikTok posílá při duelu obraz v jiném rozlišení (24. 11.: video 640×1280, při duelu 720×1280 – log „okna bitvy 720×652“).
  1) `detect_layout` bral okna v rozměru snímku při duelu → pruh bitvy přesahoval vpravo (chyběly modré body, z „WIN“ jen „W“).
     Oprava: `showinfo` vrátí rozměr snímku v tu chvíli, okna se přepočtou do výstupu (stejně jako scale+pad), ořez na w×h.
  2) Změna rozlišení uprostřed dílu → ffmpeg znovu sestavil filtry, setpts začal od N=0/STARTPTS a další snímky zahodil
     (v testu video po změně skončilo). Oprava: `-reinit_filter 0`, `scale … :eval=frame` a `pad … :eval=frame` na začátku
     řetězce (před setpts/fps) – filtry zůstanou, každý snímek se zmenší/doplní na pevný rozměr.
- Test: `/tmp/res/mix.ts` (6 s 640×1280 + 6 s 720×1280 s okny bitvy) → okna (0, 350, 640, 580), 12 s obrazu, pruh celý.

## Nápady na další úpravy (nic z toho není rozhodnuté)
- Detail dárce (historie darů, nejčastější dar), přehled podle typu daru.
- Supabase Realtime místo pollingu každých 10 s.
- Overlay žebříčku pro OBS (průhledné pozadí, top 5).
- Export CSV, přepočet diamantů na Kč.
- Počet smazaných komentářů (30. 11.): TikTok posílá `WebcastImDeleteMessage` (sys událost, ~27 za 82 min) a hlášku
  `pm_mt_LIVE_commentFiltered_notif` (filtrované komentáře). Časem zobrazit počet smazaných/filtrovaných komentářů
  (ve videu nebo na webu). Ze zprávy samotné nepoznáme, který komentář zmizel – zjistit, jestli nese id.

## Top 3 ve vavřínových věncích + profilovky (od 23. 11. 2026)
- Web: nad „Hledat dárce“ `#podium` – zlatý (uprostřed, výš), stříbrný (vlevo), bronzový (vpravo) věnec
  (vlastní SVG kresba, funkce `wreath()`), uvnitř profilovka nebo první písmeno @účtu, pod tím @účet, mince, Kč.
  Řídí se filtrem; při hledání skryté; méně než 3 dárci → jen tolik věnců (pevné `grid-column`).
  Překresluje se jen při změně (fotky neblikají při obnově po 10 s).
- Profilovky: sběrač (jen se secret klíčem) u daru vezme `ev.user.avatar_medium/avatar_thumb.url_list[0]`
  (`avatar_url()`), na pozadí (`Store.avatar_worker`) ji stáhne a nahraje do veřejného bucketu **`avatars`**
  jako `avatars/<user_id>` (upsert), pak upsert řádku `public.avatars(user_id, updated_at)`.
  Na dárce nejvýš 1× za 24 h a běh sběrače; neúspěch → další pokus nejdřív za 10 min. Do logu jen první úspěch
  („Profilovka dárce … uložena“) a první chyba za běh, zbytek v debug. Tokenový sběrač fotky neukládá.
- `leaderboard` vrací navíc `avatar_ver` (epoch `avatars.updated_at`); web: 
  `<SUPABASE_URL>/storage/v1/object/public/avatars/<user_id>?v=<avatar_ver>`, při chybě načtení zůstane písmeno.
- Migrace `donor_avatars` (tabulka, bucket 512 KB, image/*; leaderboard drop + create kvůli novému sloupci).

## Největší dar + obrázky darů (od 24. 11. 2026)
- Dlaždice „Největší dar“ (vedle „Vysílání“, na mobilu přes celou šířku): RPC `top_gift(p_streamer, p_period, p_stream_id)`
  = nejdražší jednotlivý řádek `gifts` (série = jeden dar, „Rose ×99“); vrací i `gift_id`, `image_ver`.
- Obrázky darů: sběrač u daru vezme `ev.gift.image/icon.url_list[0]` (`gift_image_url()`), uloží do veřejného bucketu
  **`gifts`** jako `gifts/<gift_id>` a upsertne `public.gift_images(gift_id, updated_at)` – na dar nejvýš 1× za týden a běh.
  Společná fronta s profilovkami: `Store.add_image(kind, key, src)` + `Store.image_worker()` (`IMAGE_KINDS`).
  Log: „Obrázek daru … uložen“ / „… se nepodařilo uložit“ (první za běh). Web: bez obrázku 🎁.
- Migrace `top_gift`, `gift_images`.

## Vzhled webu podle YouTube kanálu (29. 11. 2026)
- Hlavička: plná plocha `var(--card)` (bez přechodu a čárkovaného rámečku), nápis písmem **Unbounded** 900
  (`--display`), „Shopaholic Adel“ se zlatými linkami (`--gold2`), zlaté mince `.gc` (na mobilu jen `.gc.sm` v rozích,
  nápis odsazený pod tlačítko vzhledu). Stejné písmo mají nadpisy „Síň hanby“ a „Duely“.
- Písmo je na webu: `web/vendor/unbounded-900.woff2` (podmnožina latinka + čeština, fonttools, ~11 kB) +
  `unbounded-OFL.txt`; žádné Google Fonts. Ikonka `web/favicon.svg` + `apple-touch-icon.png` = GH ve zlatém věnci
  (stejně jako profilovka YouTube kanálu; grafika kanálu je na plátně Claude Design „YouTube kanál – Galerie hanby“).

## Hlídání účtu + přejmenování (29. 11. 2026)
- `AccountHealth` v `tracker.py` (zprávy na Telegram, bez Telegramu jen do logu; trvající problém se připomene 1× denně):
  - 🚨 TikTok hlásí `UserNotFoundError` nepřetržitě ≥ `ALERT_NOT_FOUND_MIN` (30) → „TikTok nezná účet“ (přejmenování?).
    30 min schválně – stejnou chybu knihovna vrací i při krátké captche. Po návratu ✅ zpráva.
  - ⚠️ jiná chyba spojení ≥ `ALERT_ERROR_MIN` (60).
  - 😴 bez LIVE ≥ `ALERT_NO_LIVE_DAYS` (3) dní; počítá se od konce posledního vysílání v DB (`list_streams`),
    takže restart sběrače počítadlo nenuluje. Po dalším LIVE 🟢 zpráva. `0` = vypnuto.
- Přejmenování: `select rename_streamer('staré', 'nové');` v SQL Editoru (jen service_role) převede streamers, streams,
  gifts, battles, donor_comments, coverage, pole v collectors a collector_tokens; data pod novým jménem sloučí.
  Pak `STREAMERS=nové` v `.env` + restart. Staré odkazy `?u=staré` přestanou fungovat (obrázek `og/staré.png` zůstane ve Storage).
- Otestováno: jednotkové testy AccountHealth, `watch()` s falešným TikTokLive klientem, SQL na lokálním Postgres 16.

## Overlay: profilovky v žebříčku (29. 11. 2026)
- ASS obrázky neumí → `Pics` v `overlay.py` předkreslí profilovky do průhledných PNG (jeden obrázek na stav žebříčku,
  oblast `geo.board`), ffmpeg je čte jako 2. vstup (`-f concat`, `pics.txt` s délkami) a `overlay` je položí **přes** titulky.
  Pod fotkou zůstává kolečko s iniciálou z ASS → když fotka chybí (404), je vidět iniciála.
- Fotky: veřejný bucket `avatars/<user_id>` (`SUPABASE_URL` z prostředí / `.env`, nebo `OVERLAY_AVATAR_BASE`); stahuje se
  dárce z videa + celkové top 3 (8 vláken). `OVERLAY_AVATARS=0` vypne. GitHub Actions: `SUPABASE_URL` ve workflow (var nebo
  výchozí adresa projektu), `pip install pillow`.
- Vrstva je o 3600 s delší než video, overlay má `shortest=1` (délka z ffprobe nemusí sedět).
- Bubliny darů ve videu a komentáře zatím s iniciálami (animace posunu by s PNG vrstvou nešla jednoduše).
- Otestováno: syntetické video 720×1280 + události (12 dárců, 2 bez fotky), lokální HTTP místo Supabase; snímek, úsek
  `--start/--duration`, celé video (délka sedí), bez profilovek, `--ass-only`. **Na ostrém záznamu zatím ne.**

## Overlay vlna 3: odlišení záznamu (29. 11. 2026)
- **Oznámení uprostřed** (`build_center`, sloty se nepřekrývají, `take_slot`): velký dar ≥ 99 mincí s fotkou dárce
  a obrázkem daru (bucket `gifts/<gift_id>`), „@x je nový RICO / PONGO / CHARLEY“ (dárce se v celkovém top 3 posunul
  nahoru, zlatý kroužek), „NOVÝ REKORD!“. Výsledek duelu (WIN/LOSE) si slot rezervuje, ostatní počkají.
- **NOVÁČEK** v bublině prvního daru dárce, který daroval poprvé v životě (`stats.new`).
- **Lišta k rekordu** pod hlavičkou panelu komentářů (`build_scoreboard`, `SCORE_H`): vybráno dnes, lišta vůči
  rekordu (nejlepší jiné vysílání), skóre duelů. Bez rekordu „první vysílání se záznamem“.
- **Úvod** (`--intro`, první díl): GALERIE HANBY · Shopaholic Adel · LIVE č. N · datum, 4,5 s přes video.
- **Závěrečná karta** (`--outro`, poslední díl): video se prodlouží o `OUTRO_LEN` = 12 s (`tpad` klon posledního
  snímku + `apad` ticho), top 3 vysílání s fotkami, mince/dárci/nováčci/duely, rekord, odkaz na web.
- **Obrázek/GIF po duelu** (`build_duel_cards`): `vyhra|prohra|remiza.(gif|png|jpg|jpeg|mp4|webm|mov)` v `OVERLAY_ASSETS`
  (výchozí `collector/assets`, v `.gitignore`; render_job stahuje `<cíl>/_assety`). Po konci duelu 10 s karta přes žebříček
  (VÝHRA!/PROHRA/REMÍZA, skóre, soupeř) + obrázek (GIF `-ignore_loop 0`, obrázek `-loop 1`, video `-stream_loop -1`).
  Profilovky žebříčku se pod kartou vyříznou (`Pics.cut`). Bez souborů se nic nemění. **Fotky zatím nejsou.**
- „od 24. 11. 2026“ u celkového top 3 (`OVERLAY_SINCE`).
- Bubliny darů: když jsou všechny 3 pruhy obsazené, nejstarší bublina zmizí (dřív se kreslily přes sebe).
- Obrazové vrstvy: `Pics(box, prefix)` – `pic` (žebříček, vždy) a `fx` (celý snímek, ffmpeg ji skládá jen v časech
  `spans()`); obrázky mají `z`, avatar umí `pop` (naskočí) a `ring`.
- **Statistiky od sběrače**: `Store.overlay_stats()` → `{record, new, stream_no}` (list_streams + leaderboard all/stream);
  `--stats <base>.stats.json`, v úloze fronty klíč `stats` (JobStore.overlay_stats).
- **Kapitoly YouTube**: overlay.py zapíše `<out>.chapters.json` (duely, velké dary, tituly, rekord, závěr; čas ve výstupu),
  `render_overlays` posčítá díly, `youtube_chapters()` (0:00, ≥ 15 s od sebe, max 25, důležitější přednost) → popis.
- **Shorts**: `render_short()` po hlavním videu (s `YOUTUBE_PREP`, vypnout `YOUTUBE_SHORTS=0`): `best_moment()` = vyhraný
  duel s nejvyšším skóre (posledních 40 s + 8 s), jinak největší dar (−12/+16 s); `overlay.py --short` 1080×1920
  (jen video + bubliny, duel, oznámení; nahoře GALERIE HANBY + popisek, na konci „Celý záznam na YouTube“) →
  `YouTube/<účet>_<base>_short.mp4` + `.txt` (#shorts) + Telegram.
- Otestováno: syntetické video s duelem, velkými dary, nováčky, rekordem a GIFem; celé `render_overlays` (JobStore jako
  na GitHubu) → overlay + .txt s kapitolami + short + zprávy. **Na ostrém záznamu zatím ne.**
- Víc variant (29. 11.): `vyhra1.mp4`, `vyhra2.gif`, `vyhra 3.png` … (název + volitelně číslo) – po každém duelu náhodně,
  zamíchaný balíček (opakuje se až po vystřídání všech), seed = začátek prvního duelu (opakovaná výroba dá stejný výběr).

## Web: Monitoring (29. 11. 2026)
- Oddíl `#mon` pod Síní hanby (čára + nadpis 📡 Monitoring): `renderMonitor()` – stav teď (z `list_streams` + `collector_status`),
  „Zachyceno od 24. 11. 2026“ (počet a délka vysílání z `list_streams`, dary/mince/dárci z `leaderboard_totals` all, á 60 s),
  karta Výpadky sběru, **Co je nového** = pole `CHANGES` (prvních 5).
- **Pravidlo od Jakuba:** každou novou položku do „Co je nového“ nejdřív poslat Jakubovi ke schválení (potvrdí, přeformuluje,
  nebo nepřidávat). Bez schválení nic nepřidávat.
- YouTube popis (29. 11.): na konci hashtagy `DEFAULT_YT_HASHTAGS` (#ShopaholicAdel #FashionAdel #AdellOfficial #AdelaPulcova #GalerieHanby #TikTokLive), u Shorts + #shorts; přepíše `YOUTUBE_HASHTAGS`.

## Nahrávání na Drive: zaseknutí + dohrání po restartu (29. 11. 2026)
- 29. 11. po LIVE viselo `rclone moveto` 220MB dílu přes hodinu a posílalo data dokola (8 GB odesláno), ručně stejný soubor
  prošel za 32 s. `rclone_upload()` nově: průběh do logu každou minutu (`--stats 1m --stats-one-line`), `--timeout 2m`,
  `--drive-chunk-size 16M`, celkový limit `max(UPLOAD_MIN_LIMIT=900 s, MB × 6 s)` → rclone se ukončí a zkusí znovu (3 pokusy).
- `queue_overlay_job()` – založení úlohy pro overlay vytažené z `_finalize_upload` (použije ho i dohrání).
- `resume_uploads()` – 30 s po startu sběrače (s `RECORD_UPLOAD`): pro každý `<base>.events.jsonl`, u kterého zůstala lokální MP4
  (a žádné .ts), dohraje díly a události, díly už na Drivu (`rclone lsf`) přidá, vysílání dohledá podle času (±20 min)
  a založí úlohu + spustí GitHub. Otestováno s falešným rclone (díl na Drivu + 2 lokální, zaseknutí → 3 pokusy).
- Pak (29. 11. večer): stejná smyčka i u dohrávání – soubor 100 %, ~1–2 min ticho, znovu od nuly. Změna: `copyto` + smazání na Pi až po úspěchu (místo `moveto`), výchozí velikost kousků (jako ruční test, který prošel), `--timeout 5m`, chyby hned do logu, při zaseknutí i poslední chyby rclone.
- Příčina (29. 11. 20:30, ladicí výpis): `Error 403: Quota exceeded … Requests per minute … project_number:202264815644` = sdílené client ID rclone (používají ho všichni). Po 10 neúspěšných pokusech o poslední požadavek rclone začal soubor znovu. `--low-level-retries 60` + doporučeno vlastní client ID Google (rclone config, i GitHub secret RCLONE_CONF).

## Opravy po prvním ostrém záznamu (29. 11. 2026 večer)
- **≈ Kč** u mincí v overlayi (žebříček pod mincemi, „Vybráno ve vysílání“, velké dary, závěrečná karta): `kc()` = mince × 0,005 USD × kurz
  (`load_rate()` z frankfurter.dev, záloha 22,35, `OVERLAY_USD_CZK` přepíše).
- **Posun zvuku po napojení dílů**: díly se spojují `-c copy`, zvuk byl jinak dlouhý než obraz → posun od 2. dílu.
  Teď `-af …,apad` + `-shortest` → zvuk přesně na délku obrazu (test: 40 s obraz / 37 s zvuk → výstup 52,000 / 51,989 s).
- **Rty nesedí (zvuk ~1 s pozdě)**: změřeno `av_check.py` (workflow „Kontrola zvuku“) – díl 2 z 29. 11. měl zvuk od 0,000 s,
  obraz od 1,017 s; `PTS-STARTPTS` + `asetpts=N/SR/TB` srovnaly obojí na nulu. Teď `stream_starts()` → obraz posunut
  o rozdíl (`fix_pts(lead=…)`, `fps=30:start_time=0` podrží 1. snímek), pozdější zvuk dostane `adelay`. Jen při výrobě od
  začátku dílu; s `-ss` (Shorts, ukázky) srovná stopy ffmpeg sám. Test: stará verze záblesk 4,00 / pípnutí 5,04 s, nová 5,03 / 5,04.
- **Nálepky / emote komentáře** (30. 11.): sběrač (`EmoteChatEvent`) zapisuje `{"type":"comment","text":"","emotes":[url,…]}`;
  overlay je stáhne (`fetch_emotes`, TikTok CDN adresy dočasné → render brzy po vysílání), ukáže v panelu jako obrázek
  výšky `EMO_H` pod jménem (nejde-li stáhnout: text „[nálepka]“). Písmo komentářů o málo menší (30→28, 24→23).
- **Karta po duelu světlá** (při `OVERLAY_THEME=light`): bílá karta s tlustým rámem barvy výsledku (zlatá výhra / modrá prohra /
  šedá remíza) a krátkým barevným zábleskem při spuštění; tmavý vzhled beze změny.
- **Posun událostí −2 s** (`DEFAULT_DELAY`, 30. 11.): odpočet duelu v overlayi ukazoval 3:36, kde původní stream 3:34 → dary, komentáře
  i duel chodily o ~2 s pozdě za obrazem. Změřeno na jednom místě (±1 s); jemně doladit `OVERLAY_DELAY` (v GitHub: Variables).
- **Chybějící komentáře** (30. 11.): „Lada je borec“ (b_kabrtovaa, ~11:07 videa 29. 11.) TikTok ukazoval, v .events.jsonl není
  (okolní komentáře jsou). Příčina neznámá – možná chyba čtení zprávy. Sběrač proto od 30. 11. zapisuje `{"type":"chatfail",
  "err","b64","text"}` pro každou zprávu WebcastChatMessage, kterou `CommentEvent().parse()` neprojde (+ varování v logu).
  Po dalším vysílání: `grep chatfail *.events.jsonl` a `docker compose logs | grep -i "failed to parse"`. Nástroje:
  `comment_find.py`, `comment_stats.py` (workflow „Kontrola zvuku“ → vstupy events/find).
- **Shorts z víc momentů** (30. 11.): `best_moments()` → nejtěsnější duel (jakýkoli výsledek, nejmenší rozdíl skóre) +
  největší dary ≥ BIG_GIFT (od sebe ≥ 2 min), nejvýš `YOUTUBE_SHORTS_MAX` (výchozí 3). Soubory `…_short.mp4`, `…_short2.mp4`, …
  Dřív jen 1 klip z nejvyššího vyhraného duelu / největšího daru.
- **Světlý vzhled overlaye** (30. 11.): `OVERLAY_THEME=light` (výchozí) / `dark`. Světlé jen pozadí a panely (žebříček,
  komentáře, Vybráno ve vysílání); co je přes video, zůstává tmavé; závěrečná karta a Shorts vždy tmavé (Jakub chtěl).
  Barvy panelů v konstantách `P_*`, čísla na světlém `P_GOLD` (#C28900), pořadí `medal_text()`.
- **Coiny místo mincí** v overlayi: `coins_word(n)` → 1 coin / 2–4 coiny / 5+ coinů.
- **Vypnuté komentáře**: overlay umí události `{"type": "comments", "on": false/true}` (`comments_off()`): seznam zmizí,
  „Komentáře jsou vypnuté“, po zapnutí jen nové. Sběrač je ZATÍM NEZAPISUJE – TikTok na to nemá zdokumentovanou zprávu.
  Sběrač proto od 30. 11. zapisuje ostatní zprávy TikToku jako `{"type": "sys", "method", "text"}` (`SYS_SKIP`, `payload_text`,
  stejná zpráva+text max 1×/10 min, max 3000/spojení; první výskyt metody v logu „zpráva TikToku …“). Po vysílání,
  kde Adél vypne komentáře, najít v .events.jsonl odpovídající `sys` zprávu a z ní zapisovat `comments` (29. 11. ~16:45 videa).
- **Pruh duelu po konci jen s okny duelu**: dřív vítězné kolo pevně `RESULT_HOLD` 180 s → 29. 11. visel pruh přes díl 4
  (celý bez oken, duel skončil 26 s před dílem). Teď `duel_view_end()` – po konci duelu jen dokud trvá výřez co-hostu;
  duel z předchozího dílu jen s okny na začátku dílu. Nenajdou-li se okna ve videu vůbec, zůstane 180 s.
  Diagnostika: workflow „Kontrola zvuku“ s `events` → `OVERLAY_DEBUG=1 overlay.py --ass-only` vypíše duely a okna.
- **Video po duelu od začátku**: každé okno karty vlastní vstup `-itsoffset <start> -t <délka>` (+ `-stream_loop -1`),
  overlay `eof_action=pass` bez `shortest` (dřív jedna smyčka od začátku záznamu → klip začínal uprostřed).
- **Závěrečná karta**: místo „Díky za podporu“ „Celý žebříček dárců: galeriehanby.netlify.app“ + „YouTube: @Galeriehanby“ (`OVERLAY_YT_NAME`, handle – podle názvu YouTube kanál nenajde).
- **27. 11. bez celkového top 3 a rekordu**: názvy záznamů do 29. 11. byly v UTC (Docker bez TZ), dohrávání bralo čas jako místní
  → ±20 min nespárovalo vysílání. `match_stream()`: vysílání, během kterého nahrávání začalo, jinak nejbližší začátek do 3 h.
  `render_job.fill_from_db()`: chybí-li v úloze stream_id / alltime / stats / top, doplní je přes veřejné RPC (publishable klíč ve workflow).

- **Kandidáti na miniaturu YouTube** (3. 12.): `thumbs.py`. overlay.py zapisuje `<video>.thumbs.json` – momenty `gift`
  (snímek 1,2 s po začátku oznámení uprostřed, u velkolepého oznámení `EPIC_THUMB` 3,5 s), `record`, `win` (nápis WIN,
  ne u předčasně ukončeného duelu), `span` (úsek bez úvodu a závěrečné karty) a `czk_per_coin`. `render_overlays()` je
  posčítá přes díly (jako kapitoly) a po `prepare_youtube` zavolá `youtube_thumbnails()`: výběr 4 (3 největší dary od sebe
  ≥ 20 s, pak rekord / výhra, pak další dary, nakonec rovnoměrně ve `span`), snímek z hotového videa (ffmpeg) a do něj
  velká zlatá částka vysílání v Kč dole uprostřed (Jakubova volba – snímek jinak beze změny, bez ořezu). Částka = součet
  vysílání z DB (`stream_top` → `diamonds`), jinak součet z overlaye. JPG ≤ 1,9 MB (limit YouTube 2 MB).
  Soubory `<sdílená>/_miniatury/<video>_miniatura_N.jpg` (v GitHub Actions → `gdrive:Shopadel/_miniatury`) a album na
  Telegram (`Telegram.send_photos`, `notify_photos`; render_job pošle album až po nahrání a po zprávě o videu).
  `YOUTUBE_THUMBS=0` vypne. Ručně pro starší video: `python thumbs.py video_overlay.mp4 --kc 179`.
  Otestováno: skutečný overlay.py na syntetickém videu, celé `render_overlays` s falešným store, Telegram přes MockTransport.
  Rámeček (Jakubova volba D, 3. 12.): `thumbs.frame_live()` – tmavý okraj 2,2 % výšky s červenou linkou a štítek ● LIVE
  nahoře uprostřed (písmo Archivo Black, OFL, přibalené v `collector/fonts`). Kreslí se jen přes okraj, obraz se nezmenšuje.
  Při vysílání bez co-hostu (video na výšku přes celou výšku) štítek překryje horní okraj videa.
  Karta TOP 3 (Jakubova volba 3. 12.): `thumbs.top3_card()` + `place_card()` – tmavě modrá karta se zlatým okrajem,
  natočená o `CARD_ANGLE` 6°, vlevo přes panel žebříčku (`CARD_X/Y` v měřítku výšky 991, šířka `CARD_W` 28 % snímku);
  medaile, profilovka, jméno a částka **jen v Kč** (žádné coiny – na miniatuře je i celková částka v Kč). Dárci = konečné
  pořadí vysílání z overlaye (`thumbs.json` → `top`, posledního dílu), profilovky overlay uloží vedle videa jako
  `<video>.av<N>.png` (sběrač je načte a smaže); bez fotky barevné kolečko s iniciálou. Písma Anton + Poppins Bold (OFL).

## Automatický upload na YouTube (od 6. 12. 2026)
- Důvod: YouTube Data API revision history **2. 11. 2026** – videa z neověřených projektů už nejsou omezená na private.
  Jakub zvolil: výchozí **unlisted** (zkontroluje a zveřejní), Shorts taky, miniatura přes **tlačítka 1–4 v Telegramu**.
- `collector/youtube_api.py` (jen httpx): `YouTube.from_env()` (`YOUTUBE_CLIENT_ID/SECRET/REFRESH_TOKEN`), refresh tokenu
  (`invalid_grant` → hláška „spusť youtube_auth.py“), resumable upload po 64 MB (308 + `Range`, 5xx/429/síť → dotaz
  `bytes */N` a navázání, 404 = nová relace, 401 = nový token), metadata: kategorie 24, cs, `selfDeclaredMadeForKids=false`.
  Vrací skutečnou `privacyStatus` – když se liší od požadované, zpráva varuje (zámek by pořád platil).
  `set_thumbnail()` (403 = kanál neověřený telefonem), `parse_info()` čte `.txt` z `prepare_youtube` / `render_short`.
- `collector/youtube_auth.py`: jednorázově na PC s prohlížečem (čistý Python), loopback OAuth + PKCE, scopes
  `youtube.upload` + `youtube.readonly` (jen kvůli výpisu názvu kanálu), vypíše 3 řádky. Aplikace v Google Cloud musí být
  **„In production“** (v Testing Google ruší refresh token po 7 dnech); neověřená = jen varování při přihlášení.
- Zapnutí: `YOUTUBE_UPLOAD=unlisted|private|public` v `.env` na malině → `RecordConfig.youtube_upload` → úloha
  `youtube.upload`. Jen pro `RECORD_OVERLAY=github` (lokální overlay na PC nenahrává). Secrets v GitHubu (overlay.yml env).
- `render_job.process`: s uploadem `tracker.YT_AUTO = True` (prepare_youtube / render_short neposílají „nahraj ručně“),
  Drive přes `rclone copy` (ne move), pak `upload_youtube()` – hlavní video první, pak Shorts; ID do `job["youtube_ids"]`
  (klíč = název souboru) a úloha se zapíše do `_fronta/hotovo` i s nimi → přerender nenahraje podruhé. Selhání = zpráva
  „nahraj ručně“ s cestou na Drivu + název/popis. Bez secrets a se zapnutým uploadem = varování, ruční cesta.
- Miniatura: `notify_photos(..., meta={"video", "files"})` → po uploadu `<cíl>/_youtube/<id>.json` (cesty `_miniatury/…`),
  po albu zpráva s inline tlačítky `ytt:<id>:<n>`. **Obsluhuje malina** v `tikleap_check` smyčce (`getUpdates` s
  `callback_query`, jen chat `TELEGRAM_CHAT_ID`) → `telegram_button()` → `rclone cat` mapy a JPG → `thumbnails.set`.
  Malina proto potřebuje stejné 3 `YOUTUBE_*` v `.env` a `youtube_api.py` v Docker image (Dockerfile COPY → rebuild).
- Archiv na webu (RSS kanálu) uvidí video až po zveřejnění (unlisted v RSS není).
- Test offline: `/home/claude/tests/test_yt.py` (mock upload s 503 uprostřed, `.txt`, upload_youtube + opakování,
  mapa miniatur, tlačítko na malině vč. cizího chatu a neexistujícího kandidáta). Na skutečném YouTube zatím neověřeno.
- **Shorts od 6. 12. (Jakub):** nejtěsnější duel zrušen. `best_moments()` = každý dar ≥ `YOUTUBE_SHORTS_COINS` (500),
  doplněno největšími dary (≥ BIG_GIFT) do `YOUTUBE_SHORTS_MIN` (3); dar do 30 s od vybraného se nepočítá (je v klipu);
  pojistka `YOUTUBE_SHORTS_MAX` (20, dřív = počet 3!). Klipy v časovém pořadí. Běží v GitHub Actions → malina beze změny.

## Hlídání sběrače zvenku + zaseknuté spojení (9. 12. 2026)
- **Hlídač v Supabase** (`supabase/watchdog.sql`, kopie na konci `schema.sql`): pg_cron každou minutu `watchdog_check()` –
  sběrač s `collectors.last_seen` starším než 3 min (a ozval se v posledních 3 dnech) → 🚨 na Telegram přes pg_net
  (token + chat id v Vault: `telegram_bot_token`, `telegram_chat_id`), připomínka po 12 h, po obnovení ✅. Stav v
  `watchdog_state` (RLS bez politik). Test `select watchdog_test();`, chyby odeslání v `net._http_response`.
  Upozorní i při pádu celé maliny / internetu doma. Spouští Jakub ručně v SQL Editoru (MCP na org nedosáhne).
- **Sběrač – `stall_guard`** v `watch()`: během připojení hlídá čas poslední zprávy z `WebsocketResponseEvent`
  (`state["last_msg"]`; počet diváků chodí každých pár s). `ALERT_STALL_MIN` (výchozí 5, 0 = vypnuto) bez zprávy →
  ⚠️ „Sběr se zasekl“ + `client.disconnect()` → smyčka se připojí znovu; první zpráva po novém připojení → ✅,
  když mezitím vysílání skončilo → ℹ️. Otestováno simulací s falešným klientem.

## Animace začátku a konce duelu (9. 12. 2026)
- TikTok je kreslí jen v aplikaci – ve zprávách (ověřeno na events 8. 12.: jen ikonky karet/misí) ani na webu nejsou.
- `build_duel_intro()` (2 s, `DUEL_INTRO`): růžový klín „>“ zleva a tyrkysový „<“ zprava najedou proti sobě (X),
  profilovky soupeřek v kroužku (`duel_sides()` → `anchors[*].avatar`, sběrač je ukládá od 9. 12.; bez nich kolečko
  s iniciálou), 😤🥊 narazí uprostřed (obrázková vrstva fx, 25 fps), záblesk, barevné kuličky. Jen pro duel začínající
  v tomto dílu. Oznámení uprostřed počkají (`ass.slots`).
- `build_duel_outro()` (3 s, `DUEL_OUTRO`): velké WIN / LOSE / DRAW písmem Anton + 🥳 (poskakuje, zlaté jiskry) /
  😭 (třese se) / 🤝; nahradilo dřívější menší nápis. Pak karta VÝHRA/PROHRA jako dřív.
- Emoji z barevného písma (`emoji_img`, Noto Color Emoji / Segoe UI Emoji – na GitHub Actions instalované kvůli komentářům).

## Vánoční overlay a miniatury (9. 12. 2026, zapnuto 21.–26. 12. 2026)
- `collector/xmas.py`: kreslení v Pillow (věnce z chvojí se světýlky, mašle, baňky, sněhové čepice, čepice Santy,
  vločky). `xmas.active(den)` – podle dne vysílání `OVERLAY_XMAS_FROM`/`_TO` (výchozí 2026-12-21 … 2026-12-26),
  ručně `OVERLAY_XMAS=1/0` (env / GitHub Actions variable).
- overlay.py: `build_xmas_decor()` – dvě obrázkové vrstvy `xm_l`/`xm_r` (vlevo/vpravo od videa, jeden stav): věnce
  kolem panelů, sněhové čepice pod nadpisy a nad „Celkově“ (pod kartou duelu se schovají), vločky, časová osa
  jako lízátko (bílé pruhy); čepice Santy na 1. místě v `board_rows` (ass.pics). Úvod: věnce podél pruhu,
  „VESELÉ VÁNOCE“, výzdoba panelů naskočí až po úvodu. Závěr: věnec nahoře, padající sníh, „Veselé Vánoce“
  v podtitulku, čepice na 1. místě. Shorts beze změny.
- thumbs.py: `XMAS` podle data v názvu videa – věnec přes horní okraj rámečku (pod štítkem LIVE), karta TOP 3
  se sněhovou čepicí a čepicí Santy na 1. místě.
- Po svátcích: mimo období se nic nekreslí; úklid = smazat xmas.py a volání (hledat `xmas`).

## Duel: násobek mise a karty (9. 12. 2026)
- Bonusová mise: násobek z ohlášení `pm_mt_live_match_instructions_1 → multi` (rewardConfig ho nemá → dřív vždy 2×; 8. 12. byly mise ×3).
- Karty `WebcastLinkMicBattleItemCard` (`parse_battles` → `b["cards"]`, `build_battle_boosts`): štítek pod odznakem WIN na straně
  `toAnchorIdStr` (omráčení: `affectedAnchorPairs[0].targetAnchorId`), ikonka karty z TikToku (náhradou emoji), popisek a odpočet
  `effectLastDuration` od `effectTimeSec` (+ posun hodin): kritický zásah „×5“ (`multiple`), Top 2, Mlha, Omráčení, prodloužení „+10 s“ (3 s).
- **Štítky karet vypnuté** (Jakub 9. 12.) – zapnout `OVERLAY_CARDS=1`; čekáme na záznam z aplikace TikToku, jak karty vypadají
  (mlha = zamlžené body?, kladivo přes okno, +10 s u odpočtu). Parsování karet zůstává.
- Opraveno: v `build_battles` přepisovala smyčka série výher proměnnou `k` (měřítko) → špatná šířka odznaků bez combo dat.

## Synchronizace overlaye podle SEI (9. 12. 2026)
- TikTok vkládá do H.264 (SEI, user data) JSON `video_e2e_delay` s `capture_camera` (epoch ms, kdy kamera Adél snímek
  zachytila), dále `encode`, `rtc_media_server_*`, `pull_edge_ts`; v čistém záznamu (ffmpeg -c copy) zůstává.
- Zpoždění obrazu za zprávami se mezi vysíláními mění: 6. 12. 19:44 obraz 3,7 s za začátkem záznamu, 9. 12. 16:00 ≈ 0–1 s
  → pevné `OVERLAY_GIFT_LAG`/`ANIM_LAG` nikdy nesedly (9. 12. Tempo Flute 5 s pozdě).
- `sei_capture_zero()` (PyAV, první 4 min, medián `capture − (pts − první pts)`) → čas 0 overlaye = zachycení 1. snímku.
  Pak platí (GitHub Actions variables / env, výchozí podle Jakubova ladění 9. 12.):
  | proměnná | výchozí | co posouvá |
  |---|---|---|
  | `OVERLAY_SYNC_OFFSET` | `0` | všechno (dar těsně před reakcí Adél; +1 s bylo pozdě) |
  | `OVERLAY_SYNC_GIFT_LAG` | `0` | navíc dary (bublina, žebříček) |
  | `OVERLAY_SYNC_ANIM_LAG` | `0` | navíc dary s animací / efektem |
  | `OVERLAY_SYNC_COMMENT_LAG` | `1` | navíc komentáře (Adél je chvíli čte; 3 bylo o ~2 s pozdě) |
  | `OVERLAY_SYNC_BATTLE_LAG` | `-3.5` | duel celý (odpočet, body, výsledek, mise) – −1,5 s bylo pořád ~2 s pozdě |
  | `OVERLAY_SEI_SYNC` | `1` | `0` = vypnout, starý pevný posun (`OVERLAY_DELAY`, `GIFT_LAG`, `ANIM_LAG`, `COMMENT_LAG`) |
  Bez SEI / PyAV / při rozdílu > 60 s starý pevný posun. Log: „Synchronizace podle SEI: obraz je … s za začátkem záznamu“.
- Ověřeno na 6. 12. 19:44: měřené reakce Adél 40:26 a 57:18 → nový čas darů 40:25,8 a 57:16,8.
- Workflow overlay: `pip install av`.

## Duel – vzhled (9. 12. 2026, Jakub)
- Pruh se skóre `OVERLAY_DUEL_BAR_H` = 26 (web 20, aplikace ~30); rozhraní: zaoblený konec růžové, bílé rychlostní čáry, šipka.
- Přírůstek bodů: číslo hned skočí na novou hodnotu a blikne (slabá poloprůhledná záře, zvětšení 122 %), pruh se dosune
  plynule (12 kroků za 0,45 s). Rolování čísla Jakub nechtěl.
- Bonusová mise v jazyku pod pruhem (zaoblení 12), během mise odpočet duelu v malé bublině pod ní.

## Panely jako 3D bloky (9. 12. 2026, Jakub – 1. krok postupných úprav)
- Žebříček i panel komentářů mají měkký stín a tmavší spodní hranu (vystupují z pozadí); vnitřek panelů beze změny.
- `OVERLAY_PANEL_3D=0` vypne (výchozí zapnuto, jen světlé téma). Kód: `draw_panel()` v `overlay.py`.
- Další kroky (3D kartičky řádků, barevné hlavičky, Inter, …) jen po schválení Jakubem – popis a rozpracovaná verze v projektu (`claude/aktualizace-2026-12-09.md`).

## Podbarvené hlavičky panelů (9. 12. 2026, Jakub – 2. krok)
- Hlavička žebříčku jemně zlatá (`#FFF9E9` – 10. 12. zesvětleno z `#FFF6DC`, ať ladí s modrou; nadpis `#A86F00`), hlavička komentářů světle modrá (`#EDF4FF`, nadpis `#2F6FD6`); linka pod hlavičkou v jemném odstínu. Zbytek panelů beze změny.
- `OVERLAY_HEAD_TINT`: `pastel` (výchozí), `line` (bílá hlavička, barevný nadpis + výraznější linka), `off` (jako dřív).
- `OVERLAY_HEAD_PALETTE`: `zlata-modra` (výchozí), `tiktok` (růžová + tyrkys), `zlata` (zlatá + fialová), `fialova`, `broskev`, `seda`.

## Blok „Aktuálně vybráno“ (9. 12. 2026, Jakub – 3. krok)
- `OVERLAY_SCORE_STYLE=card` (výchozí): vystouplá bílá kartička, popisek a spodní řádek písmem Inter (`collector/fonts/Inter-*.otf`, licence OFL), částka původním písmem (tučně, zlatě, menší) + zlatá mince + „≈ Kč“, pruh 12 px s přechodem #FF3969 → #FF7A59.
- Osa pročištěná: nic se neukazuje dopředu (dřív šedé budoucí ikonky), výsledek duelu = tečka na ose (výhra zelená, prohra tmavě červená, remíza šedá), překrývající se dárky se slijí (zůstane větší), skóre duelů barevně.
- Další volby: `clean` (jen uklizená osa ve starém vzhledu), `tiles` (bez osy – dlaždice do konce / duely / největší dar), `classic` (jako dřív).

## Podhlavička „Celkově – top 3“ (10. 12. 2026, Jakub – 4. krok)
- `OVERLAY_SUBHEAD=band` (výchozí): nižší pruh v barvě hlavičky žebříčku (zlatá), zlatý nadpis a datum „od …“, jemné linky nad a pod. Vypne se i s `OVERLAY_HEAD_TINT=off`.
- Další volby: `pill` (zlatý štítek), `divider` (čára – nápis uprostřed – čára, datum pod ním), `classic` (jako dřív).

## Patička žebříčku s adresou webu (10. 12. 2026, Jakub – 5. krok)
- `OVERLAY_FOOTER=line` (výchozí): adresa webu uprostřed dole, nad ní jemná zlatá linka. Další volby `strip` (podbarvená zlatá patička), `classic` (vlevo jako dřív).

## Zlaté oznámení daru v komentářích (10. 12. 2026, Jakub – 6. krok)
- Dar s originální animací TikToku / obličejový dar se v chatu ukáže jako vystouplá zlatá kartička (`OVERLAY_GIFT_NOTE=card`, výchozí): přechod #FFF6CF → #FFE28A, spodní hrana, lesk, stín; vlevo obrázek dárku (jinak 🎁), řádek 1 „**jméno** poslal(a) **dárek ×N**“, řádek 2 „N coinů ≈ Kč“. Dlouhé názvy se zkracují (nejdřív dárek, pak jméno).
- `classic` = původní zlatý pruh s textem.
- 10. 12.: ostatní události v chatu (efekt, pauza, připnutý komentář, Galerie darů, příchod top dárce) jako fialové vystouplé kartičky (velká ikona + text), řídí se stejnou proměnnou `OVERLAY_GIFT_NOTE` (`classic` = staré růžové pruhy).
- 10. 12.: v chatu se už **neukazuje** Spark Box ani boost karty (kdo použil kartu / podporovatelé získali karty) – Jakub nechce.
- 10. 12.: hlavičky panelů i pruh „Celkově – top 3“ decentně 3D (`OVERLAY_HEAD_3D=1`, výchozí): svislý přechod světlejší → sytější, tenký lesk nahoře, tmavší spodní hrana s jemným stínem, nadpis s jemným světlým „raženým“ okrajem. `0` = ploché podbarvení.

## Pruh skóre duelu – živé čáry a zářící konec (10. 12. 2026, Jakub)
- Bílé „rychlostní“ čáry za koncem růžové kmitají (každá jiným tempem, perioda 0,48–0,71 s, délka 50–100 %), render to nezpomaluje. `OVERLAY_SPEED_ANIM=0` vypne.
- Konec růžové bez šipky: zářící okraj + světlé jádro, čáry do něj vbíhají až na konec (jako v aplikaci TikToku). `OVERLAY_BAR_TIP`: `glow` (výchozí), `arrow` (dřívější šipka), `spark` (jiskra), `none`.

## Slavnostní karta – nový RICO / PONGO / CHARLEY (10. 12. 2026, Jakub)
- Když se dárce během vysílání posune do celkového top 3, místo obyčejného nápisu se přes video ukáže na 7 s slavnostní karta (`build_title_card`): ztmavení, točící se paprsky v barvě medaile, tmavá karta s kovovým okrajem (zlato / stříbro / bronz), korunka, velká profilovka s kroužkem, „NOVÝ“ + titul (Anton, zablýskne), jméno, celková částka, „sesadil(a) z trůnu: …“ a padající konfety. Jen v obraze videa (ne přes panely).
- Snímek z karty jde mezi kandidáty na miniaturu; kapitola „@jméno je nový RICO“ zůstává.
- `OVERLAY_TITLE_CARD=0` vrátí původní jednoduchý nápis.

## Přehled smazaných / ztlumených komentářů (10. 12. 2026, Jakub)
- Místo červeného pruhu „🔇 Ztlumeno · N“ v seznamu se na dobu přehledu zčervená hlavička panelu komentářů („Ztlumené komentáře · N“ / „Smazané komentáře · N“ / „Smazané a ztlumené · N“) a pak se vrátí do modré; do seznamu se vejde víc komentářů. `OVERLAY_DEL_HEAD=bar` = dřívější pruh.
- Spodní hrana panelů zúžena na 3 px a stín pod hlavičkou na 3 px (šedé pruhy byly moc široké).
- 10. 12.: originální animace darů TikToku se nepřekrývají – jdou po sobě jako v aplikaci (další počká na konec předchozí + 0,3 s). Zlatá kartička v chatu a bublina ve videu zůstávají v čase daru. `OVERLAY_ANIM_QUEUE=0` vypne.
- 10. 12.: v přehledu smazaných / ztlumených se stejný text od více lidí (řetězovky „kopírujte“) sloučí do jednoho řádku „a, b a N další“ + text ×N; porovnává se bez diakritiky, velkých písmen a interpunkce. `OVERLAY_DEL_MERGE=0` vypne.
- 10. 12.: „Celkově – top 3“ bez podbarvení – jen zlatý nápis a datum mezi dvěma zlatými čarami 3 px (`OVERLAY_SUBHEAD=lines`, výchozí; `band` = dřívější zlatý pruh). Hlavičky nahoře zůstávají zlatá + modrá; ztlumené palety `jemna` / `velmi-jemna` jsou k dispozici v `OVERLAY_HEAD_PALETTE`.

## Zveřejnit z Telegramu, kompilace týdne, názvy Shorts, ▶️ momenty na webu (14. 12. 2026, Jakub)
- **Tlačítko „Zveřejnit“:** `render_job.upload_youtube` posílá zprávy s tlačítky (`youtube_api.publish_buttons`): u hlavního
  videa „🌍 Zveřejnit video“ (`ytp:<id>`) + „🌍 Zveřejnit vše (+N Shorts)“ (`ytpa:<id>`, seznam v `<cíl>/_youtube/<id>.publish.json`),
  u každého Shortu „🌍 Zveřejnit“. Obsluhuje malina (`tracker.publish_button` přes `telegram_button`):
  `YouTube.set_privacy()` = GET status + PUT celého statusu (vynechané `embeddable` / `publicStatsViewable` / `license`
  by videos.update vrátil na výchozí). Po úspěchu se tlačítka vymění za „✅ Zveřejněno“. Potřebuje scope `youtube` (má od 8. 12.).
- **Názvy Shorts:** `short_title()` = „{kdo} poslal(a) {dar ×N} za {Kč} 😱 | {kanál} #shorts“; kanál = začátek `YOUTUBE_TITLE`
  před „ – “ (`channel_name`). Částka v Kč kurzem dne vysílání (`thumb_rate` z overlaye). Vedle klipu `<short>.json`
  (`short_meta`: kdo, uid, dar, gift_id, počet, coiny, Kč, `clip_lead`) – podklad pro kompilaci. Popisek ve videu beze změny.
  `best_moments` rozdělen na `best_gifts` (události) + popisky.
- **Kompilace týdne:** `collector/weekly.py` + workflow „Kompilace týdne“ (`weekly.yml`, pondělí 5:41 UTC; ručně s volbou
  týdne / zkoušky `dry` / `force`). Shorts z `<cíl>/YouTube` podle data vysílání (po–ne), top `WEEKLY_TOP` (10) podle coinů,
  odpočet N → 1: 1920×1080, klip uprostřed (608×1080), pod ním rozmazaný, vlevo pořadí / profilovka / dárce / dar / Kč, vpravo
  „TOP DÁRKY TÝDNE“ + tečky odpočtu + web. Úvod 3,5 s, závěr 5 s (největší dar týdne, web, @Galeriehanby), kapitoly
  v popisu, odkazy na celá vysílání (ID z `_fronta/hotovo`), vlastní miniatura (TOP N DÁRKŮ TÝDNE + „až X Kč“ + snímek
  z 1. místa). Upload `WEEKLY_PRIVACY` (unlisted) + tlačítko Zveřejnit; `WEEKLY_PLAYLIST` volitelně. Hotový týden =
  `<cíl>/_kompilace/<pondělí>.json` (další běh nenahraje znovu). Starší Shorts bez `.json` → dar dopočítán z událostí
  (`best_gifts` nad events z úlohy v `_fronta/hotovo`; `_prace` drží 14 dní). Pod 3 Shorts se nevyrábí (zpráva na Telegram).
  Test lokálně: falešný rclone `/home/claude/wtest/bin/rclone` (remote `gdrive:` = složka), `--dry`.
- **▶️ Momenty na YouTube (detail dárce):** overlay zapíše `<video>.sync.json` {base, len} (čas ve videu = epoch − base,
  base = t0 − delay + offset − GIFT_LAG) → `render_overlays` složí úseky dílů {a, b, o} (spojené video: o = začátek dílu)
  → `<YouTube>/<video>.sync.json` → `render_job` po uploadu `<cíl>/_youtube/<id>.sync.json` → malina při spárování videa
  z RSS (`youtube_sync` → `video_sync_from_drive`) → RPC `set_video_sync` → tabulka `video_sync`. Web volá
  `donor_moments(p_streamer, p_user_id, p_limit)` (největší dary ve zveřejněných videích, čas 5 s před darem) → sekce
  „Momenty na YouTube“ s „▶ Přehrát“ (`watch?v=…&t=…s`). Funguje jen pro videa vyrobená od 14. 12. (starší časování nemají).
  **DB: `supabase/video_sync.sql` (kopie v schema.sql) – spustit v Supabase SQL Editoru** (MCP 14. 12. hlásil „nemáš oprávnění“).
- Malina po aktualizaci: `git pull` + `docker compose up -d --build` (tracker.py, youtube_api.py).
- **Kompilace bez našeho popisku (14. 12., Jakub):** ke každému Shortu se vyrábí i kopie bez „GALERIE HANBY“, popisku
  nahoře a odkazu „Celý záznam na YouTube“ na konci (`overlay.py --short --no-caption`) → `<cíl>/_kompilace/klipy/<stejný název>`
  (na YouTube se nenahrává). `weekly.py` ji bere přednostně, jinak Short s popiskem. Vypnutí: `YOUTUBE_SHORTS_CLEAN=0`.
  Vodoznak webu dole i bubliny darů zůstávají.
- **Miniatura kompilace = chvíle animace daru (14. 12., Jakub):** overlay u Shortu zapíše `<short>.thumbs.json` {t} (nejcennější
  „gift“ moment z `ass.thumbs`, tj. animace dárku) → `meta["thumb_t"]` v `<short>.json`. Starší Shorts bez `thumb_t`:
  `weekly.anim_moment` hledá od chvíle daru do +9 s snímek, který se nejvíc liší od obrazu těsně před darem (střed klipu, 4 fps).

## Banner „Adéla je právě LIVE“ (14. 12. 2026, Jakub schválil náhled)
- Web: `#livebn` nahoře v `<main>` (nad statistikami), jen když `live_now(p_streamer)` vrátí řádek (běžící vysílání).
  Obnova s ostatními daty á 10 s (`loadLive` v `refresh`). Obsah: profilovka hostitelky (TikTok CDN, záloha iniciála) s LIVE,
  „{LIVE_NAMES[účet] | nick} je právě LIVE“, délka vysílání, 👀 diváci a ⚔️ duel (jen když je stav ze sběrače mladší 2 min),
  název LIVE, tlačítko na `tiktok.com/@účet/live`, coiny / Kč (kurz dne vysílání) / dárci tohoto LIVE, top 3, poslední dar.
- DB (`supabase/live_now.sql`, kopie v schema.sql): tabulka `live_state` (stream_id → data jsonb), `set_live_state(p_stream_id,
  p_data)` (slučuje, jen běžící vysílání), `live_now(p_streamer)` (součty bez „rucne:“, top 3 s avatar_ver, poslední dar).
- Sběrač (`watch`): `live_push()` nejvýš 1× za 15 s (začátek / konec duelu hned): při připojení title / avatar / nick,
  `RoomUserSeqEvent.total` = diváci, duel z `state["battles"]` (soupeřka s nejvyšším skóre, naše / jejich body), po FINISH
  `battle: null`. Jen sběrač vlastníka (secret klíč). Bez SQL web banner nezobrazí (chyba RPC se tiše přejde).

## Miniatury – obraz na středu (1. 1. 2027)
- Samotná Adéla (bez duelu) byla na miniatuře vpravo: `find_video()` na pozadí „břidlice“ (od 15. 12.) přibral i kus pozadí
  vlevo. `center_video()` teď bere polohu z overlaye (`views` / `canvas` v `.thumbs.json`), měření je jen záloha.
  Obraz se posouvá i se stínem (`_slide`), uvolněné pozadí se doplní roztažením (bez barevného pruhu).
