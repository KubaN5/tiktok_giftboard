-- TikTok LIVE gift leaderboard – schéma pro Supabase (Postgres)
-- Spusť v Supabase: SQL Editor -> New query -> vložit -> Run. Skript je idempotentní.
-- Pozn.: advisor hlásí 'SECURITY DEFINER function executable by anon' – je to záměr:
-- web smí volat jen tyto read-only funkce, tabulky samotné veřejně čitelné nejsou.

-- ---------------------------------------------------------------- tabulky
create table if not exists public.streamers (
    name        text primary key,
    created_at  timestamptz not null default now()
);

create table if not exists public.streams (
    id          bigint generated always as identity primary key,
    streamer    text        not null references public.streamers(name) on delete cascade,
    room_id     text        not null,
    started_at  timestamptz not null default now(),
    ended_at    timestamptz,
    unique (streamer, room_id)
);

create table if not exists public.gifts (
    id          bigint generated always as identity primary key,
    stream_id   bigint      not null references public.streams(id) on delete cascade,
    streamer    text        not null,
    ts          timestamptz not null default now(),
    user_id     text        not null,          -- interní TikTok ID (stabilní i po přejmenování)
    unique_id   text,                          -- @handle v době daru
    nickname    text,
    gift_id     bigint,
    gift_name   text,
    count       integer     not null,
    diamonds    integer     not null,
    msg_id      text        unique             -- TikTok msg_id: brání dvojímu započtení při 2 sběračích
);
alter table public.gifts add column if not exists msg_id text;  -- pro starší instalace
do $$ begin
  if not exists (select 1 from pg_constraint where conname = 'gifts_msg_id_key') then
    alter table public.gifts add constraint gifts_msg_id_key unique (msg_id);
  end if;
end $$;

-- Heartbeat sběračů: každý běžící sběrač sem každých ~30 s zapíše, že žije (web ukazuje online/offline)
create table if not exists public.collectors (
    name            text primary key,              -- COLLECTOR_NAME nebo název počítače
    started_at      timestamptz not null default now(),
    last_seen       timestamptz not null default now(),
    streamers       text[]      not null default '{}',  -- hlídané účty
    live            text[]      not null default '{}',  -- účty, jejichž LIVE právě sbírá
    recording       text[]      not null default '{}',  -- účty, jejichž LIVE právě nahrává
    record_enabled  boolean     not null default false
);

create index if not exists ix_gifts_streamer_ts on public.gifts (streamer, ts);
create index if not exists ix_gifts_stream      on public.gifts (stream_id);
create index if not exists ix_gifts_user_ts     on public.gifts (user_id, ts desc);
create index if not exists ix_streams_streamer  on public.streams (streamer, started_at desc);

-- ---------------------------------------------------------------- zabezpečení
-- RLS zapnuté bez politik = přes veřejný (anon/publishable) klíč nejdou tabulky číst ani měnit.
-- Web čte jen přes funkce níže. Sběrač zapisuje secret/service_role klíčem, který RLS obchází.
alter table public.streamers enable row level security;
alter table public.streams   enable row level security;
alter table public.gifts     enable row level security;
alter table public.collectors enable row level security;

-- Sběrač zapisuje secret klíčem = role service_role. Novější projekty jí práva k tabulkám
-- nepřidělují automaticky (jinak: "permission denied for table streamers", 403).
grant usage on schema public to service_role;
grant select, insert, update on public.streamers, public.streams, public.gifts to service_role;
grant select, insert, update on public.collectors to service_role;
grant usage, select on all sequences in schema public to service_role;

