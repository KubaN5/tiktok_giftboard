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
