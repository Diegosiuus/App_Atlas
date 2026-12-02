begin;

-- Net Atlas Bucks accounting and explicitly opted-in public rankings.
alter table public.profiles
    add column if not exists ranking_opt_in boolean not null default false;

alter table public.player_game_sessions
    add column if not exists ab_spent integer not null default 0;
update public.player_game_sessions
set ab_spent = case
    when losses is null or losses <= 7 then 0
    when losses = 8 then 10
    when losses = 9 then 35
    else 85
end
where ab_spent = 0 and losses > 7;
alter table public.player_game_sessions
    drop constraint if exists player_game_sessions_ab_spent_check,
    add constraint player_game_sessions_ab_spent_check
        check (ab_spent in (0, 10, 35, 85)),
    drop constraint if exists player_game_sessions_ab_spent_loss_consistency,
    add constraint player_game_sessions_ab_spent_loss_consistency check (
        (ab_spent = 0 or losses is not null)
        and (ab_spent < 10 or losses >= 7)
        and (ab_spent < 35 or losses >= 8)
        and (ab_spent < 85 or losses >= 9)
        and (losses is null or losses < 8 or ab_spent >= 10)
        and (losses is null or losses < 9 or ab_spent >= 35)
        and (losses is null or losses < 10 or ab_spent >= 85)
    );

-- The first Saturday tournament may begin Friday night and end Saturday.
alter table public.minigame_events
    add column if not exists event_start_at timestamptz,
    add column if not exists event_start_local timestamp without time zone,
    alter column total_coins drop not null;
alter table public.minigame_events
    drop constraint if exists minigame_events_total_coins_check,
    add constraint minigame_events_total_coins_check
        check (total_coins is null or total_coins > 0);
alter table public.minigame_events
    drop constraint if exists minigame_events_game_check,
    add constraint minigame_events_game_check
        check (game in (
            'Racer', 'Fishing', 'Golf', 'Golf (V)', 'Warship', 'Bowling',
            'Fishing(V)', 'Racer(V)'
        ));
alter table public.player_game_sessions
    drop constraint if exists player_game_sessions_game_check,
    add constraint player_game_sessions_game_check
        check (game in (
            'Racer', 'Fishing', 'Golf', 'Golf (V)', 'Warship', 'Bowling',
            'Fishing(V)', 'Racer(V)'
        ));
alter table public.minigame_events
    drop constraint if exists minigame_events_event_format_check,
    add constraint minigame_events_event_format_check
        check (event_format in ('legacy', 'regular_tournament', 'saturday_global'));

-- Preserve the old Golf rows and their related sessions, but rename this ruleset.
do $$
begin
    if exists (
        select 1 from public.minigame_events old_event
        join public.minigame_events vintage_event
          on vintage_event.event_date = old_event.event_date
         and vintage_event.game = 'Golf (V)'
        where old_event.game = 'Golf' and old_event.event_date <= date '2026-12-03'
    ) then
        raise exception 'No se puede migrar Golf a Golf (V): ya existe un registro Golf (V) en una de esas fechas.';
    end if;
end;
$$;
alter table public.player_game_sessions disable trigger player_result_schedule_check;
alter table public.minigame_events disable trigger minigame_events_schedule_check;
update public.player_game_sessions
set game = 'Golf (V)'
where game = 'Golf' and event_date <= date '2026-12-03';
update public.minigame_events
set game = 'Golf (V)'
where game = 'Golf' and event_date <= date '2026-12-03';
alter table public.player_game_sessions enable trigger player_result_schedule_check;
alter table public.minigame_events enable trigger minigame_events_schedule_check;

create unique index if not exists minigame_events_saturday_game_date_unique
    on public.minigame_events (event_date, game)
    where event_format = 'saturday_global';

create or replace function public.expected_regular_game(p_date date)
returns text
language plpgsql stable set search_path = ''
as $$
declare
    event_offset integer;
    game_index integer;
    game_name text;
