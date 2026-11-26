"""Server-side password policy (Track 1 Phase A2).

Single source of truth for what counts as an acceptable password. The
frontend mirrors these rules for instant feedback, but the SERVER is the
only side that decides — never trust the client's "valid" call.

Rules (chosen to be strict enough to block obvious weakness without being
so strict users write passwords on a sticky note):
    - 10 to 72 characters (bcrypt reads at most 72 bytes; longer is refused, not truncated)
    - must include at least one lowercase letter
    - must include at least one uppercase letter
    - must include at least one digit
    - must include at least one symbol (anything non-alphanumeric)
    - no whitespace at either end
    - must not be in a short "obviously bad" list

Public API:
    validate_password(pw, *, username=None) -> None | raises HTTPException(400)
    describe_policy() -> dict (shown to the client so the UI can list rules)
"""
from __future__ import annotations

from fastapi import HTTPException, status


MIN_LENGTH = 10
MAX_LENGTH = 72

# Deliberately short — this is a last-ditch block on the most common
# passwords, not a comprehensive dictionary. Longer lists belong in a
# proper breached-password service.
_OBVIOUSLY_BAD = {
    "password",
    "password1",
    "password123",
    "quickmoney",
    "qwerty",
    "qwerty123",
    "admin",
    "admin123",
    "letmein",
    "welcome",
    "welcome1",
    "12345678",
    "123456789",
    "1234567890",
    "iloveyou",
    "changeme",
}


def _issues(pw: str, *, username: str | None) -> list[str]:
    issues: list[str] = []
    if not pw:
        return ["password is required"]
    if len(pw) < MIN_LENGTH:
        issues.append(f"must be at least {MIN_LENGTH} characters")
    if len(pw) > MAX_LENGTH or len(pw.encode("utf-8")) > MAX_LENGTH:
        issues.append(f"must be no more than {MAX_LENGTH} characters (bytes)")
    if pw != pw.strip():
        issues.append("must not start or end with whitespace")
    if not any(c.islower() for c in pw):
        issues.append("must include a lowercase letter")
    if not any(c.isupper() for c in pw):
        issues.append("must include an uppercase letter")
    if not any(c.isdigit() for c in pw):
        issues.append("must include a digit")
    if not any(not c.isalnum() for c in pw):
        issues.append("must include a symbol")
    if pw.lower() in _OBVIOUSLY_BAD:
        issues.append("is too common — pick something less guessable")
    if username and username.lower() and username.lower() in pw.lower():
        issues.append("must not contain the username")
    return issues


def validate_password(pw: str, *, username: str | None = None) -> None:
    """Raise HTTPException(400) with a readable message if `pw` violates
    the policy. Returns silently on pass.
    """
    issues = _issues(pw, username=username)
    if not issues:
        return
    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        "Password does not meet the policy: " + "; ".join(issues),
    )


def describe_policy() -> dict:
    """Public, static description so the login/profile UI can render rules."""
    return {
        "min_length": MIN_LENGTH,
        "max_length": MAX_LENGTH,
        "requires": [
            "lowercase letter",
            "uppercase letter",
            "digit",
            "symbol",
        ],
        "forbids_common": True,
        "forbids_username": True,
    }
