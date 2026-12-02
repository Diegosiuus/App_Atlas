begin;

-- Ranking participation and identity display are separate, explicit choices.
-- Existing participants remain opted in but are anonymous until they choose
-- to show their username.
alter table public.profiles
    add column if not exists ranking_show_username boolean not null default false;

-- Keep the previous one-argument RPC safe for older app builds: opting in
-- through an older client never exposes a username.
create or replace function public.set_my_ranking_consent(p_enabled boolean)
returns void language plpgsql security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    update public.profiles
    set ranking_opt_in = coalesce(p_enabled, false),
        ranking_show_username = false
    where user_id = auth.uid();
    if not found then raise exception 'No se encontró el perfil.'; end if;
end;
$$;

create or replace function public.set_my_ranking_preferences(
    p_enabled boolean,
    p_show_username boolean
)
returns void language plpgsql security definer set search_path = '' as $$
begin
    if auth.uid() is null then raise exception 'Inicia sesión.'; end if;
    update public.profiles
    set ranking_opt_in = coalesce(p_enabled, false),
        ranking_show_username = coalesce(p_enabled, false)
            and coalesce(p_show_username, false)
    where user_id = auth.uid();
    if not found then raise exception 'No se encontró el perfil.'; end if;
end;
$$;

create or replace function public.get_public_leaderboard(p_metric text)
returns table(username text, parcel_count bigint, net_ab bigint, incomplete boolean)
language plpgsql stable security definer set search_path = '' as $$
begin
    if p_metric not in ('parcels', 'monthly_ab') then
        raise exception 'Ranking no válido.';
    end if;
    return query
    with approved as (
        select s.user_id, s.event_date,
            case when s.final_position > 1500 then -s.ab_spent::bigint
                 when a.coins_awarded is not null then a.coins_awarded - s.ab_spent::bigint
                 else null end as net,
            (s.final_position between 1 and 1500 and a.event_id is null) as pending
        from public.player_game_sessions s
        left join lateral (
            select ev.* from public.minigame_events ev
            where ev.id = s.event_id
               or (s.event_id is null and ev.game = s.game and ev.event_date = s.event_date)
            order by (ev.id = s.event_id) desc
            limit 1
        ) e on true
        left join public.minigame_event_tier_awards a
          on a.event_id = e.id
         and s.final_position between a.position_min and a.position_max
        where s.review_status = 'approved'
    ), totals as (
        select p.user_id, p.username, p.ranking_show_username,
            (p.common_parcels + p.rare_parcels + p.epic_parcels + p.legendary_parcels)::bigint as parcels,
            coalesce(sum(a.net) filter (
                where a.event_date >= date_trunc('month', timezone('Europe/Madrid', now()))::date
            ), 0)::bigint as current_net,
            coalesce(bool_or(a.pending) filter (
                where a.event_date >= date_trunc('month', timezone('Europe/Madrid', now()))::date
            ), false) as incomplete
        from public.profiles p
        left join approved a on a.user_id = p.user_id
        where p.ranking_opt_in = true
        group by p.user_id, p.username, p.ranking_show_username,
            p.common_parcels, p.rare_parcels, p.epic_parcels, p.legendary_parcels
    )
    select case when t.ranking_show_username then t.username else 'Anónimo' end,
        t.parcels, t.current_net, t.incomplete
    from totals t
    order by case when p_metric = 'parcels' then t.parcels end desc,
             case when p_metric = 'monthly_ab' then t.current_net end desc,
             case when t.ranking_show_username then lower(t.username) else '' end;
end;
$$;

revoke all on function public.set_my_ranking_consent(boolean) from public, anon;
revoke all on function public.set_my_ranking_preferences(boolean, boolean) from public, anon;
revoke all on function public.get_public_leaderboard(text) from public, anon;
grant execute on function public.set_my_ranking_consent(boolean) to authenticated;
grant execute on function public.set_my_ranking_preferences(boolean, boolean) to authenticated;
grant execute on function public.get_public_leaderboard(text) to authenticated;

commit;
