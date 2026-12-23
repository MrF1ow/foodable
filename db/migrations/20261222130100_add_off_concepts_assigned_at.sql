-- When the Open Food Facts copy's products were last matched to concepts, for the
-- state row the sync keeps: null until something records it, and nothing writes it
-- yet, so the row reads as it did. Additive only: one nullable column, nothing
-- dropped or changed, nothing backfilled.
--
-- This file locks off_sync_state and no other table, so while it waits for it it holds
-- no other one. A lookup reads it and then off_products, and the sync's follow step
-- reads foods before it updates it, so a file that held a second table could close a
-- cycle with either.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies it
-- again over the column that is still there.

alter table public.off_sync_state
    add column if not exists concepts_assigned_at timestamptz;
