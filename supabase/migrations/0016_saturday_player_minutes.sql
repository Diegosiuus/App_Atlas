begin;

-- Saturday global tournaments are loss-free. Keep their completion time for
-- history and possible future models, without changing regular-tournament data.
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
        if new.played_minutes is null or new.played_minutes > 120 then
            raise exception 'En torneos mundiales indica un tiempo entre 1 y 120 minutos.';
        end if;
        if new.losses is not null or new.ab_spent <> 0 or new.activity_phase is not null then
            raise exception 'Los torneos mundiales no registran derrotas, gasto de AB ni franja.';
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

-- PostgreSQL cannot change a function's table return shape with CREATE OR REPLACE.
drop function public.get_my_game_history(integer, integer);
create function public.get_my_game_history(p_limit integer default 10,p_offset integer default 0)
returns table(
    id bigint, game text, event_date date, victories integer, final_position integer,
    played_minutes numeric, losses integer, activity_phase text, ab_spent integer,
    gross_ab bigint, net_ab bigint, prize_pending boolean, event_format text,
    event_start_local timestamp without time zone
)
language plpgsql stable security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    if p_limit not between 1 and 100 or p_offset < 0 then raise exception 'Paginación no válida.'; end if;
    return query
    select s.id,s.game,s.event_date,s.victories,s.final_position,s.played_minutes,
        s.losses,s.activity_phase,s.ab_spent,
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

revoke all on function public.get_my_game_history(integer,integer) from public,anon;
grant execute on function public.get_my_game_history(integer,integer) to authenticated;

commit;
