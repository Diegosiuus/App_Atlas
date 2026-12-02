begin;

-- AB spending is determined by the final loss count: 0-7 -> 0, 8 -> 10,
-- 9 -> 35, and 10 -> 85. Avoid the update trigger because it resets approved
-- sessions to pending and removes their synchronized training observations.
alter table public.player_game_sessions disable trigger player_result_schedule_check;

update public.player_game_sessions
set ab_spent = case
    when losses is null or losses <= 7 then 0
    when losses = 8 then 10
    when losses = 9 then 35
    when losses = 10 then 85
end
where ab_spent is distinct from case
    when losses is null or losses <= 7 then 0
    when losses = 8 then 10
    when losses = 9 then 35
    when losses = 10 then 85
end;

alter table public.player_game_sessions enable trigger player_result_schedule_check;

alter table public.player_game_sessions
    drop constraint if exists player_game_sessions_ab_spent_loss_consistency,
    add constraint player_game_sessions_ab_spent_loss_consistency check (
        case
            when losses is null or losses between 0 and 7 then ab_spent = 0
            when losses = 8 then ab_spent = 10
            when losses = 9 then ab_spent = 35
            when losses = 10 then ab_spent = 85
            else false
        end
    );

commit;