begin
    if extract(isodow from p_date) not in (1, 2, 4, 7) then
        return null;
    end if;
    if p_date >= date '2026-04-05' then
        select count(*)::integer into event_offset
        from generate_series(date '2026-04-06', p_date, interval '1 day') as days(day_value)
        where extract(isodow from day_value) in (1, 2, 4, 7);
        game_index := (3 + event_offset) % 5;
    else
        select count(*)::integer into event_offset
        from generate_series(p_date + 1, date '2026-04-05', interval '1 day') as days(day_value)
        where extract(isodow from day_value) in (1, 2, 4, 7);
        game_index := (3 - event_offset % 5 + 5) % 5;
    end if;
    game_name := (array['Racer', 'Fishing', 'Golf', 'Warship', 'Bowling'])[game_index + 1];
    if game_name = 'Golf' and p_date <= date '2026-12-03' then
        return 'Golf (V)';
    end if;
    return game_name;
end;
$$;

create or replace function public.validate_game_schedule(p_game text, p_date date, p_duration integer)
returns boolean language sql stable set search_path = '' as $$
    select p_date <= timezone('Europe/Madrid', now())::date
       and extract(isodow from p_date) in (1, 2, 4, 7)
       and p_duration = 720
       and p_game = public.expected_regular_game(p_date);
$$;

create or replace function public.check_event_schedule()
returns trigger language plpgsql set search_path = '' as $$
declare local_start timestamp;
begin
    if new.event_format = 'regular_tournament' then
        if not public.validate_game_schedule(new.game, new.event_date, new.duration_minutes)
           or new.event_start_at is not null or new.total_coins is null then
            raise exception 'El torneo regular debe seguir la rotación, durar 12 h y tener bolsa.';
        end if;
    elsif new.event_format = 'saturday_global' then
        if extract(isodow from new.event_date) <> 6
           or new.duration_minutes <> 120
           or new.event_start_at is null or new.event_start_local is null then
            raise exception 'El torneo mundial debe estar asociado a un sábado, durar 2 h y tener hora de inicio.';
        end if;
        local_start := new.event_start_at at time zone 'Europe/Madrid';
        if local_start is distinct from new.event_start_local
           or ((new.event_start_at + make_interval(mins => new.duration_minutes))
               at time zone 'Europe/Madrid')::date <> new.event_date then
            raise exception 'El torneo especial debe terminar en la fecha local española indicada.';
        end if;
    end if;
    return new;
end;
$$;
drop trigger if exists minigame_events_schedule_check on public.minigame_events;
create trigger minigame_events_schedule_check
    before insert or update on public.minigame_events
    for each row execute function public.check_event_schedule();

create or replace function public.check_player_result_schedule()
returns trigger language plpgsql security definer set search_path = '' as $$
declare event_row public.minigame_events%rowtype;
begin
    if tg_op = 'DELETE' then
        delete from public.minigame_observations
        where source_key = 'player-session-' || old.id;
        return old;
    end if;
    if tg_op = 'UPDATE'
       and current_setting('app.admin_review', true) = 'true'
       and public.is_app_admin() then
        return new;
    end if;
    if tg_op = 'UPDATE'
       and current_setting('app.event_linking', true) = 'true'
       and public.is_app_admin() then
        return new;
    end if;
    if new.event_date > timezone('Europe/Madrid', now())::date then
        raise exception 'No se aceptan resultados futuros.';
    end if;

    if new.event_id is not null then
        select * into event_row from public.minigame_events where id = new.event_id;
        if not found or event_row.game <> new.game or event_row.event_date <> new.event_date then
            raise exception 'El evento elegido no coincide con el juego y la fecha.';
        end if;
    else
        select * into event_row
        from public.minigame_events e
        where e.game = new.game and e.event_date = new.event_date
          and e.event_format in ('regular_tournament', 'saturday_global')
          and not e.archived
        order by e.id desc limit 1;
    end if;

    if found and event_row.event_format = 'saturday_global' then
        if event_row.archived or event_row.duration_minutes <> 120
           or extract(isodow from event_row.event_date) <> 6 then
            raise exception 'El torneo especial seleccionado no está activo.';
        end if;
        new.event_id := event_row.id;
    elsif found and event_row.event_format = 'regular_tournament' then
        if event_row.archived or not public.validate_game_schedule(new.game, new.event_date, 720) then
            raise exception 'El torneo regular no corresponde a la rotación.';
        end if;
        new.event_id := event_row.id;
    elsif found then
        raise exception 'Ese registro corresponde a un evento archivado.';
    elsif public.validate_game_schedule(new.game, new.event_date, 720) then
        new.event_id := null;
    else
        raise exception 'No existe un torneo especial registrado para ese juego y fecha.';
    end if;

    if tg_op = 'UPDATE' and old.review_status = 'approved' then
        delete from public.minigame_observations
        where source_key = 'player-session-' || old.id;
    end if;
    new.review_status := 'pending';
    new.reviewed_at := null;
    new.review_note := null;
    return new;
