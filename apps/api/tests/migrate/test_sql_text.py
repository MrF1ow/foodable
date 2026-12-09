"""migrate/sql_text.py: the statement splitter and the transaction-control guard.

Every case is ported from ``apps/server/src/db/migrate.test.ts``, whose expected values
are the spec: the guard must refuse exactly what the TypeScript runner refused.
"""

import pytest

from foodable_api.migrate.files import list_migration_files
from foodable_api.migrate.sql_text import (
    find_transaction_control_statement,
    split_sql_statements,
)


def test_splits_on_top_level_semicolons_only() -> None:
    assert split_sql_statements("""select 'a;b'; select "x;y" from t; select 1""") == [
        "select 'a;b'",
        'select "x;y" from t',
        "select 1",
    ]


def test_keeps_dollar_quoted_bodies_whole_including_custom_tags() -> None:
    fn = """create function f() returns int language plpgsql as $fn$
begin
  commit;
  return 1;
end;
$fn$"""
    assert split_sql_statements(f"{fn}; select 2;") == [fn, "select 2"]


def test_drops_comments_including_nested_block_comments() -> None:
    assert split_sql_statements("""-- commit;
/* outer /* inner */ commit; */ select 1;""") == ["select 1"]


def test_handles_doubled_quotes_and_e_string_escapes() -> None:
    assert split_sql_statements(r"""select 'it''s;'; select E'a\';b'; select 3""") == [
        "select 'it''s;'",
        r"select E'a\';b'",
        "select 3",
    ]


def test_does_not_treat_positional_parameters_as_dollar_quotes() -> None:
    assert split_sql_statements("select $1; select 2") == ["select $1", "select 2"]


def test_a_quote_at_the_very_start_is_not_an_e_string() -> None:
    # The character before index 0 does not exist: it must not wrap round to the
    # last character of the text (Python's index -1), which here is an "E".
    assert split_sql_statements(r"'a\'; select 1; --E") == [r"'a\'", "select 1"]


def test_an_unterminated_dollar_quote_runs_to_the_end() -> None:
    assert split_sql_statements("select 1; do $x$ select 2; select 3") == [
        "select 1",
        "do $x$ select 2; select 3",
    ]


def test_a_hostile_file_does_not_stall_the_splitter() -> None:
    # One linear pass, no backtracking: a long run of quote-like characters finishes.
    split_sql_statements("'" * 200_000)
    split_sql_statements("$" * 200_000)
    split_sql_statements("/*" * 100_000)


@pytest.mark.parametrize(
    "sql_text",
    [
        "create table t(id int); commit;",
        "create table t(id int);\ncommit\n;",
        "commit and chain;",
        "end and no chain;",
        "rollback to savepoint s;",
        "prepare transaction 'x';",
        "select '/*'; commit; select '*/';",
        "select '$fn$'; commit; select '$fn$';",
        "BEGIN ISOLATION LEVEL READ COMMITTED, READ ONLY;",
        "  Start Transaction;",
        "abort",
    ],
)
def test_finds_the_control_statement(sql_text: str) -> None:
    assert find_transaction_control_statement(sql_text) is not None


@pytest.mark.parametrize(
    "sql_text",
    [
        "select 'commit;';",
        "-- commit;\nselect 1;",
        "/* /* nested */ commit; */ select 1;",
        "do $$ begin perform 1; end $$;",
        "create table public.ending(id int);",
        "alter table t add column begin_at timestamptz;",
    ],
)
def test_accepts_statements_that_only_mention_one(sql_text: str) -> None:
    assert find_transaction_control_statement(sql_text) is None


TX_FORMS = [
    "begin;",
    "BEGIN WORK;",
    "begin transaction;",
    "START TRANSACTION;",
    "START TRANSACTION READ ONLY;",
    "BEGIN ISOLATION LEVEL SERIALIZABLE;",
    "commit;",
    "COMMIT WORK;",
    "commit transaction;",
    "end;",
    "END WORK;",
    "end transaction;",
    "rollback;",
    "ROLLBACK WORK;",
    "rollback transaction;",
    "abort;",
]


@pytest.mark.parametrize("statement", TX_FORMS)
def test_guard_finds_every_nested_transaction_form(statement: str) -> None:
    text = f"{statement}\ncreate table public.work_row(id int);"
    assert find_transaction_control_statement(text) is not None


def test_no_current_migration_contains_one() -> None:
    files = list_migration_files()
    assert len(files) > 50
    for file in files:
        text = file.path.read_bytes().decode("utf-8")
        assert (file.name, find_transaction_control_statement(text)) == (
            file.name,
            None,
        )
