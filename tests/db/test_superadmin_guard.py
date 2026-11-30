"""Last-superadmin guard under concurrency. LOCAL DISPOSABLE DB ONLY.

Two active superadmins A and B. Request 1 disables A and holds its
transaction open; request 2 (the real repo code, on the app's write pool)
disables B at the same time. Without a lock both would pass a
read-then-write check and leave zero superadmins. With the guarded write,
request 2 waits for request 1's lock, re-checks after it commits, and
refuses (0 rows).
"""
import threading
import time

import pytest

from tests.conftest import TEST_DB_ENABLED

pytestmark = pytest.mark.skipif(not TEST_DB_ENABLED, reason="QM_TEST_PG_PORT not set")


@pytest.fixture()
def two_superadmins(fixture_db):
    from tests.db.conftest import _MIGRATIONS, _connect
    conn = _connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('qcm.app_users') IS NOT NULL")
        if not cur.fetchone()[0]:
            for m in ("001_create_app_users.sql", "005_add_token_version.sql"):
                cur.execute((_MIGRATIONS / m).read_text(encoding="utf-8"))
        # Park any other active superadmins so A and B are the only two.
        cur.execute("UPDATE qcm.app_users SET disabled_at = now() "
                    "WHERE role = 'superadmin' AND disabled_at IS NULL RETURNING id")
        parked = [r[0] for r in cur.fetchall()]
        ids = []
        for name in ("guard_a", "guard_b"):
            cur.execute("INSERT INTO qcm.app_users (username, password_hash, role) "
                        "VALUES (%s, 'x', 'superadmin') RETURNING id", (name,))
            ids.append(cur.fetchone()[0])
    yield conn, ids
    with conn.cursor() as cur:
        cur.execute("DELETE FROM qcm.app_users WHERE id = ANY(%s)", (ids,))
        cur.execute("UPDATE qcm.app_users SET disabled_at = NULL WHERE id = ANY(%s)", (parked,))
    conn.close()


def test_concurrent_disables_keep_one_superadmin(two_superadmins):
    from app.repositories import app_users
    conn, (a, b) = two_superadmins

    # Request 1: same statements as app_users._guarded_update, left uncommitted.
    conn.autocommit = False
    with conn.cursor() as cur:
        cur.execute(app_users._SQL_LOCK_ACTIVE_SUPERADMINS)
        cur.execute("UPDATE qcm.app_users SET disabled_at = now() WHERE id = %(id)s AND "
                    + app_users._KEEPS_A_SUPERADMIN, {"id": a})
        assert cur.rowcount == 1

    # Request 2: the real repo call, concurrently.
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("rows", app_users.set_disabled(b, True)))
    t.start()
    time.sleep(1.0)
    assert t.is_alive(), "request 2 should be waiting on request 1's row lock"
    conn.commit()
    t.join(timeout=30)
    assert not t.is_alive()

    assert out["rows"] == 0, "request 2 must refuse: A is gone, B is the last superadmin"
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM qcm.app_users WHERE role = 'superadmin' AND disabled_at IS NULL")
        assert [r[0] for r in cur.fetchall()] == [b]
    conn.commit()
    conn.autocommit = True


def test_guard_allows_when_another_superadmin_remains(two_superadmins):
    from app.repositories import app_users
    conn, (a, b) = two_superadmins
    assert app_users.count_other_active_superadmins(a) == 1
    assert app_users.update_role(a, "admin") == 1          # B remains
    assert app_users.count_other_active_superadmins(b) == 0
    assert app_users.update_role(b, "viewer") == 0         # would leave none
    assert app_users.set_disabled(b, True) == 0
    assert app_users.set_disabled(a, True) == 1            # A is no longer a superadmin
    assert app_users.set_disabled(a, False) == 1
