"""JWT helpers. (Named tokens.py, not jwt.py, so it never shadows PyJWT.)

Every token carries a `type` claim:
    session         normal API access; must also exist in qcm.tokens
    set_password    emailed to a newly created user
    reset_password  emailed by forgot-password or an admin reset
A token of one type is never accepted where another is expected.

Set and reset tokens carry the user's `tv` (token_version). Using one bumps
token_version, so each link works once, and a password change voids any
older link.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import secrets

import jwt

from app.core.config import JWT_ALGORITHM, JWT_SECRET

SESSION = "session"
SET_PASSWORD = "set_password"
RESET_PASSWORD = "reset_password"
TOKEN_TYPES = (SESSION, SET_PASSWORD, RESET_PASSWORD)


def expiry_date(expires_in_seconds: int) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(expires_in_seconds))


def sign_token(payload: dict, expires_in_seconds: int, token_type: str = SESSION) -> str:
    if token_type not in TOKEN_TYPES:
        raise ValueError(f"unknown token type {token_type!r}")
    now = dt.datetime.now(dt.timezone.utc)
    claims = {**payload, "type": token_type, "iat": now, "exp": expiry_date(expires_in_seconds),
              "jti": secrets.token_urlsafe(12)}
    return jwt.encode(claims, JWT_SECRET, algorithm=JWT_ALGORITHM)


def verify_token(token: str | None, expected_type: str | None = SESSION) -> dict | None:
    """Claims of a correctly signed, unexpired token of `expected_type`, else None."""
    if not token:
        return None
    try:
        claims = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    if expected_type is not None and claims.get("type") != expected_type:
        return None
    return claims


def token_hash(token: str) -> str:
    """What qcm.tokens stores: sha256 hex of the JWT."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
