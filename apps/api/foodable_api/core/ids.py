"""The one place the api makes a row id (Q75, I2).

The Python side of ``apps/server/src/domain/ids.ts``. Outside a parity run ``new_id()`` is
a random uuid4. A parity run sets ``FOODABLE_PARITY_IDS=1`` (where ``parity_allowed``
says the seams apply, ``core/clock.py``), the replay calls ``set_parity_call(<call
index>)`` before each call it makes, and then every id is
``uuid5(PARITY_ID_NAMESPACE, "<call index>#<n>")``, ``n`` counting the ids that call
made: the ids the TS recording made, in the same order, so rows read
``order by created_at, id`` come back in one order.
"""

import hashlib
import os
import re
import secrets
import uuid

from foodable_api.core.clock import PARITY_IDS_ENV, parity_allowed

# uuid5(NAMESPACE_DNS, "parity.foodable.invalid"), as in ids.ts.
PARITY_ID_NAMESPACE = "887d0ea7-3a11-5c73-9e62-07b97e42f916"
_NAMESPACE = uuid.UUID(PARITY_ID_NAMESPACE)

# Per process by design: the parity replay's call counter, read only in a parity run.
_call_index = 0
_issued = 0
_secrets = 0


def _repeatable() -> bool:
    return os.environ.get(PARITY_IDS_ENV) == "1" and parity_allowed()


def set_parity_call(index: int) -> None:
    """Start call ``index``: the next id is ``<index>#0``. Parity runs only."""
    global _call_index, _issued, _secrets
    _call_index, _issued, _secrets = index, 0, 0


def parity_call_follows_db() -> bool:
    """Whether a transaction should read the harness's call index (``parity_ids``).

    A recorder that drives the api from another process (the page recorder) moves
    ``parity_ids.call`` but cannot call ``set_parity_call`` here, so in a parity run
    each transaction follows the table instead (``follow_parity_call``)."""
    return _repeatable()


def follow_parity_call(index: int) -> None:
    """Start call ``index`` unless it is already the current one."""
    if index != _call_index:
        set_parity_call(index)


def new_id() -> str:
    """A new row id."""
    global _issued
    if not _repeatable():
        return str(uuid.uuid4())
    name = f"{_call_index}#{_issued}"
    _issued += 1
    return str(uuid.uuid5(_NAMESPACE, name))


def secret_bytes(size: int) -> bytes:
    """``size`` random bytes for a secret a person is shown once. In a parity run they
    are the first ``size`` bytes of sha256 of ``"<call index>#s<n>"``, as in TS."""
    global _secrets
    if not _repeatable():
        return secrets.token_bytes(size)
    digest = hashlib.sha256(f"{_call_index}#s{_secrets}".encode()).digest()
    _secrets += 1
    return digest[:size]


# The input forms Postgres's uuid_in takes: 32 hex digits, optionally in braces,
# with an optional hyphen after any group of four.
_HEX32 = r"[0-9a-fA-F]{4}(?:-?[0-9a-fA-F]{4}){7}"
_PG_UUID = re.compile(rf"\{{{_HEX32}\}}|{_HEX32}")


def is_pg_uuid(value: str) -> bool:
    """Whether Postgres takes this text as a uuid. Not ``uuid.UUID``, which also
    takes ``urn:uuid:`` forms Postgres refuses. A row id that is not one names no
    row, so a caller treats it as a row that is gone."""
    return _PG_UUID.fullmatch(value) is not None
