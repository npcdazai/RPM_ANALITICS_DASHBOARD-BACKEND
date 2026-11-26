"""Set-password / reset-password link issuing and redemption, shared by the
public auth routes and the admin routes."""
from __future__ import annotations

from fastapi import HTTPException

from app.auth import errors, mailer, tokens
from app.auth import repo as auth_repo
from app.core import auth_cache
from app.core.config import RESET_PASSWORD_TOKEN_TTL_MINUTES, SET_PASSWORD_TOKEN_TTL_HOURS
from app.core.password_policy import validate_password

SET_PATH = "/auth/create-password"
RESET_PATH = "/auth/reset-password"


def check_password(password: str, username: str | None) -> None:
    """Password policy -> 422 WEAK_PASSWORD with the policy's message."""
    try:
        validate_password(password, username=username)
    except HTTPException as e:
        raise errors.unprocessable(str(e.detail), "WEAK_PASSWORD") from None


def _link_token(user: dict, token_type: str, ttl_seconds: int) -> str:
    return tokens.sign_token({"sub": user["username"], "uid": user["id"], "tv": user["token_version"]},
                             ttl_seconds, token_type)


def issue_set_password(user: dict) -> tuple[str, bool]:
    """(link, emailed). The link works once: using it bumps token_version."""
    url = mailer.link(SET_PATH, _link_token(user, tokens.SET_PASSWORD, SET_PASSWORD_TOKEN_TTL_HOURS * 3600))
    sent = bool(user.get("email")) and mailer.send_set_password(
        user["email"], user.get("name"), url, SET_PASSWORD_TOKEN_TTL_HOURS)
    return url, sent


def issue_reset_password(user: dict) -> tuple[str, bool]:
    url = mailer.link(RESET_PATH, _link_token(user, tokens.RESET_PASSWORD,
                                              RESET_PASSWORD_TOKEN_TTL_MINUTES * 60))
    sent = bool(user.get("email")) and mailer.send_reset_password(
        user["email"], user.get("name"), url, RESET_PASSWORD_TOKEN_TTL_MINUTES)
    return url, sent


def _full_user(user_id: int) -> dict | None:
    return auth_repo.load_user("u.id = %(id)s", {"id": user_id})


def redeem(token: str, token_type: str, new_password: str) -> dict:
    """Validate a set/reset link token, apply the new password, return the user.

    403 INVALID_OR_EXPIRED_TOKEN for a bad, expired, already-used or
    superseded link; 403 ACCOUNT_INACTIVE for a deactivated account."""
    claims = tokens.verify_token(token, token_type)
    user = _full_user(int(claims["uid"])) if claims and claims.get("uid") is not None else None
    if not user or int(claims.get("tv", -1)) != int(user["token_version"]):
        raise errors.forbidden("This link is invalid, expired or already used", errors.INVALID_OR_EXPIRED_TOKEN)
    if user["status"] != "Active":
        raise errors.forbidden("This account is inactive", errors.ACCOUNT_INACTIVE)
    check_password(new_password, user["username"])
    from app.auth.password import hash_password
    auth_repo.set_password(user["id"], hash_password(new_password))
    auth_cache.invalidate_user(user["username"])
    return user
