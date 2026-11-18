"""Set the dashboard login password.

Prompts for the password with hidden input, hashes it, and writes
AUTH_PASSWORD_HASH into backend/.env. The plaintext is never stored, never
echoed, and never enters shell history.

Usage (from the backend/ directory):
    .venv\\Scripts\\python.exe set_password.py
"""

import getpass
import re
import sys
from pathlib import Path

from app.core.security import hash_password

ENV_PATH = Path(__file__).parent / ".env"
MIN_LENGTH = 8


def _prompt_password() -> str:
    for _ in range(3):
        pw = getpass.getpass("New password: ")
        if len(pw) < MIN_LENGTH:
            print(f"  Too short — minimum {MIN_LENGTH} characters.\n")
            continue
        if pw != getpass.getpass("Confirm password: "):
            print("  Passwords did not match.\n")
            continue
        return pw
    print("Giving up after 3 attempts. Nothing was changed.")
    sys.exit(1)


def _set_key(lines: list[str], key: str, value: str) -> list[str]:
    """Replace the line defining `key`, or append it if absent."""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = f"{key}={value}"
            return lines
    lines.append(f"{key}={value}")
    return lines


def main() -> None:
    if not ENV_PATH.exists():
        print(f"ERROR: {ENV_PATH} not found. Copy .env.example to .env first.")
        sys.exit(1)

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()

    current_user = next(
        (l.split("=", 1)[1].strip() for l in lines if l.startswith("AUTH_USERNAME=")),
        "rpm_user",
    )
    username = input(f"Username [{current_user}]: ").strip() or current_user

    password = _prompt_password()

    lines = _set_key(lines, "AUTH_USERNAME", username)
    lines = _set_key(lines, "AUTH_PASSWORD_HASH", hash_password(password))

    # A leftover plaintext AUTH_PASSWORD would be ignored by the app (the hash
    # wins), but leaving it on disk defeats the point — comment it out.
    lines = [
        f"# {l}  # superseded by AUTH_PASSWORD_HASH"
        if re.match(r"^\s*AUTH_PASSWORD\s*=", l)
        else l
        for l in lines
    ]

    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\nUpdated {ENV_PATH}")
    print(f"  AUTH_USERNAME      = {username}")
    print("  AUTH_PASSWORD_HASH = pbkdf2_sha256$… (written)")
    print("\nRestart the backend for the change to take effect.")
    print("Existing JWTs stay valid until they expire (JWT_EXPIRE_HOURS).")


if __name__ == "__main__":
    main()
