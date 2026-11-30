"""Migration 015 + seed + the RBAC API end to end. LOCAL DISPOSABLE DB ONLY.

Run on its own (it drops and rebuilds the qcm schema of the test database):

    QM_TEST_PG_PORT=55432 QM_TEST_PG_DB=qm_rbac pytest tests/db/test_rbac_015.py

Starts from the pre-015 shape (migrations 001-006, 011) with users like the
live ones, a PBKDF2 superadmin and a viewer, then applies 015 + seed and
drives the HTTP API with TestClient (Redis off: every check hits Postgres).
"""
import time

import pytest

from tests.conftest import TEST_DB_ENABLED

pytestmark = pytest.mark.skipif(not TEST_DB_ENABLED, reason="QM_TEST_PG_PORT not set")

PRE_015 = ("001_create_app_users.sql", "002_create_audit.sql", "003_create_groups_and_permissions.sql",
           "004_remove_applications_permission.sql", "005_add_token_version.sql",
           "006_add_executive_overview_permission.sql", "011_add_intel_page_permissions.sql")
ADMIN_PW = "Legacy!Admin#2026"
VIEWER_PW = "Legacy!Viewer#2026"


def _pbkdf2(pw: str) -> str:
    import hashlib
    import secrets
    salt = secrets.token_bytes(16)
    return f"pbkdf2_sha256$1000${salt.hex()}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, 1000).hex()}"


