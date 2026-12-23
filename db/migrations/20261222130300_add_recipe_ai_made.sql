-- Marks a recipe an agent made. A constant default, so Postgres adds it without
-- rewriting the table, and the api that is running while this applies (which names
-- none of it) keeps reading and writing recipes as before. Nothing sets it yet, so
-- every recipe reads as it did. Additive only: nothing dropped or changed, nothing
-- backfilled.
--
-- This file locks recipes and no other table, so while it waits for it it holds no
-- other one.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies it
-- again over the column that is still there.

alter table public.recipes
    add column if not exists ai_made boolean not null default false;
