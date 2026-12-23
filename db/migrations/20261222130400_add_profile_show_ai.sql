-- Whether this person sees the mark on what an agent made. A constant default, so
-- Postgres adds it without rewriting the table, and the api that is running while this
-- applies (which names none of it) keeps reading and writing profiles as before.
-- Nothing sets it yet, so every profile reads as it did. Additive only: nothing
-- dropped or changed, nothing backfilled.
--
-- This file locks profiles and no other table, so while it waits for it it holds no
-- other one.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies it
-- again over the column that is still there.

alter table public.profiles
    add column if not exists show_ai boolean not null default false;
