"""Every permission key an intel route requires is created by a migration —
otherwise the page is invisible for everyone (no group can be granted it).
Static: parses the router sources and the migration SQL; no database."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _migration_keys() -> set[str]:
    keys = set()
    for p in (ROOT / "migrations").glob("0*.sql"):
        if p.name.endswith(".rollback.sql"):
            continue
        keys |= set(re.findall(r"\('(dash\.[a-z_.]+)'", p.read_text(encoding="utf-8")))
    return keys


def _route_keys() -> dict[str, set[str]]:
    out = {}
    for p in (ROOT / "app" / "routers").glob("intel_*.py"):
        src = p.read_text(encoding="utf-8")
        found = set(re.findall(r"require_permission\(\s*[\"'](dash\.[a-z_.]+)[\"']", src))
        found |= set(re.findall(r"has_permission\(\s*[\"'](dash\.[a-z_.]+)[\"']", src))
        out[p.name] = found
    return out


def test_every_intel_permission_exists_in_a_migration():
    known = _migration_keys()
    missing = {f: sorted(k - known) for f, k in _route_keys().items() if k - known}
    assert not missing, f"permission keys with no migration row: {missing}"


def test_export_permission_map_matches_migrations():
    from app.routers import intel_exports
    known = _migration_keys()
    assert set(intel_exports._PERMISSION.values()) <= known