end;
$$;
drop trigger if exists player_result_schedule_check on public.player_game_sessions;
create trigger player_result_schedule_check
    before insert or update or delete on public.player_game_sessions
    for each row execute function public.check_player_result_schedule();

-- Admin event entry: regular events require a complete award table; Saturday
-- events may first be registered as a shell and completed when the pool is known.
create or replace function public.admin_upsert_event_v2(
    p_game text,
    p_event_date date,
    p_event_format text,
    p_duration_minutes integer,
    p_event_start_local timestamp without time zone,
    p_total_coins bigint,
    p_tiers jsonb
)
returns bigint language plpgsql security definer set search_path = '' as $$
declare
    event_key bigint;
    award jsonb;
    award_count integer := 0;
    tier_min integer;
    tier_max integer;
    award_coins bigint;
    start_at timestamptz;
    has_awards boolean;
begin
    if not public.is_app_admin() then raise exception 'Permiso de administrador requerido.'; end if;
    has_awards := p_tiers is not null and jsonb_typeof(p_tiers) = 'array'
        and jsonb_array_length(p_tiers) = 8;
    if p_tiers is not null and jsonb_typeof(p_tiers) <> 'array' then
        raise exception 'Los premios deben ser una lista.';
    end if;
    if p_event_format = 'regular_tournament' then
        if not public.validate_game_schedule(p_game, p_event_date, p_duration_minutes)
           or p_event_start_local is not null or p_total_coins is null or not has_awards then
            raise exception 'El evento regular requiere fecha/juego válidos, 12 h, bolsa y ocho premios.';
        end if;
    elsif p_event_format = 'saturday_global' then
        if extract(isodow from p_event_date) <> 6 or p_duration_minutes <> 120
           or p_event_start_local is null then
            raise exception 'Registra un torneo global de 2 h con fecha de sábado y hora local.';
        end if;
        start_at := p_event_start_local at time zone 'Europe/Madrid';
        if ((start_at + make_interval(mins => p_duration_minutes))
            at time zone 'Europe/Madrid')::date <> p_event_date then
            raise exception 'La hora de inicio y las 2 h de duración deben terminar en el sábado indicado.';
        end if;
        if (p_total_coins is null) <> (p_tiers is null or jsonb_array_length(p_tiers) = 0) then
            raise exception 'Carga la bolsa y los ocho premios juntos, o deja ambos pendientes.';
        end if;
        if p_total_coins is not null and not has_awards then
            raise exception 'Completa los ocho premios o deja la bolsa y los premios pendientes.';
        end if;
    else
        raise exception 'Formato de torneo desconocido.';
    end if;
    if p_total_coins is not null and p_total_coins <= 0 then
        raise exception 'La bolsa debe ser mayor que cero.';
    end if;
    if has_awards then
        for award in select value from jsonb_array_elements(p_tiers) loop
            tier_min := (award->>'position_min')::integer;
            tier_max := (award->>'position_max')::integer;
            award_coins := (award->>'coins_awarded')::bigint;
            if (tier_min, tier_max) not in (
                (1,1),(2,2),(3,3),(4,25),(26,50),(51,100),(101,500),(501,1500)
            ) or award_coins is null or award_coins < 0 then
                raise exception 'Hay un premio o rango no válido.';
            end if;
            award_count := award_count + 1;
        end loop;
        if award_count <> 8 or exists (
            select 1 from jsonb_array_elements(p_tiers) entries(value)
            group by entries.value->>'position_min', entries.value->>'position_max'
            having count(*) > 1
        ) then
            raise exception 'Los ocho premios individuales deben ser unicos y validos.';
        end if;
    end if;

    select id into event_key from public.minigame_events
    where game = p_game and event_date = p_event_date and event_format = p_event_format
    for update;
    if event_key is null then
        insert into public.minigame_events(
            game,event_date,duration_minutes,total_coins,archived,event_format,event_start_at,event_start_local
        ) values (
            p_game,p_event_date,p_duration_minutes,p_total_coins,false,p_event_format,start_at,p_event_start_local
        ) returning id into event_key;
    else
        update public.minigame_events set duration_minutes=p_duration_minutes,
            total_coins=coalesce(p_total_coins,total_coins), archived=false,
            event_start_at=start_at,event_start_local=p_event_start_local
        where id=event_key;
    end if;
    if has_awards then
        delete from public.minigame_event_tier_awards where event_id=event_key;
        for award in select value from jsonb_array_elements(p_tiers) loop
            insert into public.minigame_event_tier_awards(event_id,position_min,position_max,coins_awarded)
            values(event_key,(award->>'position_min')::integer,(award->>'position_max')::integer,
                (award->>'coins_awarded')::bigint);
        end loop;
    end if;
    perform set_config('app.event_linking','true',true);
    update public.player_game_sessions set event_id=event_key
    where game=p_game and event_date=p_event_date and event_id is null;
    return event_key;