-- ---------------------------------------------------------------- profilové fotky dárců
-- Sběrač (secret klíč) fotku stáhne z TikToku a nahraje do veřejného bucketu avatars jako avatars/<user_id>
-- (odkazy z TikToku po pár dnech vyprší, uložená kopie ne). Tabulka avatars říká, kdo fotku má a kdy se
-- naposledy obnovila (web podle toho mění ?v= v adrese, aby prohlížeč nebral starou z cache).
create table if not exists public.avatars (
    user_id    text primary key,
    updated_at timestamptz not null default now()
);
alter table public.avatars enable row level security;
grant select, insert, update on public.avatars to service_role;
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('avatars', 'avatars', true, 524288,
        array['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'image/heic'])
on conflict (id) do update set public = true, file_size_limit = excluded.file_size_limit,
                               allowed_mime_types = excluded.allowed_mime_types;

-- Obrázky darů (růže, labuť…): sběrač je při prvním výskytu daru za běh uloží do veřejného bucketu gifts
-- jako gifts/<gift_id>; tabulka gift_images říká, který dar obrázek má (web podle updated_at mění ?v=).
create table if not exists public.gift_images (
    gift_id    bigint primary key,
    updated_at timestamptz not null default now()
);
alter table public.gift_images enable row level security;
grant select, insert, update on public.gift_images to service_role;
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('gifts', 'gifts', true, 524288,
        array['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'image/heic'])
on conflict (id) do update set public = true, file_size_limit = excluded.file_size_limit,
                               allowed_mime_types = excluded.allowed_mime_types;

-- ---------------------------------------------------------------- funkce pro web
-- Ve výběru jen účty s nějakým vysíláním, nebo hlídané sběračem aktivním za posledních 30 dní
-- (překlep v STREAMERS po opravě a restartu sběrače sám zmizí).
create or replace function public.list_streamers()
returns table (name text, live boolean)
language sql stable security definer set search_path = public as $$
    select s.name,
           exists (select 1 from streams st where st.streamer = s.name and st.ended_at is null)
    from streamers s
    where exists (select 1 from streams st where st.streamer = s.name)
       or exists (select 1 from collectors c where s.name = any (c.streamers)
                                              and c.last_seen > now() - interval '30 days')
    order by s.name;
$$;

create or replace function public.list_streams(p_streamer text)
returns table (id bigint, started_at timestamptz, ended_at timestamptz, diamonds bigint, gifters bigint)
language sql stable security definer set search_path = public as $$
    select st.id, st.started_at, st.ended_at,
           coalesce(sum(g.diamonds), 0)::bigint,
           count(distinct g.user_id)::bigint
    from streams st
    left join gifts g on g.stream_id = st.id
    where st.streamer = lower(ltrim(p_streamer, '@'))
    group by st.id
    order by st.started_at desc;      -- bez stropu (dřív 200 → po 200. vysílání chyběla starší ve výběru i v součtech)
$$;

-- p_period: all | 24h | today (od začátku dne TikLeap) | 7d | 30d | last (poslední vysílání)
--           | range (p_from–p_to včetně, dny TikLeap); p_stream_id má přednost
-- p_search: hledání v @handle / přezdívce; pořadí (rank) zůstává celkové, filtruje se až po očíslování
-- prev_rank: pořadí ve stejném období bez posledního vysílání (šipky ▲/▼ „oproti stavu před posledním LIVE“);
--            u jednoho vysílání (p_stream_id / last) null. is_new: první dar vůbec poslal v posledním vysílání (nováček).
drop function if exists public.leaderboard(text, text, bigint, int);
drop function if exists public.leaderboard(text, text, bigint, int, text);  -- změna návratových sloupců (avatar_ver)
drop function if exists public.leaderboard(text, text, bigint, int, text, date, date);  -- od 29. 11. + prev_rank, is_new
create or replace function public.leaderboard(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_limit     int    default 100,
    p_search    text   default null,
    p_from      date   default null,
    p_to        date   default null
)
returns table (rank bigint, user_id text, unique_id text, nickname text,
               diamonds bigint, gifts bigint, streams bigint, last_ts timestamptz, avatar_ver bigint,
               prev_rank bigint, is_new boolean)
language sql stable security definer set search_path = public as $$
    with params as (
        select lower(ltrim(p_streamer, '@')) as streamer,
               coalesce(
                   p_stream_id,
                   case when p_period = 'last' then
                       coalesce((select id from streams
                                 where streamer = lower(ltrim(p_streamer, '@'))
                                 order by started_at desc limit 1), -1)
                   end
               ) as stream_id,
               case p_period
                   when '24h' then now() - interval '24 hours'
                   when 'today' then date_trunc('day', now() at time zone 'Etc/GMT-2') at time zone 'Etc/GMT-2'
                   when '7d'  then now() - interval '7 days'
                   when '30d' then now() - interval '30 days'
                   when 'range' then p_from::timestamp at time zone 'Etc/GMT-2'
               end as since,
               case when p_period = 'range' and p_to is not null
                    then (p_to + 1)::timestamp at time zone 'Etc/GMT-2' end as until,
               nullif(lower(ltrim(btrim(coalesce(p_search, '')), '@')), '') as q,
               (select id from streams where streamer = lower(ltrim(p_streamer, '@'))
                order by started_at desc limit 1) as last_id
    ),
    agg as (
        select g.user_id,
               sum(g.diamonds)::bigint            as diamonds,
               sum(g.count)::bigint               as gifts,
               count(distinct g.stream_id)::bigint as streams,
               max(g.ts)                          as last_ts
        from gifts g, params p
        where g.streamer = p.streamer
          and (p.stream_id is null or g.stream_id = p.stream_id)
          and (p.stream_id is not null or p.since is null or g.ts >= p.since)
          and (p.stream_id is not null or p.until is null or g.ts < p.until)
        group by g.user_id
    ),
    prev as (     -- stejné období bez posledního vysílání
        select x.user_id, row_number() over (order by x.diamonds desc, x.last_ts) as prev_rank
        from (select g.user_id, sum(g.diamonds) as diamonds, max(g.ts) as last_ts
              from gifts g, params p
              where p.stream_id is null and g.streamer = p.streamer
                and g.stream_id is distinct from p.last_id
                and (p.since is null or g.ts >= p.since)
                and (p.until is null or g.ts < p.until)
              group by g.user_id) x
    ),
    firsts as (   -- ve kterém vysílání poslal dárce úplně první dar
        select distinct on (g.user_id) g.user_id, g.stream_id
        from gifts g join agg a using (user_id), params p
        where g.streamer = p.streamer
        order by g.user_id, g.ts
    ),
    latest as (   -- poslední známý @handle a přezdívka
        select distinct on (g.user_id) g.user_id, g.unique_id, g.nickname
        from gifts g join agg a using (user_id)
        order by g.user_id, g.ts desc
    ),
    ranked as (
        select row_number() over (order by a.diamonds desc, a.last_ts) as rank,
               a.user_id, l.unique_id, l.nickname, a.diamonds, a.gifts, a.streams, a.last_ts,
               extract(epoch from av.updated_at)::bigint as avatar_ver,
               pr.prev_rank,
               coalesce(f.stream_id = (select last_id from params), false) as is_new
        from agg a join latest l using (user_id)
        left join avatars av on av.user_id = a.user_id
        left join prev pr on pr.user_id = a.user_id
        left join firsts f on f.user_id = a.user_id
    )
    select r.* from ranked r, params p
    where p.q is null
       or position(p.q in lower(coalesce(r.unique_id, ''))) > 0
       or position(p.q in lower(coalesce(r.nickname, ''))) > 0
       or r.user_id = p.q
    order by r.rank
    limit least(greatest(p_limit, 1), 5000);
$$;

-- Největší jednotlivý dar v období / vysílání (série růží = jeden dar s count > 1)
drop function if exists public.top_gift(text, text, bigint);   -- nové návratové sloupce (gift_id, image_ver); od 25. 11. + p_from/p_to
create or replace function public.top_gift(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_from      date   default null,
    p_to        date   default null
)
returns table (diamonds integer, gift_name text, count integer, user_id text, unique_id text, nickname text,
               ts timestamptz, gift_id bigint, image_ver bigint)
language sql stable security definer set search_path = public as $$
    with params as (
        select lower(ltrim(p_streamer, '@')) as streamer,
               coalesce(
                   p_stream_id,
                   case when p_period = 'last' then
                       coalesce((select id from streams
                                 where streamer = lower(ltrim(p_streamer, '@'))
                                 order by started_at desc limit 1), -1)
                   end
               ) as stream_id,
               case p_period
                   when '24h' then now() - interval '24 hours'
                   when 'today' then date_trunc('day', now() at time zone 'Etc/GMT-2') at time zone 'Etc/GMT-2'
                   when '7d'  then now() - interval '7 days'
                   when '30d' then now() - interval '30 days'
                   when 'range' then p_from::timestamp at time zone 'Etc/GMT-2'
               end as since,
               case when p_period = 'range' and p_to is not null
                    then (p_to + 1)::timestamp at time zone 'Etc/GMT-2' end as until
    )
    select g.diamonds, g.gift_name, g.count, g.user_id, g.unique_id, g.nickname, g.ts,
           g.gift_id, extract(epoch from gi.updated_at)::bigint
    from gifts g cross join params p
    left join gift_images gi on gi.gift_id = g.gift_id
    where g.streamer = p.streamer
      and (p.stream_id is null or g.stream_id = p.stream_id)
      and (p.stream_id is not null or p.since is null or g.ts >= p.since)
      and (p.stream_id is not null or p.until is null or g.ts < p.until)
    order by g.diamonds desc, g.ts
    limit 1;
$$;

-- Součty za období / vysílání ze všech darů (nezávisle na tom, kolik dárců web zobrazuje)
drop function if exists public.leaderboard_totals(text, text, bigint);   -- od 25. 11. + p_from/p_to
create or replace function public.leaderboard_totals(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_from      date   default null,
    p_to        date   default null
)
returns table (diamonds bigint, gifts bigint, donors bigint, top_diamonds bigint)
language sql stable security definer set search_path = public as $$
    with params as (
        select lower(ltrim(p_streamer, '@')) as streamer,
               coalesce(
                   p_stream_id,
                   case when p_period = 'last' then
                       coalesce((select id from streams
                                 where streamer = lower(ltrim(p_streamer, '@'))
                                 order by started_at desc limit 1), -1)
                   end
               ) as stream_id,
               case p_period
                   when '24h' then now() - interval '24 hours'
                   when 'today' then date_trunc('day', now() at time zone 'Etc/GMT-2') at time zone 'Etc/GMT-2'
                   when '7d'  then now() - interval '7 days'
                   when '30d' then now() - interval '30 days'
                   when 'range' then p_from::timestamp at time zone 'Etc/GMT-2'
               end as since,
               case when p_period = 'range' and p_to is not null
                    then (p_to + 1)::timestamp at time zone 'Etc/GMT-2' end as until
    ),
    per_user as (
        select g.user_id, sum(g.diamonds)::bigint as diamonds, sum(g.count)::bigint as gifts
        from gifts g, params p
        where g.streamer = p.streamer
          and (p.stream_id is null or g.stream_id = p.stream_id)
          and (p.stream_id is not null or p.since is null or g.ts >= p.since)
          and (p.stream_id is not null or p.until is null or g.ts < p.until)
        group by g.user_id
    )
    select coalesce(sum(diamonds), 0)::bigint, coalesce(sum(gifts), 0)::bigint,
           count(*)::bigint, coalesce(max(diamonds), 0)::bigint
    from per_user;
$$;

-- Stav sběračů pro web; online = heartbeat za poslední 2 minuty
create or replace function public.collector_status()
returns table (name text, online boolean, last_seen timestamptz, started_at timestamptz,
               streamers text[], live text[], recording text[], record_enabled boolean)
language sql stable security definer set search_path = public as $$
    select c.name, c.last_seen > now() - interval '2 minutes', c.last_seen, c.started_at,
           c.streamers, c.live, c.recording, c.record_enabled
    from collectors c
    where c.last_seen > now() - interval '30 days'
    order by c.last_seen desc;
$$;

revoke all on function public.list_streamers()                       from public, anon, authenticated;
revoke all on function public.list_streams(text)                     from public, anon, authenticated;
revoke all on function public.leaderboard(text, text, bigint, int, text, date, date) from public, anon, authenticated;
revoke all on function public.leaderboard_totals(text, text, bigint, date, date) from public, anon, authenticated;
revoke all on function public.top_gift(text, text, bigint, date, date) from public, anon, authenticated;
revoke all on function public.collector_status()                     from public, anon, authenticated;
grant execute on function public.list_streamers()                     to anon, authenticated;
grant execute on function public.list_streams(text)                   to anon, authenticated;
grant execute on function public.leaderboard(text, text, bigint, int, text, date, date) to anon, authenticated;
grant execute on function public.leaderboard_totals(text, text, bigint, date, date)  to anon, authenticated;
grant execute on function public.top_gift(text, text, bigint, date, date)  to anon, authenticated;
-- sběrač (secret klíč = service_role) bere top dárce do popisu videa pro YouTube
grant execute on function public.leaderboard(text, text, bigint, int, text, date, date) to service_role;
-- sběrač: archiv záznamů z YouTube + hlídání „dlouho bez LIVE“ (od konce posledního vysílání)
grant execute on function public.list_streams(text) to service_role;
grant execute on function public.leaderboard_totals(text, text, bigint, date, date) to service_role;
grant execute on function public.top_gift(text, text, bigint, date, date) to service_role;

-- Detail dárce (okno po klepnutí na řádek žebříčku): součty, pořadí celkem, první / poslední / největší dar,
-- oblíbený dar a mince po vysíláních (od jeho prvního daru, nejvýš 40 posledních vysílání, i ta bez daru).
create or replace function public.donor_detail(p_streamer text, p_user_id text)
returns jsonb
language sql stable security definer set search_path = public as $$
    with s as (select lower(ltrim(p_streamer, '@')) as streamer),
    g as (select g.* from gifts g, s where g.streamer = s.streamer and g.user_id = p_user_id),
    tot as (select sum(diamonds)::bigint as diamonds, sum(count)::bigint as gifts,
                   count(distinct stream_id)::bigint as streams, min(ts) as first_ts, max(ts) as last_ts from g),
    totals as (select gg.user_id, sum(gg.diamonds) as d, max(gg.ts) as lt
               from gifts gg, s where gg.streamer = s.streamer group by gg.user_id),
    gj as (   -- dar jako JSON (s verzí obrázku daru)
        select g.id, jsonb_build_object('ts', g.ts, 'gift_name', g.gift_name, 'gift_id', g.gift_id, 'count', g.count,
               'diamonds', g.diamonds, 'image_ver', extract(epoch from gi.updated_at)::bigint) as j, g.ts, g.diamonds
        from g left join gift_images gi on gi.gift_id = g.gift_id
    ),
    fav as (
        select g.gift_id, max(g.gift_name) as gift_name, sum(g.count)::bigint as pieces, count(*)::bigint as times,
               sum(g.diamonds)::bigint as diamonds
        from g group by g.gift_id order by sum(g.count) desc, sum(g.diamonds) desc limit 1
    ),
    sts as (  -- vysílání od jeho prvního daru
        select st.id, st.started_at, st.ended_at from streams st, s, tot
        where st.streamer = s.streamer and tot.first_ts is not null
          and st.started_at >= (select min(st2.started_at) from streams st2 join g on g.stream_id = st2.id)
        order by st.started_at desc limit 40
    ),
    per as (  -- pořadí všech dárců v těchto vysíláních
        select gg.stream_id, gg.user_id, sum(gg.diamonds)::bigint as d,
               row_number() over (partition by gg.stream_id order by sum(gg.diamonds) desc, max(gg.ts)) as rk
        from gifts gg join sts on sts.id = gg.stream_id
        group by gg.stream_id, gg.user_id
    ),
    latest as (select unique_id, nickname from g order by ts desc limit 1)
    select case when (select diamonds from tot) is null then null else jsonb_build_object(
        'user_id', p_user_id,
        'unique_id', (select unique_id from latest),
        'nickname', (select nickname from latest),
        'avatar_ver', (select extract(epoch from updated_at)::bigint from avatars where user_id = p_user_id),
        'diamonds', tot.diamonds, 'gifts', tot.gifts, 'streams', tot.streams,
        'donors', (select count(*) from totals),
        'rank', (select count(*) + 1 from totals t, totals me
                 where me.user_id = p_user_id and (t.d > me.d or (t.d = me.d and t.lt < me.lt))),
        'first', (select j from gj order by ts limit 1),
        'last', (select j from gj order by ts desc limit 1),
        'biggest', (select j from gj order by diamonds desc, ts limit 1),
        'favorite', (select jsonb_build_object('gift_id', f.gift_id, 'gift_name', f.gift_name, 'pieces', f.pieces,
                            'times', f.times, 'diamonds', f.diamonds,
                            'image_ver', (select extract(epoch from updated_at)::bigint from gift_images where gift_id = f.gift_id))
                     from fav f),
        'per_stream', (select coalesce(jsonb_agg(jsonb_build_object(
                            'stream_id', sts.id, 'started_at', sts.started_at, 'live', sts.ended_at is null,
                            'diamonds', coalesce(per.d, 0), 'rank', per.rk) order by sts.started_at), '[]'::jsonb)
                       from sts left join per on per.stream_id = sts.id and per.user_id = p_user_id)
    ) end
    from tot;
$$;
revoke all on function public.donor_detail(text, text) from public, anon, authenticated;
grant execute on function public.donor_detail(text, text) to anon, authenticated, service_role;

-- Síň hanby (running joke s Adél): rekordy za celou dobu – největší dar, nejdelší série, nejsilnější vysílání,
-- rekordní den, nejvíc utracené za jedno vysílání, nejvíc dárců v jednom vysílání, nejvěrnější dárce.
create or replace function public.hall_of_shame(p_streamer text)
returns jsonb
language sql stable security definer set search_path = public as $$
    with s as (select lower(ltrim(p_streamer, '@')) as streamer),
    g as (select g.* from gifts g, s where g.streamer = s.streamer),
    who as (select distinct on (user_id) user_id, unique_id, nickname from g order by user_id, ts desc),
    av as (select user_id, extract(epoch from updated_at)::bigint as v from avatars),
    person as (select w.user_id, jsonb_build_object('user_id', w.user_id, 'unique_id', w.unique_id,
                      'nickname', w.nickname, 'avatar_ver', av.v) as j
               from who w left join av using (user_id)),
    per_stream as (select g.stream_id, sum(g.diamonds)::bigint as d, count(distinct g.user_id)::bigint as donors
                   from g group by g.stream_id),
    per_su as (select g.stream_id, g.user_id, sum(g.diamonds)::bigint as d from g group by g.stream_id, g.user_id),
    per_day as (select (g.ts at time zone 'Etc/GMT-2')::date as day, sum(g.diamonds)::bigint as d,
                       count(distinct g.user_id)::bigint as donors
                from g group by 1),
    loyal as (select g.user_id, count(distinct g.stream_id)::bigint as n, sum(g.diamonds)::bigint as d
              from g group by g.user_id),
    -- debut: vysílání, ve kterém dárce poslal první dar vůbec; první zachycené vysílání se nepočítá
    -- (sběr začal 24. 11., dárci z něj nemusí být noví)
    first_su as (select distinct on (g.user_id) g.user_id, g.stream_id from g
                 where g.stream_id is not null order by g.user_id, g.ts),
    debut as (select f.user_id, f.stream_id, su.d from first_su f join per_su su using (stream_id, user_id)
              where f.stream_id <> (select g.stream_id from g where g.stream_id is not null order by g.ts limit 1)),
    top_ids as (select (select id from g order by diamonds desc, ts limit 1) as big,
                       (select id from g order by count desc, ts limit 1) as combo),
    gift_j as (select g.id, jsonb_build_object('ts', g.ts, 'gift_name', g.gift_name, 'gift_id', g.gift_id,
                      'count', g.count, 'diamonds', g.diamonds,
                      'image_ver', (select extract(epoch from updated_at)::bigint from gift_images gi where gi.gift_id = g.gift_id),
                      'who', (select j from person p where p.user_id = g.user_id)) as j
               from g, top_ids t where g.id in (t.big, t.combo)),   -- JSON jen pro dva vybrané dary
    stream_j as (select ps.stream_id, jsonb_build_object('stream_id', ps.stream_id, 'started_at', st.started_at,
                        'diamonds', ps.d, 'donors', ps.donors,
                        'top', (select p.j || jsonb_build_object('diamonds', su.d) from per_su su join person p using (user_id)
                                where su.stream_id = ps.stream_id order by su.d desc limit 1)) as j
                 from per_stream ps join streams st on st.id = ps.stream_id)
    select jsonb_build_object(
        'streams', (select count(*) from per_stream),
        'biggest_gift', (select gj.j from gift_j gj, top_ids t where gj.id = t.big),
        'longest_combo', (select gj.j from gift_j gj, top_ids t where gj.id = t.combo),
        'best_stream', (select sj.j from per_stream ps join stream_j sj using (stream_id) order by ps.d desc limit 1),
        'most_donors', (select sj.j from per_stream ps join stream_j sj using (stream_id) order by ps.donors desc, ps.d desc limit 1),
        'best_day', (select jsonb_build_object('day', day, 'diamonds', d, 'donors', donors) from per_day order by d desc limit 1),
        'big_spender', (select p.j || jsonb_build_object('diamonds', su.d, 'stream_id', su.stream_id, 'started_at', st.started_at)
                        from per_su su join person p using (user_id) join streams st on st.id = su.stream_id
                        order by su.d desc limit 1),
        'loyal', (select p.j || jsonb_build_object('streams', l.n, 'diamonds', l.d)
                  from loyal l join person p using (user_id) order by l.n desc, l.d desc limit 1),
        'debut', (select p.j || jsonb_build_object('diamonds', d.d, 'stream_id', d.stream_id, 'started_at', st.started_at)
                  from debut d join person p using (user_id) join streams st on st.id = d.stream_id
                  order by d.d desc limit 1)
    );
$$;
revoke all on function public.hall_of_shame(text) from public, anon, authenticated;
grant execute on function public.hall_of_shame(text) to anon, authenticated, service_role;

grant execute on function public.collector_status()                   to anon, authenticated;

-- ---------------------------------------------------------------- sběrače u jiných lidí (tokeny)
-- Cizí sběrač nedostane secret klíč. Dostane jen veřejný (publishable) klíč + vlastní token a zapisuje
-- výhradně přes funkce collector_* níže: umí přidat vysílání, dary a heartbeat, nic nečte, nemění ani nemaže.
-- Token se ukládá jen jako SHA-256 hash. Správa (jen SQL Editor / secret klíč, ne veřejně):
--   select public.create_collector_token('Petr', array['a_d_e_ll_o_ff_i_c_i_a_l_']);  -- vrátí token (jen jednou)
--   select public.revoke_collector_token('Petr');                                       -- zablokuje
--   delete from public.gifts where collector = 'Petr';                                  -- smaže jeho dary
create table if not exists public.collector_tokens (
    name        text primary key,                 -- jméno sběrače na webu
    token_hash  text not null unique,             -- sha256(token) hex
    streamers   text[],                           -- povolené účty; null = libovolný
    created_at  timestamptz not null default now(),
    revoked_at  timestamptz
);
alter table public.collector_tokens enable row level security;

alter table public.gifts add column if not exists collector text;  -- kdo dar zapsal (jen u tokenových sběračů)

-- Ověří token (a volitelně povolený účet); vrátí jméno sběrače. Jen pro interní použití.
create or replace function public._collector_auth(p_token text, p_streamer text default null)
returns text
language plpgsql stable security definer set search_path = public as $$
declare t collector_tokens;
begin
    select * into t from collector_tokens
    where token_hash = encode(sha256(convert_to(coalesce(p_token, ''), 'UTF8')), 'hex')
      and revoked_at is null;
    if not found then
        raise exception 'Neplatný nebo zablokovaný token sběrače' using errcode = '28000';
    end if;
    if p_streamer is not null and t.streamers is not null and not (p_streamer = any (t.streamers)) then
        raise exception 'Sběrač % nemá povolený účet @%', t.name, p_streamer using errcode = '42501';
    end if;
    return t.name;
end $$;

-- Při startu: ověří token a účty, založí účty pro web; vrátí jméno sběrače.
create or replace function public.collector_register(p_token text, p_streamers text[])
returns text
language plpgsql volatile security definer set search_path = public as $$
declare n text; s text;
begin
    n := _collector_auth(p_token);
    foreach s in array coalesce(p_streamers, '{}') loop
        s := lower(ltrim(s, '@'));
        perform _collector_auth(p_token, s);
        insert into streamers(name) values (s) on conflict do nothing;
    end loop;
    return n;
end $$;

-- Začátek / znovupřipojení k vysílání; vrátí id vysílání.
create or replace function public.collector_open_stream(p_token text, p_streamer text, p_room_id text)
returns bigint
language plpgsql volatile security definer set search_path = public as $$
declare s text := lower(ltrim(p_streamer, '@')); sid bigint;
begin
    perform _collector_auth(p_token, s);
    insert into streamers(name) values (s) on conflict do nothing;
    insert into streams(streamer, room_id) values (s, p_room_id)
    on conflict (streamer, room_id) do update set ended_at = null
    returning id into sid;
    return sid;
end $$;

create or replace function public.collector_close_stream(p_token text, p_stream_id bigint)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    select streamer into s from streams where id = p_stream_id;
    if s is null then return; end if;
    perform _collector_auth(p_token, s);
    update streams set ended_at = now() where id = p_stream_id and ended_at is null;
end $$;

create or replace function public.collector_heartbeat(
    p_token text, p_started_at timestamptz, p_streamers text[],
    p_live text[], p_recording text[], p_record_enabled boolean)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare n text;
begin
    n := _collector_auth(p_token);
    insert into collectors(name, started_at, last_seen, streamers, live, recording, record_enabled)
    values (n, coalesce(p_started_at, now()), now(), coalesce(p_streamers, '{}'),
            coalesce(p_live, '{}'), coalesce(p_recording, '{}'), coalesce(p_record_enabled, false))
    on conflict (name) do update set
        started_at = excluded.started_at, last_seen = now(), streamers = excluded.streamers,
        live = excluded.live, recording = excluded.recording, record_enabled = excluded.record_enabled;
end $$;

-- Dávka darů (max 500). Dar se zapíše jen k vysílání povoleného účtu; duplicitní msg_id se přeskočí.
-- Vrátí počet nově zapsaných darů.
create or replace function public.collector_add_gifts(p_token text, p_gifts jsonb)
returns integer
language plpgsql volatile security definer set search_path = public as $$
declare n text; t collector_tokens; cnt integer;
begin
    n := _collector_auth(p_token);
    select * into t from collector_tokens where name = n;
    if jsonb_typeof(p_gifts) <> 'array' or jsonb_array_length(p_gifts) > 500 then
        raise exception 'p_gifts musí být pole s nejvýš 500 dary' using errcode = '22023';
    end if;
    insert into gifts(stream_id, streamer, ts, user_id, unique_id, nickname,
                      gift_id, gift_name, count, diamonds, msg_id, collector)
    select g.stream_id, st.streamer, least(coalesce(g.ts, now()), now()), g.user_id,
           left(g.unique_id, 100), left(g.nickname, 200), g.gift_id, left(g.gift_name, 100),
           g.count, g.diamonds, g.msg_id, n
    from jsonb_to_recordset(p_gifts) as g(stream_id bigint, streamer text, ts timestamptz, user_id text,
             unique_id text, nickname text, gift_id bigint, gift_name text,
             count integer, diamonds integer, msg_id text)
    join streams st on st.id = g.stream_id and st.streamer = lower(ltrim(g.streamer, '@'))
    where g.user_id is not null and g.count between 1 and 100000 and g.diamonds between 0 and 100000000
      and (t.streamers is null or st.streamer = any (t.streamers))
    on conflict (msg_id) do nothing;
    get diagnostics cnt = row_count;
    return cnt;
end $$;

-- Správa tokenů – jen pro vlastníka (SQL Editor / secret klíč), ne pro web ani cizí sběrač.
create or replace function public.create_collector_token(p_name text, p_streamers text[] default null)
returns text
language plpgsql volatile security definer set search_path = public as $$
declare tok text; n text := btrim(p_name);
begin
    if n is null or n = '' or length(n) > 60 then
        raise exception 'Jméno sběrače: 1–60 znaků';
    end if;
    if exists (select 1 from collectors c where c.name = n)
       and not exists (select 1 from collector_tokens ct where ct.name = n) then
        raise exception 'Jméno % už používá jiný sběrač', n;
    end if;
    tok := 'gbc_' || replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', '');
    insert into collector_tokens(name, token_hash, streamers, revoked_at)
    values (n, encode(sha256(convert_to(tok, 'UTF8')), 'hex'),
            case when p_streamers is not null then coalesce(
                (select array_agg(lower(ltrim(x, '@'))) from unnest(p_streamers) x), '{}') end, null)
    on conflict (name) do update set token_hash = excluded.token_hash, streamers = excluded.streamers,
                                     created_at = now(), revoked_at = null;
    return tok;
end $$;

create or replace function public.revoke_collector_token(p_name text)
returns boolean
language sql volatile security definer set search_path = public as $$
    with u as (update collector_tokens set revoked_at = now()
               where name = p_name and revoked_at is null returning 1)
    select exists (select 1 from u);
$$;

-- Supabase dává nové funkce automaticky k dispozici anon/authenticated → vše nejdřív odebrat.
revoke all on function public._collector_auth(text, text)                        from public, anon, authenticated;
revoke all on function public.collector_register(text, text[])                   from public, anon, authenticated;
revoke all on function public.collector_open_stream(text, text, text)            from public, anon, authenticated;
revoke all on function public.collector_close_stream(text, bigint)               from public, anon, authenticated;
revoke all on function public.collector_heartbeat(text, timestamptz, text[], text[], text[], boolean)
                                                                                  from public, anon, authenticated;
revoke all on function public.collector_add_gifts(text, jsonb)                   from public, anon, authenticated;
revoke all on function public.create_collector_token(text, text[])               from public, anon, authenticated;
revoke all on function public.revoke_collector_token(text)                       from public, anon, authenticated;
grant execute on function public.collector_register(text, text[])                to anon;
grant execute on function public.collector_open_stream(text, text, text)         to anon;
grant execute on function public.collector_close_stream(text, bigint)            to anon;
grant execute on function public.collector_heartbeat(text, timestamptz, text[], text[], text[], boolean) to anon;
grant execute on function public.collector_add_gifts(text, jsonb)                to anon;

-- ---------------------------------------------------------------- výpadky sběru
-- Každý heartbeat sběrače (á 30 s) s účtem v poli `live` prodlouží úsek pokrytí; když heartbeat > 90 s chybí
-- (pád PC, výpadek sítě, odpojení od LIVE), začne nový úsek. Výpadek = čas vysílání, který žádný úsek nepokrývá.
create table if not exists public.coverage (
    id          bigint generated always as identity primary key,
    collector   text        not null,
    streamer    text        not null,
    stream_id   bigint      references public.streams(id) on delete cascade,
    started_at  timestamptz not null default now(),
    last_seen   timestamptz not null default now()
);
create index if not exists ix_coverage_stream on public.coverage (stream_id, started_at);
alter table public.coverage enable row level security;

alter table public.streams add column if not exists room_started_at timestamptz;          -- skutečný začátek dle TikToku
alter table public.streams add column if not exists end_uncertain boolean not null default false;  -- konec dopočten dodatečně

create or replace function public._track_coverage()
returns trigger
language plpgsql security definer set search_path = public as $$
declare s text; sid bigint; cid bigint;
begin
    foreach s in array coalesce(new.live, '{}') loop
        select id into sid from streams where streamer = s and ended_at is null order by started_at desc limit 1;
        cid := null;
        update coverage set last_seen = now()
        where id = (select id from coverage
                    where collector = new.name and streamer = s and stream_id is not distinct from sid
                      and last_seen > now() - interval '90 seconds'
                    order by last_seen desc limit 1)
        returning id into cid;
        if cid is null then
            insert into coverage(collector, streamer, stream_id) values (new.name, s, sid);
        end if;
    end loop;
    return new;
end $$;
drop trigger if exists trg_track_coverage on public.collectors;
create trigger trg_track_coverage after insert or update on public.collectors
    for each row execute function public._track_coverage();

-- Uzavře visící vysílání účtu: konec = poslední zachycený okamžik (+15 s), označí se jako nejistý.
create or replace function public._close_streamer(p_streamer text)
returns integer
language plpgsql volatile security definer set search_path = public as $$
declare cnt integer;
begin
    update streams st set
        ended_at = greatest(st.started_at,
                            coalesce((select max(c.last_seen) + interval '15 seconds' from coverage c
                                      where c.stream_id = st.id), now())),
        end_uncertain = true
    where st.streamer = lower(ltrim(p_streamer, '@')) and st.ended_at is null;
    get diagnostics cnt = row_count;
    return cnt;
end $$;

create or replace function public.close_streamer(p_streamer text)      -- sběrač vlastníka (secret klíč)
returns integer language sql volatile security definer set search_path = public as $$
    select _close_streamer(p_streamer);
$$;

create or replace function public.collector_close_streamer(p_token text, p_streamer text)
returns integer
language plpgsql volatile security definer set search_path = public as $$
begin
    perform _collector_auth(p_token, lower(ltrim(p_streamer, '@')));
    return _close_streamer(p_streamer);
end $$;

-- Skutečný začátek vysílání (create_time z room info) – jen dřívější než naše připojení a max. 24 h zpět.
create or replace function public._set_room_start(p_stream_id bigint, p_started_at timestamptz)
returns void
language sql volatile security definer set search_path = public as $$
    update streams set room_started_at = p_started_at
    where id = p_stream_id and p_started_at <= started_at + interval '1 minute'
      and p_started_at > started_at - interval '24 hours'
      and (room_started_at is null or p_started_at < room_started_at);
$$;

create or replace function public.set_room_start(p_stream_id bigint, p_started_at timestamptz)
returns void language sql volatile security definer set search_path = public as $$
    select _set_room_start(p_stream_id, p_started_at);
$$;

create or replace function public.collector_room_start(p_token text, p_stream_id bigint, p_started_at timestamptz)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    select streamer into s from streams where id = p_stream_id;
    if s is null then return; end if;
    perform _collector_auth(p_token, s);
    perform _set_room_start(p_stream_id, p_started_at);
end $$;

-- Pro web: posledních N vysílání s pokrytím a seznamem výpadků (≥ 60 s).
create or replace function public.stream_coverage(p_streamer text, p_limit int default 20)
returns table (stream_id bigint, started_at timestamptz, ended_at timestamptz, live boolean, end_uncertain boolean,
               total_seconds integer, missing_seconds integer, gaps jsonb)
language sql stable security definer set search_path = public as $$
    with st as (
        select s.id, coalesce(least(s.room_started_at, s.started_at), s.started_at) as s0,
               coalesce(s.ended_at, now()) as s1, s.ended_at, s.end_uncertain
        from streams s
        where s.streamer = lower(ltrim(p_streamer, '@'))
        order by s.started_at desc
        limit least(greatest(p_limit, 1), 2000)
    ),
    cv as (       -- úseky pokrytí oříznuté na dobu vysílání (±15 s = polovina intervalu heartbeatu)
        select c.stream_id, greatest(c.started_at - interval '15 seconds', st.s0) as a,
               least(c.last_seen + interval '15 seconds', st.s1) as b
        from coverage c join st on st.id = c.stream_id
    ),
    ord as (
        select stream_id, a, b,
               max(b) over (partition by stream_id order by a, b rows between unbounded preceding and 1 preceding) as prev_end
        from cv where b > a
    ),
    edges as (select stream_id, min(a) as first_a, max(b) as last_b from ord group by stream_id),
    g as (
        select stream_id, prev_end as g0, a as g1 from ord where prev_end is not null and a > prev_end
        union all
        select st.id, st.s0, e.first_a from st join edges e on e.stream_id = st.id where e.first_a > st.s0
        union all
        select st.id, e.last_b, st.s1 from st join edges e on e.stream_id = st.id where e.last_b < st.s1
        union all
        select st.id, st.s0, st.s1 from st where not exists (select 1 from edges e where e.stream_id = st.id)
    ),
    big as (select * from g where g1 - g0 >= interval '60 seconds')
    select st.id, st.s0, st.ended_at, st.ended_at is null, st.end_uncertain,
           extract(epoch from st.s1 - st.s0)::int,
           coalesce((select sum(extract(epoch from b.g1 - b.g0))::int from big b where b.stream_id = st.id), 0),
           coalesce((select jsonb_agg(jsonb_build_object('from', b.g0, 'to', b.g1,
                                                         'seconds', extract(epoch from b.g1 - b.g0)::int) order by b.g0)
                     from big b where b.stream_id = st.id), '[]'::jsonb)
    from st
    order by st.s0 desc;
$$;

revoke all on function public._track_coverage()                                   from public, anon, authenticated;
revoke all on function public._close_streamer(text)                                from public, anon, authenticated;
revoke all on function public.close_streamer(text)                                 from public, anon, authenticated;
revoke all on function public.collector_close_streamer(text, text)                 from public, anon, authenticated;
revoke all on function public._set_room_start(bigint, timestamptz)                 from public, anon, authenticated;
revoke all on function public.set_room_start(bigint, timestamptz)                  from public, anon, authenticated;
revoke all on function public.collector_room_start(text, bigint, timestamptz)      from public, anon, authenticated;
revoke all on function public.stream_coverage(text, int)                           from public, anon, authenticated;
grant execute on function public.close_streamer(text)                              to service_role;
grant execute on function public.set_room_start(bigint, timestamptz)               to service_role;
grant execute on function public.collector_close_streamer(text, text)              to anon;
grant execute on function public.collector_room_start(text, bigint, timestamptz)   to anon;
grant execute on function public.stream_coverage(text, int)                        to anon, authenticated;

-- ---------------------------------------------------------------- návštěvnost webu
-- Jeden řádek na návštěvníka a den (anonymní náhodné ID z prohlížeče, žádná IP) -> tabulka zůstane malá.
-- Web zapisuje jen přes track_view(); čte pouze sběrač secret klíčem (týdenní souhrn na Telegram).
create table if not exists public.page_views (
    day         date        not null,
    visitor     text        not null,
    hits        integer     not null default 1,      -- počet návštěv (relací) toho dne
    first_seen  timestamptz not null default now(),
    last_seen   timestamptz not null default now(),
    primary key (day, visitor)
);
alter table public.page_views enable row level security;

-- Kdy už byl odeslán týdenní souhrn (week_start = pondělí hlášeného týdne).
create table if not exists public.visit_reports (
    week_start  date primary key,
    sent_at     timestamptz not null default now()
);
alter table public.visit_reports enable row level security;

create or replace function public.track_view(p_visitor text)
returns void language plpgsql security definer set search_path = public as $$
declare
    v text := left(coalesce(p_visitor, ''), 64);
    d date := (now() at time zone 'Europe/Prague')::date;
begin
    if length(v) < 8 then return; end if;
    if (select count(*) from page_views where day = d) >= 5000 then return; end if;   -- pojistka proti zahlcení
    insert into page_views (day, visitor) values (d, v)
    on conflict (day, visitor) do update set hits = page_views.hits + 1, last_seen = now();
end $$;

create or replace function public.visits_summary(p_from date, p_to date)
returns jsonb language sql stable security definer set search_path = public as $$
    select jsonb_build_object(
        'first_day', (select min(day) from page_views),
        'visitors',  (select count(distinct visitor) from page_views where day between p_from and p_to),
        'hits',      (select coalesce(sum(hits), 0) from page_views where day between p_from and p_to),
        'new_visitors', (select count(*) from (select visitor from page_views group by visitor
                                               having min(day) between p_from and p_to) x),
        'per_day',   coalesce((select jsonb_agg(jsonb_build_object('day', day, 'visitors', n, 'hits', h) order by day)
                               from (select day, count(*) as n, sum(hits) as h from page_views
                                     where day between p_from and p_to group by day) d), '[]'::jsonb));
$$;

revoke all on function public.track_view(text)            from public;
revoke all on function public.visits_summary(date, date)  from public, anon, authenticated;
grant execute on function public.track_view(text)         to anon, authenticated;
grant execute on function public.visits_summary(date, date) to service_role;
grant select, insert, update on public.visit_reports to service_role;   -- sběrač: kdy byl odeslán týdenní souhrn

-- ---------------------------------------------------------------- přehrávač LIVE na webu (od 25. 11.)
-- Sběrač při startu vysílání uloží přímou FLV adresu streamu z CDN TikToku (podepsaná, platí ~14 dní).
-- Web ji přehraje (mpegts.js) ve filtru „Poslední LIVE“, jen dokud vysílání běží.
alter table public.streams add column if not exists play_url text;

create or replace function public._set_play_url(p_stream_id bigint, p_url text)
returns void
language sql volatile security definer set search_path = public as $$
    update streams set play_url = p_url
    where id = p_stream_id and ended_at is null
      and p_url ~ '^https://[a-z0-9.-]+\.(tiktokcdn[a-z-]*|ttlivecdn|byteoversea|ibytedtos)\.(com|net)/'
      and length(p_url) < 2000;
$$;

create or replace function public.set_play_url(p_stream_id bigint, p_url text)     -- sběrač vlastníka (secret klíč)
returns void language sql volatile security definer set search_path = public as $$
    select _set_play_url(p_stream_id, p_url);
$$;

create or replace function public.collector_play_url(p_token text, p_stream_id bigint, p_url text)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    select streamer into s from streams where id = p_stream_id;
    if s is null then return; end if;
    perform _collector_auth(p_token, s);
    perform _set_play_url(p_stream_id, p_url);
end $$;

-- Pro web: běžící vysílání účtu s adresou videa (nic, když účet nevysílá nebo adresa chybí).
create or replace function public.live_player(p_streamer text)
returns table (stream_id bigint, play_url text)
language sql stable security definer set search_path = public as $$
    select id, play_url from streams
    where streamer = lower(ltrim(p_streamer, '@')) and ended_at is null and play_url is not null
    order by started_at desc
    limit 1;
$$;

revoke all on function public._set_play_url(bigint, text)                  from public, anon, authenticated;
revoke all on function public.set_play_url(bigint, text)                   from public, anon, authenticated;
revoke all on function public.collector_play_url(text, bigint, text)       from public, anon, authenticated;
revoke all on function public.live_player(text)                            from public, anon, authenticated;
grant execute on function public.set_play_url(bigint, text)                to service_role;
grant execute on function public.collector_play_url(text, bigint, text)    to anon;
grant execute on function public.live_player(text)                         to anon, authenticated;

-- ---------------------------------------------------------------- živé dění u přehrávače (od 25. 11.)
-- Komentáře, dary, duely (skóre, odpočet, top podporovatelé) z běžícího LIVE. Sběrač zapisuje po dávkách á 1 s,
-- web čte live_feed() á 2 s. Jen dočasně: řádky starší než 1 den se mažou při zápisu.
create table if not exists public.live_feed (
    id          bigint generated always as identity primary key,
    stream_id   bigint      not null references public.streams(id) on delete cascade,
    ts          timestamptz not null default now(),     -- čas události podle TikToku (create_time), jinak příjem
    kind        text        not null check (kind in ('comment', 'gift', 'battle', 'score', 'owner')),
    data        jsonb       not null
);
create index if not exists live_feed_stream_id on public.live_feed (stream_id, id);
create index if not exists live_feed_ts on public.live_feed (ts);
alter table public.live_feed enable row level security;

-- p_rows: [{stream_id, kind, ts (ms od 1970), data}]; vrací počet zapsaných
create or replace function public._add_live_feed(p_rows jsonb)
returns integer
language plpgsql volatile security definer set search_path = public as $$
declare n integer;
begin
    if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 500 then
        raise exception 'p_rows: čekám pole s nejvýš 500 řádky' using errcode = '22023';
    end if;
    delete from live_feed where ts < now() - interval '1 day';
    insert into live_feed (stream_id, ts, kind, data)
    select (r->>'stream_id')::bigint,
           coalesce(to_timestamp(nullif(r->>'ts', '')::double precision / 1000), now()),
           r->>'kind', r->'data'
    from jsonb_array_elements(p_rows) r
    join streams s on s.id = (r->>'stream_id')::bigint and s.ended_at is null
    where r->>'kind' in ('comment', 'gift', 'battle', 'score', 'owner')
      and jsonb_typeof(r->'data') = 'object' and length((r->'data')::text) < 8000;
    get diagnostics n = row_count;
    return n;
end $$;

create or replace function public.add_live_feed(p_rows jsonb)          -- sběrač vlastníka (secret klíč)
returns integer language sql volatile security definer set search_path = public as $$
    select _add_live_feed(p_rows);
$$;

create or replace function public.collector_live_feed(p_token text, p_rows jsonb)
returns integer
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    for s in select distinct st.streamer from jsonb_array_elements(p_rows) r
             join streams st on st.id = (r->>'stream_id')::bigint loop
        perform _collector_auth(p_token, s);
    end loop;
    if s is null then perform _collector_auth(p_token); end if;
    return _add_live_feed(p_rows);
end $$;

-- Pro web: běžící vysílání účtu. p_after = 0 -> výchozí stav (hostitel, poslední duel + skóre, 30 posledních
-- komentářů/darů), jinak vše novější než p_after. Řádek kind = 'now' nese čas serveru (srovnání hodin).
create or replace function public.live_feed(p_streamer text, p_after bigint default 0)
returns table (id bigint, stream_id bigint, ts timestamptz, kind text, data jsonb)
language sql stable security definer set search_path = public as $$
    with st as (
        select s.id from streams s
        where s.streamer = lower(ltrim(p_streamer, '@')) and s.ended_at is null
        order by s.started_at desc limit 1
    ),
    rows as (
        select f.* from live_feed f join st on f.stream_id = st.id
        where coalesce(p_after, 0) > 0 and f.id > p_after
        union all
        select * from (select f.* from live_feed f join st on f.stream_id = st.id
                       where coalesce(p_after, 0) = 0 and f.kind in ('comment', 'gift')
                       order by f.id desc limit 30) a
        union all
        select * from (select distinct on (f.kind) f.* from live_feed f join st on f.stream_id = st.id
                       where coalesce(p_after, 0) = 0 and f.kind in ('owner', 'battle', 'score')
                       order by f.kind, f.id desc) b
    )
    select 0::bigint, null::bigint, now(), 'now'::text, '{}'::jsonb
    union all
    select * from (select r.id, r.stream_id, r.ts, r.kind, r.data from rows r order by r.id limit 500) x;
$$;

revoke all on function public._add_live_feed(jsonb)                       from public, anon, authenticated;
revoke all on function public.add_live_feed(jsonb)                        from public, anon, authenticated;
revoke all on function public.collector_live_feed(text, jsonb)            from public, anon, authenticated;
revoke all on function public.live_feed(text, bigint)                     from public, anon, authenticated;
grant execute on function public.add_live_feed(jsonb)                     to service_role;
grant execute on function public.collector_live_feed(text, jsonb)         to anon;
grant execute on function public.live_feed(text, bigint)                  to anon, authenticated;

-- ---------------------------------------------------------------- vlna 2 (29. 11. 2026): duely, YouTube archiv, obrázek pro sdílení

-- Historie duelů: sběrač po konci duelu (FINISH / CUT_SHORT) zapíše výsledek z pohledu hostitelky.
create table if not exists public.battles (
    id            bigint generated always as identity primary key,
    stream_id     bigint      not null references public.streams(id) on delete cascade,
    streamer      text        not null,
    battle_id     text        not null,
    started_at    timestamptz,
    ended_at      timestamptz not null default now(),
    opponent      text,                     -- @handle soupeře (u víc soupeřů ten s nejvyšším skóre)
    opponent_nick text,
    our_score     bigint,
    their_score   bigint,
    result        text check (result in ('win', 'lose', 'draw')),
    cut_short     boolean     not null default false,
    anchors       jsonb,                    -- všichni účastníci {id: {display_id, nick, score}}
    unique (stream_id, battle_id)
);
create index if not exists battles_streamer_ended on public.battles (streamer, ended_at desc);
alter table public.battles enable row level security;
grant select, insert, update on public.battles to service_role;

create or replace function public._add_battle(p jsonb)
returns void
language sql volatile security definer set search_path = public as $$
    insert into battles (stream_id, streamer, battle_id, started_at, ended_at, opponent, opponent_nick,
                         our_score, their_score, result, cut_short, anchors)
    select s.id, s.streamer, left(p->>'battle_id', 64),
           to_timestamp(nullif((p->>'started')::double precision, 0)),
           coalesce(to_timestamp(nullif((p->>'ended')::double precision, 0)), now()),
           left(p->>'opponent', 100), left(p->>'opponent_nick', 200),
           (p->>'our_score')::bigint, (p->>'their_score')::bigint,
           case when p->>'result' in ('win', 'lose', 'draw') then p->>'result' end,
           coalesce((p->>'cut_short')::boolean, false),
           case when length((p->'anchors')::text) < 8000 then p->'anchors' end
    from streams s
    where s.id = (p->>'stream_id')::bigint and nullif(p->>'battle_id', '') is not null
    on conflict (stream_id, battle_id) do update set
        ended_at = excluded.ended_at, opponent = excluded.opponent, opponent_nick = excluded.opponent_nick,
        our_score = excluded.our_score, their_score = excluded.their_score, result = excluded.result,
        cut_short = excluded.cut_short, anchors = excluded.anchors,
        started_at = coalesce(battles.started_at, excluded.started_at);
$$;
create or replace function public.add_battle(p jsonb)                       -- sběrač vlastníka (secret klíč)
returns void language sql volatile security definer set search_path = public as $$
    select _add_battle(p);
$$;
create or replace function public.collector_add_battle(p_token text, p jsonb)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    select streamer into s from streams where id = (p->>'stream_id')::bigint;
    if s is null then return; end if;
    perform _collector_auth(p_token, s);
    perform _add_battle(p);
end $$;

-- Pro web: duely za období / vysílání (stejné filtry jako žebříček), nejnovější první
-- Duely podle filtru webu: _battles = všechny řádky (pro souhrn), battle_history = nejnovější p_limit (seznam).
drop function if exists public.battle_history(text, text, bigint, date, date);
create or replace function public._battles(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_from      date   default null,
    p_to        date   default null
)
returns setof public.battles
language sql stable security definer set search_path = public as $$
    with params as (
        select lower(ltrim(p_streamer, '@')) as streamer,
               coalesce(p_stream_id,
                        case when p_period = 'last' then
                            coalesce((select id from streams where streamer = lower(ltrim(p_streamer, '@'))
                                      order by started_at desc limit 1), -1) end) as stream_id,
               case p_period
                   when '24h' then now() - interval '24 hours'
                   when 'today' then date_trunc('day', now() at time zone 'Etc/GMT-2') at time zone 'Etc/GMT-2'
                   when '7d'  then now() - interval '7 days'
                   when '30d' then now() - interval '30 days'
                   when 'range' then p_from::timestamp at time zone 'Etc/GMT-2'
               end as since,
               case when p_period = 'range' and p_to is not null
                    then (p_to + 1)::timestamp at time zone 'Etc/GMT-2' end as until
    )
    select b.*
    from battles b, params p
    where b.streamer = p.streamer
      and (p.stream_id is null or b.stream_id = p.stream_id)
      and (p.stream_id is not null or p.since is null or b.ended_at >= p.since)
      and (p.stream_id is not null or p.until is null or b.ended_at < p.until);
$$;

create or replace function public.battle_history(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_from      date   default null,
    p_to        date   default null,
    p_limit     int    default 500
)
returns table (stream_id bigint, started_at timestamptz, ended_at timestamptz, opponent text, opponent_nick text,
               our_score bigint, their_score bigint, result text, cut_short boolean)
language sql stable security definer set search_path = public as $$
    select b.stream_id, b.started_at, b.ended_at, b.opponent, b.opponent_nick, b.our_score, b.their_score,
           b.result, b.cut_short
    from _battles(p_streamer, p_period, p_stream_id, p_from, p_to) b
    order by b.ended_at desc
    limit least(greatest(coalesce(p_limit, 500), 1), 5000);
$$;

-- Souhrn duelů ze všech řádků období (seznam je stránkovaný, souhrn nesmí být).
create or replace function public.battle_summary(
    p_streamer  text,
    p_period    text   default 'all',
    p_stream_id bigint default null,
    p_from      date   default null,
    p_to        date   default null
)
returns table (total bigint, wins bigint, losses bigint, draws bigint,
               fav_opponent text, fav_n bigint, fav_wins bigint)
language sql stable security definer set search_path = public as $$
    with b as (select * from _battles(p_streamer, p_period, p_stream_id, p_from, p_to)),
    fav as (select opponent, count(*) as n, count(*) filter (where result = 'win') as w
            from b where opponent is not null
            group by opponent order by count(*) desc, max(ended_at) desc limit 1)
    select count(*), count(*) filter (where result = 'win'), count(*) filter (where result = 'lose'),
           count(*) filter (where result not in ('win', 'lose') or result is null),
           (select opponent from fav), (select n from fav), (select w from fav)
    from b;
$$;

revoke all on function public._add_battle(jsonb)                  from public, anon, authenticated;
revoke all on function public.add_battle(jsonb)                   from public, anon, authenticated;
revoke all on function public.collector_add_battle(text, jsonb)   from public, anon, authenticated;
revoke all on function public._battles(text, text, bigint, date, date) from public, anon, authenticated;
revoke all on function public.battle_history(text, text, bigint, date, date, int) from public, anon, authenticated;
revoke all on function public.battle_summary(text, text, bigint, date, date) from public, anon, authenticated;
grant execute on function public.add_battle(jsonb)                to service_role;
grant execute on function public.collector_add_battle(text, jsonb) to anon;
grant execute on function public.battle_history(text, text, bigint, date, date, int) to anon, authenticated, service_role;
grant execute on function public.battle_summary(text, text, bigint, date, date) to anon, authenticated, service_role;

-- Archiv záznamů: videa z YouTube kanálu spárovaná s vysíláním (sběrač čte veřejný RSS kanálu podle data v názvu)
create table if not exists public.stream_videos (
    video_id     text primary key,
    stream_id    bigint not null references public.streams(id) on delete cascade,
    part         int    not null default 1,
    title        text,
    published_at timestamptz,
    updated_at   timestamptz not null default now()
);
create index if not exists stream_videos_stream on public.stream_videos (stream_id);
alter table public.stream_videos enable row level security;
grant select, insert, update, delete on public.stream_videos to service_role;

create or replace function public._set_stream_video(p_video_id text, p_stream_id bigint, p_part int,
                                                    p_title text, p_published timestamptz)
returns void
language sql volatile security definer set search_path = public as $$
    insert into stream_videos (video_id, stream_id, part, title, published_at)
    select p_video_id, p_stream_id, greatest(coalesce(p_part, 1), 1), left(p_title, 200), p_published
    where p_video_id ~ '^[A-Za-z0-9_-]{6,20}$' and exists (select 1 from streams where id = p_stream_id)
    on conflict (video_id) do update set stream_id = excluded.stream_id, part = excluded.part,
        title = excluded.title, published_at = excluded.published_at, updated_at = now();
$$;
create or replace function public.set_stream_video(p_video_id text, p_stream_id bigint, p_part int,
                                                   p_title text, p_published timestamptz)
returns void language sql volatile security definer set search_path = public as $$
    select _set_stream_video(p_video_id, p_stream_id, p_part, p_title, p_published);
$$;
create or replace function public.collector_stream_video(p_token text, p_video_id text, p_stream_id bigint,
                                                         p_part int, p_title text, p_published timestamptz)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    select streamer into s from streams where id = p_stream_id;
    if s is null then return; end if;
    perform _collector_auth(p_token, s);
    perform _set_stream_video(p_video_id, p_stream_id, p_part, p_title, p_published);
end $$;

-- Pro web: videa k vysílání účtu
create or replace function public.stream_videos(p_streamer text)
returns table (stream_id bigint, video_id text, part int, title text, published_at timestamptz)
language sql stable security definer set search_path = public as $$
    select v.stream_id, v.video_id, v.part, v.title, v.published_at
    from stream_videos v join streams s on s.id = v.stream_id
    where s.streamer = lower(ltrim(p_streamer, '@'))
    order by s.started_at desc, v.part;
$$;

revoke all on function public._set_stream_video(text, bigint, int, text, timestamptz) from public, anon, authenticated;
revoke all on function public.set_stream_video(text, bigint, int, text, timestamptz) from public, anon, authenticated;
revoke all on function public.collector_stream_video(text, text, bigint, int, text, timestamptz) from public, anon, authenticated;
revoke all on function public.stream_videos(text) from public, anon, authenticated;
grant execute on function public.set_stream_video(text, bigint, int, text, timestamptz) to service_role;
grant execute on function public.collector_stream_video(text, text, bigint, int, text, timestamptz) to anon;
grant execute on function public.stream_videos(text) to anon, authenticated, service_role;

-- 14. 12. 2026: odkaz z detailu dárce na okamžik daru ve videu na YouTube.
-- Overlay zapíše, jak čas vysílání odpovídá času ve videu (úseky: t_videa = epoch − a + o pro epoch v ⟨a, b⟩);
-- render_job ho uloží na Drive (_youtube/<id>.sync.json), sběrač na malině ho při spárování videa zapíše sem.
create table if not exists public.video_sync (
    video_id   text primary key,
    segments   jsonb not null,
    updated_at timestamptz not null default now()
);
alter table public.video_sync enable row level security;
grant select, insert, update, delete on public.video_sync to service_role;

create or replace function public.set_video_sync(p_video_id text, p_segments jsonb)
returns void
language sql volatile security definer set search_path = public as $$
    insert into video_sync (video_id, segments)
    select p_video_id, p_segments
    where p_video_id ~ '^[A-Za-z0-9_-]{6,20}$' and jsonb_typeof(p_segments) = 'array'
    on conflict (video_id) do update set segments = excluded.segments, updated_at = now();
$$;

-- Pro web: největší dary dárce, které jsou ve zveřejněném videu (stream_videos = z RSS kanálu), s časem ve videu
-- (5 s před darem, ať je vidět i chvíle před ním)
create or replace function public.donor_moments(p_streamer text, p_user_id text, p_limit int default 6)
returns table (ts timestamptz, gift_id bigint, gift_name text, count int, diamonds int, image_ver bigint,
               video_id text, part int, t int)
language sql stable security definer set search_path = public as $$
    select m.* from (
        select distinct on (g.id) g.ts, g.gift_id, g.gift_name, g.count, g.diamonds,
               extract(epoch from gi.updated_at)::bigint as image_ver, v.video_id, v.part,
               greatest(0, floor(extract(epoch from g.ts) - (seg->>'a')::float8 + (seg->>'o')::float8 - 5))::int as t
        from gifts g
        join stream_videos v on v.stream_id = g.stream_id
        join video_sync vs on vs.video_id = v.video_id
        cross join lateral jsonb_array_elements(vs.segments) seg
        left join gift_images gi on gi.gift_id = g.gift_id
        where g.streamer = lower(ltrim(p_streamer, '@')) and g.user_id = p_user_id
          and extract(epoch from g.ts) between (seg->>'a')::float8 and (seg->>'b')::float8
        order by g.id, v.published_at desc nulls last
    ) m
    order by m.diamonds desc, m.ts desc
    limit least(greatest(coalesce(p_limit, 6), 1), 20);
$$;

revoke all on function public.set_video_sync(text, jsonb) from public, anon, authenticated;
revoke all on function public.donor_moments(text, text, int) from public, anon, authenticated;
grant execute on function public.set_video_sync(text, jsonb) to service_role;
grant execute on function public.donor_moments(text, text, int) to anon, authenticated, service_role;

-- 14. 12. 2026: banner „Adéla je právě LIVE“ na webu.
-- Sběrač vlastníka zapisuje stav běžícího LIVE (diváci, duel, název, profilovka) nejvýš 1× za 15 s;
-- web čte live_now() spolu s ostatními daty á 10 s.
create table if not exists public.live_state (
    stream_id  bigint primary key references public.streams(id) on delete cascade,
    data       jsonb not null default '{}'::jsonb,
    updated_at timestamptz not null default now()
);
alter table public.live_state enable row level security;
grant select, insert, update, delete on public.live_state to service_role;

-- p_data se slučuje se stávajícím stavem ({"battle": null} duel smaže); jen běžící vysílání
create or replace function public.set_live_state(p_stream_id bigint, p_data jsonb)
returns void
language sql volatile security definer set search_path = public as $$
    insert into live_state (stream_id, data)
    select p_stream_id, p_data
    where jsonb_typeof(p_data) = 'object' and length(p_data::text) < 4000
      and exists (select 1 from streams s where s.id = p_stream_id and s.ended_at is null)
    on conflict (stream_id) do update set data = live_state.data || excluded.data, updated_at = now();
$$;

-- Pro web: běžící vysílání účtu (žádný řádek = nevysílá) – součty, top 3 dárci, poslední dar, stav ze sběrače
create or replace function public.live_now(p_streamer text)
returns table (stream_id bigint, started_at timestamptz, diamonds bigint, gifts bigint, donors bigint,
               state jsonb, state_at timestamptz, top jsonb, last_gift jsonb)
language sql stable security definer set search_path = public as $$
    with st as (
        select s.id, s.started_at from streams s
        where s.streamer = lower(ltrim(p_streamer, '@')) and s.ended_at is null
        order by s.started_at desc limit 1
    ),
    g as (select g.* from gifts g join st on g.stream_id = st.id where g.user_id not like 'rucne:%'),
    tot as (select coalesce(sum(g.diamonds), 0)::bigint as d, count(*)::bigint as n,
                   count(distinct g.user_id)::bigint as u from g),
    top as (
        select coalesce(jsonb_agg(to_jsonb(t) order by t.diamonds desc), '[]'::jsonb) as j from (
            select g.user_id, (array_agg(g.unique_id order by g.ts desc))[1] as unique_id,
                   (array_agg(g.nickname order by g.ts desc))[1] as nickname, sum(g.diamonds)::bigint as diamonds,
                   (select extract(epoch from av.updated_at)::bigint from avatars av where av.user_id = g.user_id) as avatar_ver
            from g group by g.user_id order by sum(g.diamonds) desc limit 3
        ) t
    ),
    lg as (
        select to_jsonb(x) as j from (
            select g.ts, g.user_id, g.unique_id, g.nickname, g.gift_id, g.gift_name, g.count, g.diamonds,
                   extract(epoch from gi.updated_at)::bigint as image_ver
            from g left join gift_images gi on gi.gift_id = g.gift_id
            order by g.ts desc limit 1
        ) x
    )
    select st.id, st.started_at, tot.d, tot.n, tot.u, coalesce(ls.data, '{}'::jsonb), ls.updated_at, top.j, lg.j
    from st cross join tot cross join top
    left join lg on true
    left join live_state ls on ls.stream_id = st.id;
$$;

revoke all on function public.set_live_state(bigint, jsonb) from public, anon, authenticated;
revoke all on function public.live_now(text) from public, anon, authenticated;
grant execute on function public.set_live_state(bigint, jsonb) to service_role;
grant execute on function public.live_now(text) to anon, authenticated, service_role;

-- Obrázek pro náhled odkazu (WhatsApp, Messenger…): sběrač vlastníka vyrobí PNG s top 3 a nahraje ho do bucketu og
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('og', 'og', true, 2097152, array['image/png', 'image/jpeg'])
on conflict (id) do update set public = true, file_size_limit = excluded.file_size_limit,
                               allowed_mime_types = excluded.allowed_mime_types;

-- ---------------------------------------------------------------- komentáře dárců (29. 11. 2026)
-- Sběrač ukládá komentáře jen od účtů, které už někdy darovaly (nový dárce od chvíle prvního daru).
-- Na webu: odkaz „💬 N“ u dárce v žebříčku → komentáře po vysíláních.
create table if not exists public.donor_comments (
    id        bigint generated always as identity primary key,
    stream_id bigint      not null references public.streams(id) on delete cascade,
    streamer  text        not null,
    user_id   text        not null,
    ts        timestamptz not null default now(),
    text      text        not null,
    msg_id    text        unique              -- TikTok msg_id: dva sběrače nezapíšou komentář dvakrát
);
create index if not exists donor_comments_user on public.donor_comments (streamer, user_id, ts desc);
alter table public.donor_comments enable row level security;
grant select, insert on public.donor_comments to service_role;

-- Smazané komentáře (2. 12. 2026): TikTok pošle WebcastImDeleteMessage (id zpráv / id uživatelů) → sběrač
-- pošle do stejné fronty řádek {"del": 1, stream_id, msg_ids, user_ids}; web smazané ukáže přeškrtnuté.
alter table public.donor_comments add column if not exists deleted_at timestamptz;

create or replace function public._add_comments(p_rows jsonb)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare rows jsonb := case when jsonb_typeof(p_rows) = 'array' then p_rows else '[]'::jsonb end;
begin
    insert into donor_comments (stream_id, streamer, user_id, ts, text, msg_id)
    select s.id, s.streamer, left(r->>'user_id', 40),
           coalesce(to_timestamp(nullif((r->>'ts')::double precision, 0) / 1000), now()),
           left(r->>'text', 500), nullif(left(r->>'msg_id', 40), '')
    from jsonb_array_elements(rows) r
    join streams s on s.id = (r->>'stream_id')::bigint
    where coalesce(r->>'del', '') = ''
      and nullif(btrim(r->>'text'), '') is not null and nullif(r->>'user_id', '') is not null
    limit 300
    on conflict (msg_id) do nothing;
    -- smazání: konkrétní komentáře (msg_ids) nebo všechny komentáře ztlumeného diváka v tom vysílání (user_ids)
    update donor_comments c set deleted_at = now()
    from (select (r->>'stream_id')::bigint as sid,
                 case when jsonb_typeof(r->'msg_ids') = 'array' then r->'msg_ids' else '[]'::jsonb end as m,
                 case when jsonb_typeof(r->'user_ids') = 'array' then r->'user_ids' else '[]'::jsonb end as u
          from jsonb_array_elements(rows) r
          where coalesce(r->>'del', '') <> '' limit 300) d
    where c.deleted_at is null and c.stream_id = d.sid
      and (c.msg_id in (select left(x, 40) from jsonb_array_elements_text(d.m) x)
           or c.user_id in (select left(x, 40) from jsonb_array_elements_text(d.u) x));
end $$;
create or replace function public.add_comments(p_rows jsonb)                -- sběrač vlastníka (secret klíč)
returns void language sql volatile security definer set search_path = public as $$
    select _add_comments(p_rows);
$$;
create or replace function public.collector_add_comments(p_token text, p_rows jsonb)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare s text;
begin
    for s in select distinct st.streamer from jsonb_array_elements(p_rows) r
             join streams st on st.id = (r->>'stream_id')::bigint loop
        perform _collector_auth(p_token, s);
    end loop;
    perform _add_comments(p_rows);
end $$;

-- Pro sběrač: kdo už někdy daroval (při startu vysílání; noví dárci se přidávají za běhu)
create or replace function public.donor_ids(p_streamer text)
returns setof text
language sql stable security definer set search_path = public as $$
    select distinct user_id from gifts where streamer = lower(ltrim(p_streamer, '@'));
$$;

-- Pro web: komentáře dárců podle filtru (stejné p_period / p_stream_id / p_from / p_to jako žebříček)
--   last / konkrétní vysílání = jen to vysílání; 24h, 7d, 30d, today, range = podle času komentáře; all = vše
drop function if exists public.donor_comment_counts(text);
drop function if exists public.donor_comments(text, text, int);
create or replace function public._comment_filter(p_streamer text, p_period text, p_stream_id bigint, p_from date, p_to date)
returns table (streamer text, stream_id bigint, since timestamptz, until timestamptz)
language sql stable security definer set search_path = public as $$
    select lower(ltrim(p_streamer, '@')),
           coalesce(p_stream_id,
                    case when p_period = 'last' then
                        coalesce((select id from streams where streamer = lower(ltrim(p_streamer, '@'))
                                  order by started_at desc limit 1), -1) end),
           case p_period
               when '24h' then now() - interval '24 hours'
               when 'today' then date_trunc('day', now() at time zone 'Etc/GMT-2') at time zone 'Etc/GMT-2'
               when '7d'  then now() - interval '7 days'
               when '30d' then now() - interval '30 days'
               when 'range' then p_from::timestamp at time zone 'Etc/GMT-2'
           end,
           case when p_period = 'range' and p_to is not null then (p_to + 1)::timestamp at time zone 'Etc/GMT-2' end;
$$;

create or replace function public.donor_comment_counts(p_streamer text, p_period text default 'all',
                                                       p_stream_id bigint default null,
                                                       p_from date default null, p_to date default null)
returns table (user_id text, n bigint)
language sql stable security definer set search_path = public as $$
    select c.user_id, count(*)::bigint
    from donor_comments c, _comment_filter(p_streamer, p_period, p_stream_id, p_from, p_to) f
    where c.streamer = f.streamer
      and (f.stream_id is null or c.stream_id = f.stream_id)
      and (f.stream_id is not null or f.since is null or c.ts >= f.since)
      and (f.stream_id is not null or f.until is null or c.ts < f.until)
    group by c.user_id;
$$;

drop function if exists public.donor_comments(text, text, text, bigint, date, date, int);
create or replace function public.donor_comments(p_streamer text, p_user_id text, p_period text default 'all',
                                                 p_stream_id bigint default null,
                                                 p_from date default null, p_to date default null,
                                                 p_limit int default 1000)
returns table (stream_id bigint, started_at timestamptz, ts timestamptz, text text, deleted boolean)
language sql stable security definer set search_path = public as $$
    select c.stream_id, s.started_at, c.ts, c.text, c.deleted_at is not null
    from donor_comments c join streams s on s.id = c.stream_id,
         _comment_filter(p_streamer, p_period, p_stream_id, p_from, p_to) f
    where c.streamer = f.streamer and c.user_id = p_user_id
      and (f.stream_id is null or c.stream_id = f.stream_id)
      and (f.stream_id is not null or f.since is null or c.ts >= f.since)
      and (f.stream_id is not null or f.until is null or c.ts < f.until)
    order by s.started_at desc, c.ts            -- nejnovější vysílání první, v něm komentáře popořadě
    limit least(greatest(coalesce(p_limit, 1000), 1), 5000);
$$;

revoke all on function public._add_comments(jsonb)                    from public, anon, authenticated;
revoke all on function public.add_comments(jsonb)                     from public, anon, authenticated;
revoke all on function public.collector_add_comments(text, jsonb)     from public, anon, authenticated;
revoke all on function public.donor_ids(text)                         from public, anon, authenticated;
revoke all on function public._comment_filter(text, text, bigint, date, date) from public, anon, authenticated;
revoke all on function public.donor_comment_counts(text, text, bigint, date, date) from public, anon, authenticated;
revoke all on function public.donor_comments(text, text, text, bigint, date, date, int) from public, anon, authenticated;
grant execute on function public.add_comments(jsonb)                  to service_role;
grant execute on function public.collector_add_comments(text, jsonb)  to anon;
grant execute on function public.donor_ids(text)                      to anon, service_role;
grant execute on function public.donor_comment_counts(text, text, bigint, date, date) to anon, authenticated, service_role;
grant execute on function public.donor_comments(text, text, text, bigint, date, date, int) to anon, authenticated, service_role;

-- Detail dárce: navíc počet komentářů (tlačítko „💬 Komentáře“ v okně detailu)
create or replace function public.donor_detail(p_streamer text, p_user_id text)
returns jsonb
language sql stable security definer set search_path = public as $$
    with s as (select lower(ltrim(p_streamer, '@')) as streamer),
    g as (select g.* from gifts g, s where g.streamer = s.streamer and g.user_id = p_user_id),
    tot as (select sum(diamonds)::bigint as diamonds, sum(count)::bigint as gifts,
                   count(distinct stream_id)::bigint as streams, min(ts) as first_ts, max(ts) as last_ts from g),
    totals as (select gg.user_id, sum(gg.diamonds) as d, max(gg.ts) as lt
               from gifts gg, s where gg.streamer = s.streamer group by gg.user_id),
    gj as (   -- dar jako JSON (s verzí obrázku daru)
        select g.id, jsonb_build_object('ts', g.ts, 'gift_name', g.gift_name, 'gift_id', g.gift_id, 'count', g.count,
               'diamonds', g.diamonds, 'image_ver', extract(epoch from gi.updated_at)::bigint) as j, g.ts, g.diamonds
        from g left join gift_images gi on gi.gift_id = g.gift_id
    ),
    fav as (
        select g.gift_id, max(g.gift_name) as gift_name, sum(g.count)::bigint as pieces, count(*)::bigint as times,
               sum(g.diamonds)::bigint as diamonds
        from g group by g.gift_id order by sum(g.count) desc, sum(g.diamonds) desc limit 1
    ),
    sts as (  -- vysílání od jeho prvního daru
        select st.id, st.started_at, st.ended_at from streams st, s, tot
        where st.streamer = s.streamer and tot.first_ts is not null
          and st.started_at >= (select min(st2.started_at) from streams st2 join g on g.stream_id = st2.id)
        order by st.started_at desc limit 40
    ),
    per as (  -- pořadí všech dárců v těchto vysíláních
        select gg.stream_id, gg.user_id, sum(gg.diamonds)::bigint as d,
               row_number() over (partition by gg.stream_id order by sum(gg.diamonds) desc, max(gg.ts)) as rk
        from gifts gg join sts on sts.id = gg.stream_id
        group by gg.stream_id, gg.user_id
    ),
    latest as (select unique_id, nickname from g order by ts desc limit 1)
    select case when (select diamonds from tot) is null then null else jsonb_build_object(
        'user_id', p_user_id,
        'unique_id', (select unique_id from latest),
        'nickname', (select nickname from latest),
        'avatar_ver', (select extract(epoch from updated_at)::bigint from avatars where user_id = p_user_id),
        'diamonds', tot.diamonds, 'gifts', tot.gifts, 'streams', tot.streams,
        'donors', (select count(*) from totals),
        'comments', (select count(*) from donor_comments c, s where c.streamer = s.streamer and c.user_id = p_user_id),
        'rank', (select count(*) + 1 from totals t, totals me
                 where me.user_id = p_user_id and (t.d > me.d or (t.d = me.d and t.lt < me.lt))),
        'first', (select j from gj order by ts limit 1),
        'last', (select j from gj order by ts desc limit 1),
        'biggest', (select j from gj order by diamonds desc, ts limit 1),
        'favorite', (select jsonb_build_object('gift_id', f.gift_id, 'gift_name', f.gift_name, 'pieces', f.pieces,
                            'times', f.times, 'diamonds', f.diamonds,
                            'image_ver', (select extract(epoch from updated_at)::bigint from gift_images where gift_id = f.gift_id))
                     from fav f),
        'per_stream', (select coalesce(jsonb_agg(jsonb_build_object(
                            'stream_id', sts.id, 'started_at', sts.started_at, 'live', sts.ended_at is null,
                            'diamonds', coalesce(per.d, 0), 'rank', per.rk) order by sts.started_at), '[]'::jsonb)
                       from sts left join per on per.stream_id = sts.id and per.user_id = p_user_id)
    ) end
    from tot;
$$;

-- ---------------------------------------------------------------- přejmenování sledovaného účtu (29. 11. 2026)
-- Když si streamerka změní @jméno, TikTok staré jméno nezná (sběrač pošle na Telegram „TikTok nezná účet“).
-- Postup: v SQL Editoru  select rename_streamer('staré', 'nové');  → v .env sběrače STREAMERS=nové → restart.
-- Převede všechna data (vysílání, dary, duely, komentáře, pokrytí, sběrače, tokeny) na nové jméno; když už
-- sběrač pod novým jménem něco zapsal, data se sloučí. Jen pro vlastníka (service_role / SQL Editor).
create or replace function public.rename_streamer(p_old text, p_new text)
returns jsonb
language plpgsql security definer set search_path = public as $$
declare
    o text := lower(ltrim(btrim(p_old), '@'));
    n text := lower(ltrim(btrim(p_new), '@'));
    c_streams bigint; c_gifts bigint; c_battles bigint; c_comments bigint; c_coverage bigint;
begin
    if o = '' or n = '' or o = n then
        raise exception 'Zadej staré a nové jméno (různá)';
    end if;
    if n !~ '^[a-z0-9._]{2,24}$' then
        raise exception 'Neplatné jméno TikTok účtu: %', n;
    end if;
    if not exists (select 1 from streamers where name = o) then
        raise exception 'Účet % v databázi není', o;
    end if;
    insert into streamers(name) values (n) on conflict (name) do nothing;
    update streams        set streamer = n where streamer = o;  get diagnostics c_streams  = row_count;
    update gifts          set streamer = n where streamer = o;  get diagnostics c_gifts    = row_count;
    update battles        set streamer = n where streamer = o;  get diagnostics c_battles  = row_count;
    update donor_comments set streamer = n where streamer = o;  get diagnostics c_comments = row_count;
    update coverage       set streamer = n where streamer = o;  get diagnostics c_coverage = row_count;
    update collectors set streamers = array_replace(streamers, o, n),
                          live      = array_replace(live, o, n),
                          recording = array_replace(recording, o, n)
     where o = any(streamers) or o = any(live) or o = any(recording);
    update collector_tokens set streamers = array_replace(streamers, o, n) where o = any(streamers);
    delete from streamers where name = o;
    return jsonb_build_object('from', o, 'to', n, 'streams', c_streams, 'gifts', c_gifts,
                              'battles', c_battles, 'comments', c_comments, 'coverage', c_coverage);
end;
$$;
revoke all on function public.rename_streamer(text, text) from public, anon, authenticated;
grant execute on function public.rename_streamer(text, text) to service_role;
-- ---------------------------------------------------------------- dny podle TikLeap (9. 12. 2026)
-- Jakub: „Dnes“ a filtry dnů mají sedět s TikLeap → den = půlnoc UTC+2 ('Etc/GMT-2', v zimě 23:00 našeho času)
-- ve všech oknech today/range i v rekordním dni Síně hanby. Součty dnů pro řádek dnů na webu (dar podle času, ne podle
-- začátku vysílání → vysílání přes 23:00 se rozdělí do dvou dnů jako na TikLeap).
create or replace function public.day_totals(p_streamer text)
returns table (day date, diamonds bigint)
language sql stable security definer set search_path = public as $$
    select (ts at time zone 'Etc/GMT-2')::date, sum(diamonds)::bigint
    from gifts where streamer = lower(ltrim(p_streamer, '@'))
    group by 1 order by 1;
$$;
revoke all on function public.day_totals(text) from public, anon, authenticated;
grant execute on function public.day_totals(text) to anon, authenticated, service_role;

-- ---------------------------------------------------------------- kontrola s TikLeap (2. 12. 2026)
-- Každé ráno se sběrač na Telegramu zeptá Jakuba, kolik ukazuje TikLeap za předchozí den; odpověď se uloží sem.
-- Den TikLeap (TikTok) končí ve 23:00 našeho času (zimní čas) = půlnoc UTC+2 → okno dne je v pásmu 'Etc/GMT-2'.
create table if not exists public.tikleap_checks (
    streamer    text        not null,
    day         date        not null,                 -- den podle TikLeap (TikToku)
    tikleap     bigint,                               -- diamanty (= coiny) podle TikLeap
    asked_at    timestamptz,                          -- kdy se sběrač zeptal na Telegramu
    answered_at timestamptz,
    note        text,                                 -- vysvětlení rozdílu (např. výpadek)
    primary key (streamer, day)
);
alter table public.tikleap_checks enable row level security;
grant select, insert, update on public.tikleap_checks to service_role;

-- coiny podle nás v okně dne TikLeap
create or replace function public._tikleap_ours(p_streamer text, p_day date)
returns bigint language sql stable security definer set search_path = public as $$
    select coalesce(sum(diamonds), 0)::bigint from gifts
    where streamer = lower(ltrim(p_streamer, '@'))
      and ts >= p_day::timestamp at time zone 'Etc/GMT-2'
      and ts <  (p_day + 1)::timestamp at time zone 'Etc/GMT-2';
$$;

-- pro sběrač (secret klíč): naše číslo za den, počet vysílání v tom dni a stav kontroly
create or replace function public.tikleap_day(p_streamer text, p_day date)
returns jsonb language sql stable security definer set search_path = public as $$
    select jsonb_build_object(
        'ours', _tikleap_ours(p_streamer, p_day),
        'streams', (select count(*) from streams s where s.streamer = lower(ltrim(p_streamer, '@'))
                      and s.started_at < (p_day + 1)::timestamp at time zone 'Etc/GMT-2'
                      and coalesce(s.ended_at, now()) >= p_day::timestamp at time zone 'Etc/GMT-2'),
        'tikleap', c.tikleap, 'asked_at', c.asked_at, 'note', c.note)
    from (select 1) x left join tikleap_checks c on c.streamer = lower(ltrim(p_streamer, '@')) and c.day = p_day;
$$;

-- pro web: ověřené dny (nejnovější první)
create or replace function public.tikleap_checks(p_streamer text, p_limit int default 60)
returns table (day date, ours bigint, tikleap bigint, note text)
language sql stable security definer set search_path = public as $$
    select c.day, _tikleap_ours(c.streamer, c.day), c.tikleap, c.note
    from tikleap_checks c
    where c.streamer = lower(ltrim(p_streamer, '@')) and c.tikleap is not null
    order by c.day desc
    limit least(greatest(coalesce(p_limit, 60), 1), 400);
$$;

revoke all on function public._tikleap_ours(text, date)     from public, anon, authenticated;
revoke all on function public.tikleap_day(text, date)       from public, anon, authenticated;
revoke all on function public.tikleap_checks(text, int)     from public, anon, authenticated;
grant execute on function public.tikleap_day(text, date)    to service_role;
grant execute on function public.tikleap_checks(text, int)  to anon, authenticated, service_role;

-- ---------------------------------------------------------------- hlídač sběrače (9. 12. 2026)
-- Podrobnosti a postup (trezor s tokenem Telegramu, test): supabase/watchdog.sql
create extension if not exists pg_cron;
create extension if not exists pg_net;

create table if not exists public.watchdog_state (
    collector   text primary key,
    down_since  timestamptz not null,
    alerted_at  timestamptz not null
);
alter table public.watchdog_state enable row level security;   -- bez politik: web ani sběrač nevidí

create or replace function public._watchdog_send(p_text text)
returns void
language plpgsql volatile security definer set search_path = public as $$
declare tok text; chat text;
begin
    select decrypted_secret into tok from vault.decrypted_secrets where name = 'telegram_bot_token';
    select decrypted_secret into chat from vault.decrypted_secrets where name = 'telegram_chat_id';
    if tok is null or chat is null then
        raise warning 'watchdog: v trezoru chybí telegram_bot_token / telegram_chat_id';
        return;
    end if;
    perform net.http_post(
        url := 'https://api.telegram.org/bot' || tok || '/sendMessage',
        body := jsonb_build_object('chat_id', chat, 'text', p_text, 'parse_mode', 'HTML',
                                   'disable_web_page_preview', true),
        headers := '{"Content-Type": "application/json"}'::jsonb);
end $$;

create or replace function public._watchdog_span(p interval)
returns text language sql immutable as $$
    select case when p >= interval '1 hour'
                then floor(extract(epoch from p) / 3600)::int || ' h ' || floor(extract(epoch from p) / 60)::int % 60 || ' min'
                else greatest(floor(extract(epoch from p) / 60)::int, 0) || ' min' end
$$;

create or replace function public.watchdog_check(p_limit interval default interval '3 minutes')
returns void
language plpgsql volatile security definer set search_path = public as $$
declare r record; w watchdog_state;
begin
    -- výpadek: last_seen starší než limit
    for r in select name, last_seen, live from collectors
             where last_seen < now() - p_limit and last_seen > now() - interval '3 days' loop
        select * into w from watchdog_state where collector = r.name;
        if not found then
            insert into watchdog_state values (r.name, r.last_seen, now());
            perform _watchdog_send(format(
                E'🚨 <b>Sběrač „%s“ neběží</b>\nNaposledy se ozval před %s (%s).%s\nZkontroluj malinu: <code>docker compose ps</code> a <code>docker compose logs --tail 50</code>',
                r.name, _watchdog_span(now() - r.last_seen),
                to_char(r.last_seen at time zone 'Europe/Prague', 'DD. MM. HH24:MI'),
                case when cardinality(r.live) > 0
                     then E'\n⚠️ Ve chvíli výpadku sbíral LIVE @' || array_to_string(r.live, ', @') || '!' else '' end));
        elsif w.alerted_at < now() - interval '12 hours' then
            update watchdog_state set alerted_at = now() where collector = r.name;
            perform _watchdog_send(format(E'🚨 <b>Sběrač „%s“ pořád neběží</b>\nUž %s',
                                          r.name, _watchdog_span(now() - w.down_since)));
        end if;
    end loop;
    -- obnovení
    for w in delete from watchdog_state ws using collectors c
             where c.name = ws.collector and c.last_seen >= now() - p_limit returning ws.* loop
        perform _watchdog_send(format(E'✅ <b>Sběrač „%s“ zase běží</b>\nVýpadek trval asi %s',
                                      w.collector, _watchdog_span(now() - w.down_since)));
    end loop;
    -- sběrač, který už 3 dny mlčí, přestat hlídat (připomínky by chodily donekonečna)
    delete from watchdog_state ws using collectors c
    where c.name = ws.collector and c.last_seen <= now() - interval '3 days';
end $$;

create or replace function public.watchdog_test()
returns text
language plpgsql volatile security definer set search_path = public as $$
begin
    perform _watchdog_send(E'🧪 <b>Hlídač sběrače</b>\nZkušební zpráva ze Supabase – hlídání funguje.');
    return 'odesláno – zkontroluj Telegram (případné chyby: select * from net._http_response order by id desc limit 5;)';
end $$;

revoke all on function public._watchdog_send(text), public.watchdog_check(interval), public.watchdog_test()
    from public, anon, authenticated;

-- každou minutu (unschedule + schedule = idempotentní)
select cron.unschedule('watchdog-sberac') where exists (select 1 from cron.job where jobname = 'watchdog-sberac');
select cron.schedule('watchdog-sberac', '* * * * *', 'select public.watchdog_check()');
