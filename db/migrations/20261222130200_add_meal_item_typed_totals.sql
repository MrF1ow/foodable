-- Marks a meal item whose totals were typed (a quick log) and not worked out from a
-- food. A constant default, so Postgres adds it without rewriting the table, and the
-- api that is running while this applies (which names none of it) keeps reading and
-- writing meal items as before. Nothing sets it yet, so every item reads as it did.
-- Additive only: nothing dropped or changed, nothing backfilled.
--
-- This file locks meal_items and no other table, so while it waits for it it holds no
-- other one.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies it
-- again over the column that is still there.

alter table public.meal_items
    add column if not exists typed_totals boolean not null default false;
