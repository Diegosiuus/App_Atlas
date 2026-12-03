# Supabase setup for account review and shared training

Run migrations `0001_initial_schema.sql`, `0002_player_game_results.sql`,
`0003_usernames_review_and_training.sql`, `0004_tournament_format.sql`,
`0005_archive_discontinued_saturdays.sql`, `0006_admin_event_forms_and_tiers.sql`,
`0007_fix_admin_result_rejection.sql`, `0008_enforce_tournament_rotation.sql`,
`0009_top_three_individual_awards.sql`, `0010_store_top_three_without_training.sql`,
`0011_player_history_and_training_scope.sql`, `0012_support_feedback.sql`, and
`0013_rewards_saturday_events_and_golf_v.sql`, followed by
`0014_exact_ab_spend_by_losses.sql` and
`0015_anonymous_ranking_display.sql`, and `0016_saturday_player_minutes.sql`, in that order in the Supabase SQL Editor.
Migration 0004 preserves existing results,
archives legacy events (while recognizing eligible 12-hour regular events),
and adds experimental fields without deleting the old play-time column.
Migration 0005 ensures discontinued last-Saturday events are labeled as legacy
and archived, including on databases that applied an earlier 0004 draft.
Migration 0006 adds event-level aggregate coin awards for the five rank bands
and admin-only form RPCs. Its initial approval prerequisite is superseded by
migration 0011.
Migration 0007 fixes the admin rejection path so a result can be rejected without
event pool or tier data and the database trigger does not reset it to pending.
Migration 0008 enforces the game rotation anchored at 5 April 2026 (Warship),
archives invalid active event rows without deleting them, and limits current
regular tournaments to one active event per date. Admin event data is loaded and
updated by date; player and admin forms report rotation mismatches before saving.
Migration 0009 adds separate awards for places 1, 2, and 3 to each event. Existing
events retain their five bands; together the three individual awards and five
band awards form the eight award rows required before an event can train the
prediction model. Approval of a player's own result does not depend on the awards
being complete.
Migration 0010 was superseded by 0011. Migration 0011 limits manual anonymous
observations to positions 25, 50, 100, 500, and 1500; lets players record any
positive final position; and stores zero coins for positions above 1500. Player
results are visible in "Mis partidas" only after admin approval. Approval is not
blocked by missing event prize data. Approved player results from positions 4–1500
are included anonymously in training when the event data is complete; results at
positions 1–3 or above 1500 remain only in the player's history. If the event is
completed after approval, those eligible results are synchronized automatically.
Migration 0012 adds private support reports, user submission limits, and
admin-only report review/status functions.
Migration 0013 adds net AB accounting, explicit ranking consent, paged approved
history, annual/monthly coin summaries, and an opt-in public leaderboard. It also
adds manually scheduled Saturday global tournaments, preserves their local
Europe/Madrid start time, renames regular Golf history through 3 December 2026
to Golf (V), and reserves the new Golf rotation from 13 December 2026 onward.
Saturday tournaments are kept for history and rewards; they are excluded from
the regular 12-hour prediction model. Migration 0013 adds initial checks for defeat counts and paid continuations.
Migration 0014 backfills historical AB costs and enforces the exact mapping from
final defeats to 0, 10, 35, or 85 AB.
Migration 0015 separates consent to participate in the public ranking from
consent to display the username. Existing participants default to anonymous;
their parcel and monthly net AB figures remain visible only if they have opted
into the ranking.
Migration 0016 records Saturday tournament results with victories, final
position, and played minutes (1–120). It does not collect losses, AB spent, or
activity phase for those events. Minutes remain in private history for possible
future models and do not affect current predictions.

After you have signed up and confirmed your own account, grant that account
administrator access from the SQL Editor. Replace the email with the exact
email used for your account:

```sql
insert into public.app_admins (user_id)
select id from auth.users where lower(email) = lower('YOUR_EMAIL')
on conflict (user_id) do nothing;
```

The query should insert exactly one row. Do not add the Supabase `service_role`
key to the app or its `.env`; the app uses the publishable key and user access
tokens, while privileged work is restricted to database functions that check
the authenticated user's admin row.

In the Admin screen, save the event date, total coin pool, the individual awards
for places 1, 2, and 3, and the per-player award for each rank band. Each entered
band amount is paid to every player in that band; it is not divided among them
and does not need to sum to the event's total coin pool. The total pool is stored
as separate event information. Then add anonymous observations individually or
review submitted player results.
Regular tournaments on Monday, Tuesday, Thursday, or Sunday are accepted.
Saturday global tournaments last two hours, are selected manually by game, and
may begin Friday night if they end on the local Saturday date. Register their
start time in Spain's Europe/Madrid timezone. Saturday results and awards are
kept for history and net AB totals, but excluded from predictions. Legacy data,
including earlier Saturday events, is retained but excluded from predictions.
A user's result stays private and pending until approved; only eligible results
from regular 12-hour tournaments at positions 4 through 1500 are copied to the
anonymous model table.

Email alerts for support reports are currently **disabled by product decision**.
The app saves reports in Supabase and makes them available in Admin; it does not
invoke the notification function. Revisit Resend only after explicitly deciding
to reactivate email, verifying a sender domain, and testing the complete flow.
If reactivated, keep the Resend key and sender configuration in Supabase Edge
Function secrets; never put them in `.env`, the public app configuration, or GitHub.