end;
$$;

-- Preserve the prior RPC name for older clients while applying the current
-- per-player reward semantics and regular-tournament validation.
create or replace function public.admin_save_event_data(
    p_game text,
    p_event_date date,
    p_duration_minutes integer,
    p_total_coins bigint,
    p_tiers jsonb
)
returns bigint language sql security definer set search_path = '' as $$
    select public.admin_upsert_event_v2(
        p_game, p_event_date, 'regular_tournament', p_duration_minutes,
        null::timestamp without time zone, p_total_coins, p_tiers
    );
$$;

drop function if exists public.admin_pending_game_results();
create function public.admin_pending_game_results()
returns table(
    id bigint, game text, event_date date, victories integer, final_position integer,
    played_minutes numeric, losses integer, activity_phase text, username text,
    total_coins bigint, event_ready boolean, event_format text, event_start_at timestamptz,
    ab_spent integer
)
language plpgsql security definer set search_path = '' as $$
begin
    if not public.is_app_admin() then raise exception 'Permiso de administrador requerido.'; end if;
    return query
    select s.id,s.game,s.event_date,s.victories,s.final_position,s.played_minutes,
        s.losses,s.activity_phase,p.username,e.total_coins,
        coalesce(e.id is not null and e.event_format in ('regular_tournament','saturday_global')
            and not e.archived and e.total_coins is not null
            and (select count(*) from public.minigame_event_tier_awards a where a.event_id=e.id)=8,false),
        e.event_format,e.event_start_at,s.ab_spent
    from public.player_game_sessions s
    join public.profiles p using(user_id)
    left join public.minigame_events e on e.id=s.event_id
        or (s.event_id is null and e.game=s.game and e.event_date=s.event_date
            and e.event_format='regular_tournament' and not e.archived)
    where s.review_status='pending'
    order by s.event_date,s.game,s.id;
end;
$$;

