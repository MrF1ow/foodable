-- Parity databases only (the api's parity replay and the web's harness). Never a migration.
--
-- A recording runs at one frozen instant. The app reads time through
-- src/domain/clock.ts; this file does the same for SQL. It makes `now()`, and
-- every column default that calls it, answer the `foodable.now` database
-- setting, and makes `gen_random_uuid()` defaults deterministic, so the
-- production statements stay as they are and a recording made on any day, or
-- twice, is byte-identical.
--
--   public.now_utc()          the frozen instant (the real clock if unset)
--   public.now()              shadows pg_catalog.now(); the database's
--                             search_path is `public, pg_catalog`, so an
--                             unqualified now() finds this one first
--   public.gen_random_uuid()  uuid from md5(<call>#<n>) with version nibble 0,
--                             counted per call in public.parity_ids; the
--                             harness resets it with `update parity_ids set
--                             call = $1, n = 0` as it starts each call. A row
--                             whose id has version nibble 0 was named by this
--                             default, not by newId() (which makes version 5).
--
-- The database's TimeZone is pinned to UTC as well. A cluster takes its
-- `timezone` from the TZ of the host that ran initdb, and `to_jsonb` and
-- `::text` print every timestamptz in it, so without the pin a recording made
-- in New York differs from one made on a UTC runner or in Tokyo. The Python
-- replay must pin its database the same way (see README.md).
--
-- The harness replaces {{instant}} and runs this file as the database owner.

do $$
begin
    execute format('alter database %I set foodable.now = %L', current_database(), '{{instant}}');
    execute format('alter database %I set search_path = public, pg_catalog', current_database());
    execute format('alter database %I set timezone = %L', current_database(), 'UTC');
end $$;

set foodable.now = '{{instant}}';
set search_path = public, pg_catalog;
set timezone = 'UTC';

create function public.now_utc() returns timestamptz
    language sql stable
    as $$ select coalesce(nullif(current_setting('foodable.now', true), '')::timestamptz, clock_timestamp()) $$;

create function public.now() returns timestamptz
    language sql stable
    as $$ select public.now_utc() $$;

create table public.parity_ids (call integer not null default 0, n integer not null default 0);
insert into public.parity_ids values (0, 0);
grant select, insert, update, delete on public.parity_ids to public;

create function public.gen_random_uuid() returns uuid
    language plpgsql volatile
    as $$
declare
    c integer;
    k integer;
    h text;
begin
    update public.parity_ids set n = n + 1 returning call, n into c, k;
    h := md5(c || '#' || k);
    return (substr(h, 1, 12) || '0' || substr(h, 14))::uuid;
end $$;

-- Column defaults are resolved when the table is made, so repoint the ones
-- that call now() or gen_random_uuid() at the shadows above.
do $$
declare
    r record;
begin
    for r in
        select format('%I.%I', n.nspname, c.relname) as tbl,
               a.attname as col,
               pg_get_expr(d.adbin, d.adrelid) as expr
        from pg_attrdef d
        join pg_class c on c.oid = d.adrelid
        join pg_namespace n on n.oid = c.relnamespace
        join pg_attribute a on a.attrelid = d.adrelid and a.attnum = d.adnum
        where n.nspname = 'public'
          and c.relkind = 'r'
          and a.attgenerated = ''
          and (pg_get_expr(d.adbin, d.adrelid) like '%now()%'
               or pg_get_expr(d.adbin, d.adrelid) like '%gen_random_uuid()%')
          and pg_get_expr(d.adbin, d.adrelid) not like '%public.%'
    loop
        execute format(
            'alter table %s alter column %I set default %s',
            r.tbl, r.col,
            regexp_replace(
                regexp_replace(r.expr, '(pg_catalog\.)?gen_random_uuid\(\)', 'public.gen_random_uuid()', 'g'),
                '(pg_catalog\.)?now\(\)', 'public.now()', 'g')
        );
    end loop;
end $$;
