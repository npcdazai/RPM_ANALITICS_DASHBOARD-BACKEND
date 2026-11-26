"""Password hashing: bcrypt for new hashes, PBKDF2 kept for verification.

Hashes written before migration 015 are PBKDF2-HMAC-SHA256
(`pbkdf2_sha256$<iter>$<salt>$<hash>`). They keep verifying, and login
re-hashes them to bcrypt (`needs_rehash`). bcrypt only reads the first 72
bytes, so longer passwords are refused by the password policy rather than
silently truncated.
"""
from __future__ import annotations

import hashlib
import hmac

import bcrypt

BCRYPT_ROUNDS = 12
BCRYPT_MAX_BYTES = 72


def hash_password(password: str) -> str:
    raw = (password or "").encode("utf-8")
    if len(raw) > BCRYPT_MAX_BYTES:
        raise ValueError(f"password longer than {BCRYPT_MAX_BYTES} bytes")
    return bcrypt.hashpw(raw, bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


def _verify_pbkdf2(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, AttributeError):
        return False


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check against a bcrypt or legacy PBKDF2 hash. False on a
    missing or malformed hash (an invited user with no password yet)."""
    if not stored or password is None:
        return False
    if stored.startswith("$2"):
        raw = password.encode("utf-8")
        if len(raw) > BCRYPT_MAX_BYTES:
            return False
        try:
            return bcrypt.checkpw(raw, stored.encode("ascii"))
        except ValueError:
            return False
    return _verify_pbkdf2(password, stored)


def needs_rehash(stored: str | None, password: str) -> bool:
    """True for a legacy PBKDF2 hash whose password bcrypt can hold."""
    return bool(stored) and not stored.startswith("$2") \
        and len(password.encode("utf-8")) <= BCRYPT_MAX_BYTES
