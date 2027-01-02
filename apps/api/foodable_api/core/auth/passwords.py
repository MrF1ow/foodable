"""Password hashes: verify what ``Bun.password`` wrote, hash new ones as argon2id.

Stored hashes are PHC strings. The Bun server wrote argon2id with its defaults
(m=65536, t=2, p=1, 32-byte salt and hash) and accepted bcrypt (``$2a$``, ``$2b$``,
``$2y$``), so both verify here, and a new hash is argon2id with the same cost.

bcrypt reads at most 72 bytes. Bun pre-hashes a longer password with SHA-512 and
feeds bcrypt the raw 64-byte digest; Python's bcrypt raises on input over 72 bytes, so
the same rule is applied before verifying, or a long password would never match
and the dummy-hash check of an unknown email would become a 500.

Both algorithms are slow on purpose, so the work runs off the event loop.
"""

import asyncio
import hashlib
import logging

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

logger = logging.getLogger("foodable.auth")

BCRYPT_MAX_BYTES = 72
_BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")

_ARGON2 = PasswordHasher(
    time_cost=2, memory_cost=65536, parallelism=1, hash_len=32, salt_len=32
)

# Sign-in verifies an unknown email against this fixed hash, so how long a refusal
# takes does not say whether the email has an account. It has the same algorithm
# and cost as ``_ARGON2``'s hashes (the hash of a random, discarded password), so
# it costs as much to verify as a real account's.
DUMMY_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=2,p=1$FN80sAOX7zwtNzq3sxM7TFBng4T5JM/Cx3pSioLjJDM$LfsE2Cl9KRmNHZ67tdMVhDh/LgbsZ033VTcZUO0xxxc"  # noqa: S105 - verifies nothing


def is_bcrypt_hash(stored: str) -> bool:
    return stored.startswith(_BCRYPT_PREFIXES)


def _bcrypt_input(password: str) -> bytes:
    raw = password.encode("utf-8")
    if len(raw) > BCRYPT_MAX_BYTES:
        return hashlib.sha512(raw).digest()
    return raw


def _verify(password: str, stored: str) -> bool:
    if is_bcrypt_hash(stored):
        try:
            return bcrypt.checkpw(_bcrypt_input(password), stored.encode("ascii"))
        except ValueError, UnicodeEncodeError:
            return False
    if stored.startswith("$argon2"):
        try:
            return _ARGON2.verify(stored, password)
        except VerifyMismatchError, VerificationError, InvalidHashError:
            return False
        except UnicodeEncodeError:
            return False  # a lone surrogate: no stored password holds one
    return False


async def verify_password(password: str, stored: str) -> bool:
    """Whether ``password`` matches ``stored``; a malformed hash is a mismatch."""
    return await asyncio.to_thread(_verify, password, stored)


async def hash_password(password: str) -> str:
    """A new argon2id PHC string with Bun's default cost."""
    return await asyncio.to_thread(_ARGON2.hash, password)