create or replace function public.admin_review_game_result(
    p_session_id bigint,
    p_approve boolean,
    p_total_coins bigint default null,
    p_duration_minutes integer default null,
    p_note text default null
)
returns void language plpgsql security definer set search_path = '' as $$
declare sample public.player_game_sessions%rowtype; event_row public.minigame_events%rowtype;
begin
    if not public.is_app_admin() then raise exception 'Permiso de administrador requerido.'; end if;
    select * into sample from public.player_game_sessions where id=p_session_id for update;
    if not found then raise exception 'Resultado no encontrado.'; end if;
    perform set_config('app.admin_review','true',true);
    if not p_approve then
        update public.player_game_sessions set review_status='rejected',reviewed_at=now(),review_note=left(p_note,500)
        where id=p_session_id;
        return;
    end if;
    if sample.final_position is null or sample.final_position < 1 then
        raise exception 'El resultado debe tener una posición final válida.';
    end if;
    if sample.event_id is not null then
        select * into event_row from public.minigame_events where id=sample.event_id;
    else
        select * into event_row from public.minigame_events
        where game=sample.game and event_date=sample.event_date
          and event_format='regular_tournament' and not archived limit 1;
    end if;
    if event_row.id is not null then
        if event_row.event_format='regular_tournament'
           and not public.validate_game_schedule(sample.game,sample.event_date,720) then
            raise exception 'El evento no corresponde al calendario regular.';
        elsif event_row.event_format='saturday_global'
           and (event_row.duration_minutes<>120 or event_row.archived) then
            raise exception 'El evento especial no está activo.';
        elsif event_row.event_format not in ('regular_tournament','saturday_global') then
            raise exception 'No se pueden aprobar resultados de eventos archivados.';
        end if;
    elsif not public.validate_game_schedule(sample.game,sample.event_date,720) then
        raise exception 'No se encuentra el evento especial o el torneo regular no es válido.';
    end if;
    update public.player_game_sessions set review_status='approved',reviewed_at=now(),review_note=left(p_note,500)
    where id=p_session_id;
    if sample.final_position between 4 and 1500 and event_row.id is not null
       and event_row.event_format='regular_tournament' and not event_row.archived
       and event_row.duration_minutes=720
       and (select count(*) from public.minigame_event_tier_awards a where a.event_id=event_row.id)=8 then
        perform public.sync_approved_player_observations(event_row.id);
    end if;
end;
$$;

create or replace function public.set_my_ranking_consent(p_enabled boolean)
returns void language plpgsql security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    update public.profiles set ranking_opt_in=coalesce(p_enabled,false) where user_id=auth.uid();
    if not found then raise exception 'No se encontró el perfil.'; end if;
end;
$$;

create or replace function public.get_my_game_history(p_limit integer default 10,p_offset integer default 0)
returns table(
    id bigint, game text, event_date date, victories integer, final_position integer,
    losses integer, activity_phase text, ab_spent integer, gross_ab bigint,
    net_ab bigint, prize_pending boolean, event_format text,
    event_start_local timestamp without time zone
)
language plpgsql stable security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    if p_limit not between 1 and 100 or p_offset < 0 then raise exception 'Paginación no válida.'; end if;
    return query
    select s.id,s.game,s.event_date,s.victories,s.final_position,s.losses,s.activity_phase,
        s.ab_spent,
        case when s.final_position>1500 then 0::bigint else a.coins_awarded end,
        case when s.final_position>1500 then -s.ab_spent::bigint
             when a.coins_awarded is not null then a.coins_awarded-s.ab_spent::bigint
             else null end,
        (s.final_position between 1 and 1500 and a.event_id is null),
        e.event_format,e.event_start_local
    from public.player_game_sessions s
    left join lateral (
        select ev.* from public.minigame_events ev
        where ev.id=s.event_id or (s.event_id is null and ev.game=s.game and ev.event_date=s.event_date)
        order by (ev.id=s.event_id) desc limit 1
    ) e on true
    left join public.minigame_event_tier_awards a
      on a.event_id=e.id and s.final_position between a.position_min and a.position_max
    where s.user_id=auth.uid() and s.review_status='approved'
    order by s.event_date desc,s.created_at desc,s.id desc
    limit p_limit offset p_offset;
end;
$$;

create or replace function public.get_my_coin_summary()
returns table(period_start date,period_label text,net_ab bigint,pending_results bigint)
language plpgsql stable security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    return query
    with itemized as (
        select s.event_date,
            case when s.final_position>1500 then -s.ab_spent::bigint
                 when a.coins_awarded is not null then a.coins_awarded-s.ab_spent::bigint
                 else null end as net,
            (s.final_position between 1 and 1500 and a.event_id is null) as pending
        from public.player_game_sessions s
        left join lateral (
            select ev.* from public.minigame_events ev
            where ev.id=s.event_id or (s.event_id is null and ev.game=s.game and ev.event_date=s.event_date)
            order by (ev.id=s.event_id) desc limit 1
        ) e on true
        left join public.minigame_event_tier_awards a
          on a.event_id=e.id and s.final_position between a.position_min and a.position_max
        where s.user_id=auth.uid() and s.review_status='approved'
    ), monthly as (
        select date_trunc('month',event_date)::date as month_start,
            coalesce(sum(net),0)::bigint as month_net,
            count(*) filter(where pending)::bigint as missing
        from itemized group by 1
    ), alltime as (
        select coalesce(sum(net),0)::bigint as total,
            count(*) filter(where pending)::bigint as missing from itemized
    )
    select null::date,'Acumulado histórico',a.total,a.missing from alltime a
    union all
    select null::date,'AÃ±o en curso',coalesce(sum(net),0)::bigint,
        count(*) filter(where pending)::bigint
    from itemized
    where event_date >= date_trunc('year',timezone('Europe/Madrid',now()))::date
    union all
    select m.month_start,to_char(m.month_start,'TMMonth YYYY'),m.month_net,m.missing from monthly m
    order by 1 desc nulls first;
