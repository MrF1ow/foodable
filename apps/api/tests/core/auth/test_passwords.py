"""core/auth/passwords.py: PHC strings the TypeScript server wrote verify here.

The fixtures are ``Bun.password`` output recorded from the TS server (``tests/fixtures/passwords.json``):
argon2id (Bun's default), bcrypt, a bcrypt password of exactly 72 bytes and over 72
bytes (Bun pre-hashes those with SHA-512), the older ``$2a$`` prefix, and the
passwords tried against the dummy hash sign-in verifies an unknown email against.
"""

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.auth.passwords import (
    DUMMY_PASSWORD_HASH,
    hash_password,
    is_bcrypt_hash,
    verify_password,
)

FIXTURES = json.loads(
    (Path(__file__).parents[2] / "fixtures" / "passwords.json").read_text("utf-8")
)
CASES: list[dict[str, Any]] = FIXTURES["cases"]


def test_the_fixtures_cover_argon2id_bcrypt_long_bcrypt_and_the_dummy_hash() -> None:
    names = {case["name"] for case in CASES}
    assert {"argon2id", "bcrypt", "bcrypt-over-72-bytes", "bcrypt-2a-prefix"} <= names
    assert FIXTURES["dummy_hash"]["tried"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
async def test_a_ts_hashed_password_verifies_and_a_wrong_one_does_not(
    case: dict[str, Any],
) -> None:
    assert await verify_password(case["plaintext"], case["hash"])
    assert not await verify_password(case["wrong"], case["hash"])


def test_the_dummy_hash_has_the_live_hashers_algorithm_and_cost() -> None:
    assert DUMMY_PASSWORD_HASH.startswith("$argon2id$v=19$m=65536,t=2,p=1$")
    salt, digest = DUMMY_PASSWORD_HASH.split("$")[4:]
    assert len(base64.b64decode(salt + "=")) == 32
    assert len(base64.b64decode(digest + "=")) == 32


async def test_the_dummy_hash_verifies_nothing_without_raising() -> None:
    for tried in FIXTURES["dummy_hash"]["tried"]:
        assert (
            await verify_password(tried["plaintext"], DUMMY_PASSWORD_HASH)
            is (tried["verifies"])
        )


async def test_a_new_hash_is_argon2id_with_buns_cost_and_verifies() -> None:
    hashed = await hash_password("a fresh password")
    assert hashed.startswith("$argon2id$v=19$m=65536,t=2,p=1$")
    assert await verify_password("a fresh password", hashed)
    assert not await verify_password("a fresh password!", hashed)


@pytest.mark.parametrize(
    "garbage",
    ["", "not a hash", "$2b$10$short", "$argon2id$v=19$broken", "$scrypt$x"],
)
async def test_a_malformed_stored_hash_is_a_mismatch_not_an_error(garbage: str) -> None:
    assert not await verify_password("anything", garbage)


def test_bcrypt_prefixes_are_recognised_for_the_rehash() -> None:
    assert is_bcrypt_hash("$2a$10$x")
    assert is_bcrypt_hash("$2b$10$x")
    assert is_bcrypt_hash("$2y$10$x")
    assert not is_bcrypt_hash("$argon2id$v=19$x")
