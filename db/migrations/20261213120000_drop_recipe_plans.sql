-- Contract for the week plan: the plan tables go, with whatever plans and repeats
-- they still hold. The code stopped reading and writing them in the release
-- before this one, and a person re-logs anything they still want with the Log
-- sheet. Grocery lines keep their source 'plan' value, so nothing there moves.
--
-- The week_plan_changes notification kind leaves the api's registry in the same
-- release, so its stored notifications and the preferences for it go first:
-- the inbox and Settings look every row's kind up in that registry, and a row
-- of a kind it no longer has would fail the read.

delete from public.notifications
    where kind = 'week_plan_changes';

delete from public.notification_prefs
    where kind = 'week_plan_changes';

-- foodable:contract the week plan is retired and the release before this one stopped reading plan_rules
drop table if exists public.plan_rules;

-- foodable:contract the week plan is retired and the release before this one stopped reading recipe_plans
drop table if exists public.recipe_plans;
