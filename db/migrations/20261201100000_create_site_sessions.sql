-- Browser sign-in sessions the api issues (I6, Q13, Q78).
--
-- The nm_session cookie holds 32 random bytes; this table keeps only the
-- sha256 hex of that value as the id, so a copy of the table signs nobody in.
-- Signing out deletes nothing: it sets revoked_at, so "sign out everywhere"
-- is one update over a person's rows. expires_at slides forward as the
-- session is used (30 days after the last use).
--
-- Only the api reads or writes these rows, as the system (the owner
-- connection): a session is looked up before anyone is known, so there is no
-- person to scope it by. Row level security is on with no foodable_app
-- policy, so the app role reaches nothing here.
--
-- Additive and idempotent: a rollback deletes this file's ledger row and a
-- re-cutover applies it again over the table that is still there (Q25).

create table if not exists public.site_sessions (
    id text primary key,
    user_id uuid not null references public.users (id) on delete cascade,
    household_id uuid,
    created_at timestamptz not null default now(),
    last_seen_at timestamptz,
    expires_at timestamptz not null,
    revoked_at timestamptz,
    user_agent text
);

alter table public.site_sessions enable row level security;

grant select, insert, update, delete on public.site_sessions to service_role;
grant select, insert, update, delete on public.site_sessions to foodable_app;
revoke all on public.site_sessions from anon, authenticated;

-- Revoke-all and the person's own list read by person.
create index if not exists site_sessions_user_idx
    on public.site_sessions (user_id);

-- The sweep deletes what has expired or was revoked long ago.
create index if not exists site_sessions_expires_idx
    on public.site_sessions (expires_at);
