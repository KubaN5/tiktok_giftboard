-- Hlídač sběrače (9. 12. 2026): kontroluje, jestli sběrač žije. Běží v Supabase, takže upozorní, i když
-- spadne sběrač, celá malina nebo internet doma. Sběrač každých ~30 s zapisuje collectors.last_seen;
-- když je starší než 3 min → 🚨 na Telegram, po obnovení → ✅. Trvající výpadek připomene po 12 h.
-- Hlídají se sběrače, které se ozvaly v posledních 3 dnech (starý „Moje PC“ ne).
--
-- JAK SPUSTIT (jednou, v Supabase → SQL Editor):
--   1) Database → Extensions: zapnout pg_cron a pg_net (nebo to udělá řádek create extension níže).
--   2) Celý tento soubor spustit.
--   3) Uložit token bota a chat id do trezoru (hodnoty z .env na malině) – spustit zvlášť, s doplněnými hodnotami:
--        select vault.create_secret('123456:ABC...', 'telegram_bot_token');
--        select vault.create_secret('123456789', 'telegram_chat_id');
--      (změna později: select vault.update_secret((select id from vault.secrets where name = 'telegram_bot_token'), 'nový');)
--   4) Test: select watchdog_test();   → na Telegram přijde zkušební zpráva.
-- Vypnutí: select cron.unschedule('watchdog-sberac');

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
