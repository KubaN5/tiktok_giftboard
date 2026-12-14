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