end;
$$;

create or replace function public.get_public_leaderboard(p_metric text)
returns table(username text,parcel_count bigint,net_ab bigint,incomplete boolean)
language plpgsql stable security definer set search_path = '' as $$
begin
    if p_metric not in ('parcels','monthly_ab') then raise exception 'Ranking no válido.'; end if;
    return query
    with approved as (
        select s.user_id,s.event_date,
            case when s.final_position>1500 then -s.ab_spent::bigint
                 when a.coins_awarded is not null then a.coins_awarded-s.ab_spent::bigint
                 else null end as net,
            (s.final_position between 1 and 1500 and a.event_id is null) as pending
        from public.player_game_sessions s
        left join lateral (
            select ev.* from public.minigame_events ev
            where ev.id=s.event_id or (s.event_id is null and ev.game=s.game and ev.event_date=s.event_date)
            order by (ev.id=s.event_id) desc limit 1
        ) e on true
        left join public.minigame_event_tier_awards a
          on a.event_id=e.id and s.final_position between a.position_min and a.position_max
        where s.review_status='approved'
    ), totals as (
        select p.user_id,p.username,
            (p.common_parcels+p.rare_parcels+p.epic_parcels+p.legendary_parcels)::bigint as parcels,
            coalesce(sum(a.net) filter(where a.event_date>=date_trunc('month',timezone('Europe/Madrid',now()))::date),0)::bigint as current_net,
            coalesce(bool_or(a.pending) filter(where a.event_date>=date_trunc('month',timezone('Europe/Madrid',now()))::date),false) as incomplete
        from public.profiles p left join approved a on a.user_id=p.user_id
        where p.ranking_opt_in=true
        group by p.user_id,p.username,p.common_parcels,p.rare_parcels,p.epic_parcels,p.legendary_parcels
    )
    select t.username,t.parcels,t.current_net,t.incomplete
    from totals t
    order by case when p_metric='parcels' then t.parcels end desc,
             case when p_metric='monthly_ab' then t.current_net end desc,
             lower(t.username);
end;
$$;

revoke all on function public.admin_upsert_event_v2(text,date,text,integer,timestamp without time zone,bigint,jsonb) from public,anon;
revoke all on function public.admin_save_event_data(text,date,integer,bigint,jsonb) from public,anon;
revoke all on function public.set_my_ranking_consent(boolean) from public,anon;
revoke all on function public.get_my_game_history(integer,integer) from public,anon;
revoke all on function public.get_my_coin_summary() from public,anon;
revoke all on function public.get_public_leaderboard(text) from public,anon;
revoke all on function public.admin_pending_game_results() from public,anon;
revoke all on function public.admin_review_game_result(bigint,boolean,bigint,integer,text) from public,anon;
grant execute on function public.admin_upsert_event_v2(text,date,text,integer,timestamp without time zone,bigint,jsonb) to authenticated;
grant execute on function public.admin_save_event_data(text,date,integer,bigint,jsonb) to authenticated;
grant execute on function public.set_my_ranking_consent(boolean) to authenticated;
grant execute on function public.get_my_game_history(integer,integer) to authenticated;
grant execute on function public.get_my_coin_summary() to authenticated;
grant execute on function public.get_public_leaderboard(text) to authenticated;
grant execute on function public.admin_pending_game_results() to authenticated;
grant execute on function public.admin_review_game_result(bigint,boolean,bigint,integer,text) to authenticated;

commit;