def _q(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


@pytest.fixture(scope="module")
def env():
    from tests.db.conftest import _MIGRATIONS, _connect
    conn = _connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS qcm CASCADE")
        for m in PRE_015:
            cur.execute((_MIGRATIONS / m).read_text(encoding="utf-8"))
        cur.execute("""INSERT INTO qcm.app_users (username, password_hash, role, group_id)
                       SELECT 'admin', %s, 'superadmin', id FROM qcm.groups WHERE name = 'Operations'""",
                    (_pbkdf2(ADMIN_PW),))
        cur.execute("""INSERT INTO qcm.app_users (username, password_hash, role, group_id)
                       SELECT 'viewer1', %s, 'viewer', id FROM qcm.groups WHERE name = 'Finance'""",
                    (_pbkdf2(VIEWER_PW),))
    conn.autocommit = False

    from app.auth import migrate
    from app.auth.seed import seed_auth
    migrate.apply_sql()
    migrate.apply_sql()                      # idempotent
    seed_auth()
    seed_auth()                              # idempotent

    from fastapi.testclient import TestClient
    from app.main import app
    yield {"conn": conn, "client": TestClient(app)}
    conn.close()


def _login(c, ident, pw):
    return c.post("/api/auth/login", json={"username": ident, "password": pw})


def _h(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_migration_backfill(env):
    conn = env["conn"]
    roles = dict(_q(conn, """SELECT u.username, string_agg(g.name, ',' ORDER BY g.name)
                             FROM qcm.app_users u JOIN qcm.user_roles ur ON ur.user_id = u.id
                             JOIN qcm.groups g ON g.id = ur.role_id GROUP BY 1"""))
    assert roles == {"admin": "Admin,Operations", "viewer1": "Finance"}
    mods = dict(_q(conn, "SELECT u.username, COUNT(*) FROM qcm.user_modules m JOIN qcm.app_users u "
                         "ON u.id = m.user_id GROUP BY 1"))
    assert mods == {"admin": 10, "viewer1": 9}            # viewer: everything but admin
    assert _q(conn, "SELECT COUNT(*) FROM qcm.permissions WHERE id IS NULL")[0][0] == 0
    n_perm = _q(conn, "SELECT COUNT(*) FROM qcm.permissions")[0][0]
    n_admin = _q(conn, """SELECT COUNT(*) FROM qcm.group_permissions gp JOIN qcm.groups g
                          ON g.id = gp.group_id WHERE g.name = 'Admin'""")[0][0]
    assert n_perm == n_admin and n_perm >= 57


def test_login_upgrades_hash_and_one_session_per_user(env):
    c, conn = env["client"], env["conn"]
    r1 = _login(c, "admin", ADMIN_PW)
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert "users.create" in body["permissions"] and "admin" in body["modules"]
    assert {r["name"] for r in body["roles"]} == {"Admin", "Operations"}
    assert _q(conn, "SELECT password_hash LIKE '$2%%' FROM qcm.app_users WHERE username='admin'")[0][0]
    r2 = _login(c, "admin", ADMIN_PW)                       # bcrypt path now
    assert r2.status_code == 200
    old, new = r1.json()["access_token"], r2.json()["access_token"]
    dead = c.get("/api/auth/me", headers=_h(old))
    assert dead.status_code == 403 and dead.json()["code"] == "INVALID_OR_EXPIRED_TOKEN"
    me = c.get("/api/auth/me", headers=_h(new)).json()
    assert me["user"]["username"] == "admin" and "password_hash" not in me["user"]
    env["admin"] = new


def test_bad_credentials(env):
    r = _login(env["client"], "admin", "wrong-password")
    assert r.status_code == 401 and r.json()["code"] == "INVALID_CREDENTIALS"
    assert env["client"].get("/api/auth/me").json()["code"] == "INVALID_OR_EXPIRED_TOKEN"


def test_create_user_set_password_once(env):
    c, adm = env["client"], env["admin"]
    roles = {r["name"]: r["id"] for r in c.get("/api/auth/role/", headers=_h(adm)).json()["roles"]}
    env["roles"] = roles
    r = c.post("/api/auth/admin/create-user", headers=_h(adm),
               json={"email": "Asha@Example.com", "name": "Asha", "roleIds": [roles["Finance"]]})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["email_sent"] is False and "set_password_link" in out
    assert out["user"]["status"] == "Active" and out["user"]["password_set"] is False
    dup = c.post("/api/auth/admin/create-user", headers=_h(adm), json={"email": "asha@example.com"})
    assert dup.status_code == 409 and dup.json()["code"] == "EMAIL_TAKEN"
    assert _login(c, "asha@example.com", "anything-at-all").status_code == 401   # no password yet
    token = out["set_password_link"].split("token=", 1)[1]
    weak = c.post("/api/auth/set-password", json={"token": token, "password": "short"})
    assert weak.status_code == 422 and weak.json()["code"] == "WEAK_PASSWORD"
    ok = c.post("/api/auth/set-password", json={"token": token, "password": "Asha!Strong#Pw2026"})
    assert ok.status_code == 200, ok.text
    again = c.post("/api/auth/set-password", json={"token": token, "password": "Asha!Other#Pw2026"})
    assert again.status_code == 403 and again.json()["code"] == "INVALID_OR_EXPIRED_TOKEN"
    lr = _login(c, "ASHA@example.com", "Asha!Strong#Pw2026")
    assert lr.status_code == 200
    env["asha"] = lr.json()["access_token"]
    env["asha_id"] = out["user"]["id"]


def test_permission_and_module_gates(env):
    c, adm, tok = env["client"], env["admin"], env["asha"]
    r = c.get("/api/auth/admin/users", headers=_h(tok))
    assert r.status_code == 403 and r.json()["code"] == "UNAUTHORIZED"
    assert "dash.fees" in c.get("/api/auth/me", headers=_h(tok)).json()["permissions"]
    # module removed -> page permission no longer effective, backend refuses the page
    r = c.put(f"/api/auth/admin/users/{env['asha_id']}/modules", headers=_h(adm),
              json={"modules": ["overview", "business"]})
    assert r.status_code == 200 and sorted(r.json()["user"]["modules"]) == ["business", "overview"]
    me = c.get("/api/auth/me", headers=_h(tok)).json()
    assert "dash.fees" not in me["permissions"] and "dash.overview" in me["permissions"]
    r = c.get("/api/fees/summary", headers=_h(tok))
    assert r.status_code == 403 and r.json()["code"] == "UNAUTHORIZED"
    bad = c.put(f"/api/auth/admin/users/{env['asha_id']}/modules", headers=_h(adm), json={"modules": ["nope"]})
    assert bad.status_code == 422 and bad.json()["code"] == "UNKNOWN_MODULES"


def test_users_list_search_paging(env):
    c, adm = env["client"], env["admin"]
    r = c.get("/api/auth/admin/users?search=asha&page=1&page_size=10", headers=_h(adm)).json()
    assert len(r["rows"]) == 1 and not r["has_next"] and r["rows"][0]["email"] == "asha@example.com"
    assert "password_hash" not in r["rows"][0]
    all_ = c.get("/api/auth/admin/users?page_size=10&sort=username&dir=asc", headers=_h(adm)).json()
    assert [u["username"] for u in all_["rows"]] == ["admin", "asha@example.com", "viewer1"]
    one = c.get(f"/api/auth/admin/users/{env['asha_id']}", headers=_h(adm)).json()["user"]
    assert one["name"] == "Asha" and one["roles"][0]["name"] == "Finance"


def test_roles_crud(env):
    c, adm = env["client"], env["admin"]
    perms = {p["slug"]: p["id"] for p in c.get("/api/auth/permission/", headers=_h(adm)).json()["permissions"]}
    env["perms"] = perms
    r = c.post("/api/auth/role/create", headers=_h(adm),
               json={"name": "User admins", "description": "manage users",
                     "permissionIds": [perms["users.view"], perms["users.update"], "users.create"]})
    assert r.status_code == 201, r.text
    role = r.json()["role"]
    assert {p["slug"] for p in role["permissions"]} == {"users.view", "users.update", "users.create"}
    dup = c.post("/api/auth/role/create", headers=_h(adm), json={"name": "user ADMINS", "permissionIds": []})
    assert dup.status_code == 409 and dup.json()["code"] == "ROLE_NAME_TAKEN"
    unk = c.post("/api/auth/role/create", headers=_h(adm), json={"name": "X", "permissionIds": [999999]})
    assert unk.status_code == 422 and unk.json()["code"] == "UNKNOWN_PERMISSIONS"
    up = c.put(f"/api/auth/role/update/{role['id']}", headers=_h(adm),
               json={"permissionIds": [perms["users.view"], perms["users.update"]]})
    assert {p["slug"] for p in up.json()["role"]["permissions"]} == {"users.view", "users.update"}
    adm_edit = c.put(f"/api/auth/role/update/{env['roles']['Admin']}", headers=_h(adm), json={"permissionIds": []})
    assert adm_edit.status_code == 409
    env["useradmins"] = role["id"]


def test_assign_and_escalation_guard(env):
    c, adm, tok = env["client"], env["admin"], env["asha"]
    r = c.post("/api/auth/role/assign", headers=_h(adm),
               json={"userId": env["asha_id"], "roleIds": [env["roles"]["Finance"], env["useradmins"]]})
    assert r.status_code == 200
    assert {x["name"] for x in r.json()["user"]["roles"]} == {"Finance", "User admins"}
    # Asha can now update users, but cannot hand out Admin (she lacks its permissions)
    esc = c.post("/api/auth/role/assign", headers=_h(tok),
                 json={"userId": env["asha_id"], "roleIds": [env["roles"]["Admin"]]})
    assert esc.status_code == 403 and esc.json()["code"] == "UNAUTHORIZED"
    in_use = c.delete(f"/api/auth/role/delete/{env['useradmins']}", headers=_h(adm))
    assert in_use.status_code == 409 and in_use.json()["code"] == "ROLE_IN_USE"


def test_last_admin_guard(env):
    c, adm = env["client"], env["admin"]
    me = c.get("/api/auth/me", headers=_h(adm)).json()["user"]
    r = c.post("/api/auth/role/assign", headers=_h(adm),
               json={"userId": me["id"], "roleIds": [env["roles"]["Operations"]]})
    assert r.status_code == 409 and r.json()["code"] == "LAST_ADMIN"
    self_off = c.put(f"/api/auth/admin/users/{me['id']}", headers=_h(adm), json={"status": "Inactive"})
    assert self_off.status_code == 409


def test_deactivate_force_logout_logout(env):
    c, adm = env["client"], env["admin"]
    off = c.put(f"/api/auth/admin/users/{env['asha_id']}", headers=_h(adm), json={"status": "Inactive"})
    assert off.status_code == 200 and off.json()["user"]["status"] == "Inactive"
    assert c.get("/api/auth/me", headers=_h(env["asha"])).status_code == 403
    r = _login(c, "asha@example.com", "Asha!Strong#Pw2026")
    assert r.status_code == 403 and r.json()["code"] == "ACCOUNT_INACTIVE"
    c.put(f"/api/auth/admin/users/{env['asha_id']}", headers=_h(adm), json={"status": "Active"})
    tok = _login(c, "asha@example.com", "Asha!Strong#Pw2026").json()["access_token"]
    assert c.post(f"/api/auth/admin/users/{env['asha_id']}/force-logout", headers=_h(adm)).status_code == 200
    assert c.get("/api/auth/me", headers=_h(tok)).json()["code"] == "INVALID_OR_EXPIRED_TOKEN"
    tok = _login(c, "viewer1", VIEWER_PW).json()["access_token"]
    assert c.post("/api/auth/logout", headers=_h(tok)).status_code == 200
    assert c.get("/api/auth/me", headers=_h(tok)).status_code == 403


def test_forgot_and_reset_password(env, monkeypatch):
    from app.auth import flows
    c = env["client"]
    sent = {}
    monkeypatch.setattr(flows.mailer, "send_reset_password",
                        lambda to, name, url, ttl: sent.update(to=to, url=url) or True)
    generic = c.post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
    real = c.post("/api/auth/forgot-password", json={"email": "asha@example.com"})
    assert generic.json() == real.json() and not ("url" in str(real.json()))
    assert sent["to"] == "asha@example.com"
    token = sent["url"].split("token=", 1)[1]
    r = c.post("/api/auth/reset-password", json={"token": token, "password": "Asha!Reset#Pw2026"})
    assert r.status_code == 200
    assert _login(c, "asha@example.com", "Asha!Strong#Pw2026").status_code == 401
    assert _login(c, "asha@example.com", "Asha!Reset#Pw2026").status_code == 200
    reuse = c.post("/api/auth/reset-password", json={"token": token, "password": "Asha!Again#Pw2026"})
    assert reuse.status_code == 403
    monkeypatch.undo()                                   # real mailer: SMTP is not configured
    adm_reset = c.post(f"/api/auth/admin/users/{env['asha_id']}/reset-password", headers=_h(env["admin"]))
    assert adm_reset.status_code == 200 and "reset_link" in adm_reset.json()   # SMTP off -> link returned


def test_permission_crud(env):
    c, adm = env["client"], env["admin"]
    r = c.post("/api/auth/permission/", headers=_h(adm),
               json={"slug": "reports.export", "name": "Export reports", "description": "x"})
    assert r.status_code == 201, r.text
    pid = r.json()["permission"]["id"]
    roles = c.get("/api/auth/role/", headers=_h(adm)).json()["roles"]
    admin_role = next(x for x in roles if x["name"] == "Admin")
    assert "reports.export" in {p["slug"] for p in admin_role["permissions"]}
    assert c.post("/api/auth/permission/", headers=_h(adm),
                  json={"slug": "Bad Slug", "name": "x"}).json()["code"] == "INVALID_SLUG"
    builtin = env["perms"]["users.view"]
    assert c.delete(f"/api/auth/permission/{builtin}", headers=_h(adm)).json()["code"] == "PERMISSION_IN_CATALOGUE"
    assert c.put(f"/api/auth/permission/{pid}", headers=_h(adm), json={"name": "Export"}).json()["permission"]["name"] == "Export"
    assert c.delete(f"/api/auth/permission/{pid}", headers=_h(adm)).status_code == 200


def test_legacy_admin_endpoints_still_work(env):
    c, adm = env["client"], env["admin"]
    assert c.get("/api/admin/groups", headers=_h(adm)).status_code == 200
    assert c.get("/api/admin/matrix", headers=_h(adm)).status_code == 200
    groups = {g["name"]: g for g in c.get("/api/admin/groups", headers=_h(adm)).json()}
    assert groups["Finance"]["user_count"] == 2                     # viewer1 + asha via user_roles
    assert c.get("/api/admin/groups", headers=_h(env["asha"])).status_code == 403


def test_activity_log_written(env):
    time.sleep(0.5)                                   # fire-and-forget writer
    rows = _q(env["conn"], "SELECT method, path, status_code FROM qcm.activity_logs")
    paths = {r[1] for r in rows}
    assert "/api/auth/login" in paths and "/api/auth/role/create" in paths
    assert all(200 <= r[2] < 300 for r in rows)


def test_bootstrap_admin_when_no_users(env, monkeypatch):
    from app.auth import seed
    conn = env["conn"]
    _q(conn, "DELETE FROM qcm.app_users")
    monkeypatch.setattr(seed, "BOOTSTRAP_ADMIN_EMAIL", "boot@example.com")
    monkeypatch.setattr(seed, "BOOTSTRAP_ADMIN_NAME", "Boot")
    monkeypatch.setattr(seed, "BOOTSTRAP_ADMIN_PASSWORD", "Boot!Strap#Pw2026")
    rep = seed.seed_auth()
    assert rep["bootstrap_created"] is True
    assert seed.seed_auth()["bootstrap_created"] is False      # only when empty
    r = _login(env["client"], "boot@example.com", "Boot!Strap#Pw2026")
    assert r.status_code == 200
    body = r.json()
    assert len(body["modules"]) == 10 and "roles.delete" in body["permissions"]


def test_rollback_then_reapply(env):
    from tests.db.conftest import _MIGRATIONS
    from app.auth import migrate
    conn = env["conn"]
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute((_MIGRATIONS / "015_rbac_roles_modules_sessions.rollback.sql").read_text(encoding="utf-8"))
        cur.execute("SELECT to_regclass('qcm.user_roles'), to_regclass('qcm.tokens')")
        assert cur.fetchone() == (None, None)
    conn.autocommit = False
    migrate.apply_sql()
    assert _q(conn, "SELECT to_regclass('qcm.user_roles') IS NOT NULL")[0][0]
