-- Pre-logging: a log with a Through day writes one ordinary meal per day, and the
-- copies share a log_batch_id so "Delete this and later" can remove them as one
-- series. Nothing else about the range is stored, and an edit never changes it.
-- meal_items.recipe_version remembers whose version of a recipe an item was
-- logged on ('base', or null for the person's own), so a later re-snapshot keeps
-- a meal logged on the base recipe on it.
--
-- Expand only: two nullable columns and a partial index, nothing backfilled. A
-- meal or item that exists today reads as it did (no batch, the person's own
-- version).

alter table public.meals
    add column if not exists log_batch_id uuid;

create index if not exists meals_user_log_batch_idx
    on public.meals (user_id, log_batch_id)
    where log_batch_id is not null;

alter table public.meal_items
    add column if not exists recipe_version text;
