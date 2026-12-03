"""The parity snapshot reads rows as the TS recorder's ``JSON.parse`` does."""

import json
import uuid

import psycopg

from tests.support.parity_replay import Snapshotter, diff_snapshots
from tests.support.pg import TempPostgres


def test_a_scaled_numeric_reads_as_the_ts_recorder_reads_it(pg: TempPostgres) -> None:
    # numeric(6, 2) stores 150 as 150.00; JSON.parse gives the recorder 150, so a
    # golden says 150, and psycopg's 150.0 must not differ from it.
    database = f"snap_{uuid.uuid4().hex[:8]}"
    with pg.admin() as conn:
        conn.execute(f"create database {database}")  # pyright: ignore[reportArgumentType, reportCallIssue]
    url = pg.url_for("postgres", database)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "create table public.goals (id int primary key, protein_g numeric(6, 2))"
        )
        conn.execute("insert into public.goals values (1, 150)")
    snapshots = Snapshotter(url)
    try:
        before = snapshots.snapshot()
        snapshots.execute("update public.goals set protein_g = 160.5 where id = 1")
        after = snapshots.snapshot()
    finally:
        snapshots.close()
    changes = diff_snapshots(before, after)["goals"]["updated"][0]["changes"]
    assert json.dumps(changes) == '{"protein_g": [150, 160.5]}'
