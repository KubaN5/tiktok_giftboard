-- Migrace 9. 12. 2026: dny podle TikLeap – den končí o půlnoci UTC+2 (v zimě ve 23:00 našeho času).
-- „Dnes“, řádek dnů, konkrétní den, vlastní období a rekordní den v Síni hanby počítají den stejně jako TikLeap.
-- Spustit celé v Supabase → SQL Editor (jde i opakovaně). Signatury se nemění → oprávnění zůstávají.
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

create or replace function public.day_totals(p_streamer text)
returns table (day date, diamonds bigint)
language sql stable security definer set search_path = public as $$
    select (ts at time zone 'Etc/GMT-2')::date, sum(diamonds)::bigint
    from gifts where streamer = lower(ltrim(p_streamer, '@'))
    group by 1 order by 1;
$$;

revoke all on function public.day_totals(text) from public, anon, authenticated;
grant execute on function public.day_totals(text) to anon, authenticated, service_role;
