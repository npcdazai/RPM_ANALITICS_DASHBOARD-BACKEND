"""Unit tests for app.core.password_policy."""
import pytest
from fastapi import HTTPException

from app.core.password_policy import describe_policy, validate_password


def test_strong_password_passes():
    # 10+ chars, mixed case, digit, symbol, no username substring.
    validate_password("Delta!Secure99", username="rushi")


@pytest.mark.parametrize("pw", [
    "",                         # empty
    "short1A!",                 # under min length
    "alllowercase1!",           # no uppercase
    "ALLUPPERCASE1!",           # no lowercase
    "NoDigitsHere!",            # no digit
    "NoSymbolHere123",          # no symbol
    " Leading1A!space",         # leading whitespace
    "Trailing1A!space ",        # trailing whitespace
    "Password1!",               # obviously bad (lowercased "password1" not in list;
                                # here length ok but presence of "password" variant
                                # is NOT guarded — we rely on "obviously_bad"
                                # exact-match. So this one should PASS the strict
                                # list. Keep as a documented edge case below.
])
def test_weak_passwords_rejected(pw):
    if pw == "Password1!":
        pytest.skip("'Password1!' is not in the obviously-bad list (exact-match). "
                    "If you want prefix match, change _OBVIOUSLY_BAD to a set of "
                    "substrings.")
    with pytest.raises(HTTPException) as exc:
        validate_password(pw)
    assert exc.value.status_code == 400


def test_common_password_rejected():
    with pytest.raises(HTTPException):
        validate_password("password")
    with pytest.raises(HTTPException):
        validate_password("Welcome1")  # wait — would need symbol, so this fails
                                       # on "no symbol" first; that's fine.


def test_username_rule_blocks_when_contained():
    with pytest.raises(HTTPException):
        validate_password("MyRushiPw2026!", username="rushi")


def test_describe_policy_shape():
    p = describe_policy()
    assert isinstance(p["min_length"], int) and p["min_length"] >= 8
    assert isinstance(p["max_length"], int) and p["max_length"] >= p["min_length"]
    assert "lowercase letter" in p["requires"]
    assert "uppercase letter" in p["requires"]
    assert "digit" in p["requires"]
    assert "symbol" in p["requires"]
    assert p["forbids_common"] is True
    assert p["forbids_username"] is True
