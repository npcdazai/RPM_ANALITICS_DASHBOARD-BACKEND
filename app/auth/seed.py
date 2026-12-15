"""Permission catalogue + idempotent seed. Runs on every migration
(`python -m app.auth.migrate`).

seed_auth():
  1. Upsert every PERMISSIONS row (ON CONFLICT DO NOTHING; only a missing
     description is filled in, never a label or category an admin edited).
  2. Upsert the "Admin" role and grant it every permission in qcm.permissions.
  3. If qcm.app_users is empty, create the bootstrap admin from
     BOOTSTRAP_ADMIN_EMAIL / _NAME / _PASSWORD (password_set = TRUE, Admin
     role, every module).
  4. Always re-ensure the bootstrap admin (when it exists) holds Admin and
     every module.
  5. Delete user_modules rows whose key is no longer in the catalogue.
"""
from __future__ import annotations

import logging

from app.auth.modules import MODULE_KEYS
from app.auth.password import hash_password
from app.auth.repo import ADMIN_ROLE
from app.core.config import BOOTSTRAP_ADMIN_EMAIL, BOOTSTRAP_ADMIN_NAME, BOOTSTRAP_ADMIN_PASSWORD
from app.core.database import run_write_tx

logger = logging.getLogger("rpm.auth.seed")

# (slug, name, category, description)
PERMISSIONS: list[tuple[str, str, str, str]] = [
    # ── Administration ──────────────────────────────────────────────────────
    ("users.create", "Create users", "Administration", "Invite a user (emails a set-password link)"),
    ("users.view", "View users", "Administration", "List and open user accounts"),
    ("users.update", "Update users", "Administration",
     "Edit, activate/deactivate, force-logout, reset password, assign roles and modules"),
    ("users.delete", "Delete users", "Administration", "Reserved: accounts are deactivated, not deleted"),
    ("roles.create", "Create roles", "Administration", "Create a role with a permission set"),
    ("roles.view", "View roles", "Administration", "List roles and their permissions"),
    ("roles.update", "Update roles", "Administration", "Rename a role or change its permissions"),
    ("roles.delete", "Delete roles", "Administration", "Delete a role that no user holds"),
    ("permissions.view", "View permissions", "Administration", "List the permission catalogue"),
    ("permissions.manage", "Manage permissions", "Administration", "Create, edit and delete custom permissions"),
    ("audit.view", "View audit log", "Administration", "Read the security audit log"),
    # ── Dashboard pages (domain permissions; module in app/auth/modules.py) ──
    ("dash.overview", "Overview Dashboard", "Overview", "Home dashboard"),
    ("dash.executive_overview", "Executive Overview", "Business", "Executive overview page"),
    ("dash.target", "Target vs Actual", "Intel · Business", "Target vs Actual performance"),
    ("dash.daily", "Daily · DoD / WoW", "Intel · Business", "Daily comparison page"),
    ("dash.monthly", "Monthly · MoM", "Intel · Business", "Monthly comparison page"),
    ("dash.quarterly", "Quarterly · QoQ", "Intel · Business", "Quarterly comparison page"),
    ("dash.yearly", "Yearly · YoY", "Intel · Business", "Yearly comparison page"),
    ("dash.campaigns", "WhatsApp campaigns", "Intel · Sources & lenders", "Campaign performance"),
    ("dash.channels", "Channel performance", "Intel · Sources & lenders", "Channel performance"),
    ("dash.lender", "Lender", "Intel · Sources & lenders", "Lender page"),
    ("dash.matrix", "Channel × lender", "Intel · Sources & lenders", "Channel x lender matrix"),
    ("dash.limits", "Lender limits", "Intel · Sources & lenders", "Lender limits"),
    ("dash.dayfunnel", "Daily funnel", "Intel · Journey", "Daily funnel"),
    ("dash.funnel_tat", "Funnel & turnaround", "Intel · Journey", "Funnel & turnaround"),
    ("dash.af", "AF & attribution", "Intel · Journey", "AF & attribution"),
    ("dash.segments", "Customer segments", "Intel · Journey", "Customer segments"),
    ("dash.repeat", "Repeated customer", "Intel · Journey", "Repeat customers"),
    ("dash.infunnel", "In-funnel now", "Intel · Journey", "Who is in the funnel right now (AF not paid / AF paid, not disbursed)"),
    ("dash.collections", "Servicing & collections", "Intel · Collections", "Servicing & collections"),
    ("dash.servicing_collections", "Servicing & collections", "Collections", "Servicing & collections (legacy key)"),
    ("dash.npa", "NPA", "Intel · Collections", "NPA"),
    ("dash.alloc", "Collection allocation", "Intel · Collections", "Collection allocation"),
    ("dash.collections_mis", "Collections MIS", "Intel · Collections", "Collections MIS (dues, collections, overdue, NPA as of any date)"),
    ("dash.economics", "Revenue & expenses", "Intel · Money", "Revenue & expenses"),
    ("dash.forecast", "Forecast & planning", "Intel · Money", "Forecast & planning"),
    ("dash.leads", "Lead explorer", "Intel · Records", "Lead explorer"),
    ("dash.standards", "Standards", "Intel · Records", "Standards"),
    ("dash.api", "API monitoring", "Intel · Records", "API monitoring"),
    ("dash.rules", "Commercial rules", "Intel · Records", "Commercial rules"),
    ("dash.funnel", "Conversion Funnel", "Analytics", "Conversion funnel"),
    ("dash.campaign", "Campaign", "Analytics", "Campaign"),
    ("dash.utm", "UTM Sources", "Analytics", "UTM sources"),
    ("dash.dropoff", "Drop-off", "Analytics", "Drop-off"),
    ("dash.credit", "Credit Score", "Analytics", "Credit score"),
    ("dash.bre", "BRE", "Analytics", "BRE"),
    ("dash.signups", "Sign Ups", "Metrics", "Sign-ups"),
    ("dash.kyc", "Profile Analytics", "Metrics", "Profile analytics"),
    ("dash.fees", "Fee Collection", "Metrics", "Fee collection"),
    ("dash.disbursements", "Disbursements", "Metrics", "Disbursements"),
    ("dash.rejections", "Rejection Analysis", "Metrics", "Rejection analysis"),
    ("dash.repayments", "Repayments", "Metrics", "Repayments"),
    # ── Sensitive data / configuration writes ───────────────────────────────
    ("dash.leads.pii", "Lead explorer: unmasked phone & name", "Intel · Write", "See unmasked PII"),
    ("dash.rules.edit", "Edit commercial rules", "Intel · Write", "Edit commercial rules"),
    ("dash.targets.edit", "Edit / upload targets", "Intel · Write", "Edit or upload targets"),
    ("dash.alloc.edit", "Upload collection allocations", "Intel · Write", "Upload allocations"),
    ("dash.collections_mis.edit", "Collections MIS: enter NPA already paid", "Intel · Write", "Enter NPA already paid to lenders"),
    ("dash.expenses.edit", "Add / delete expenses", "Intel · Write", "Add or delete expenses"),
    ("dash.limits.edit", "Edit lender limits", "Intel · Write", "Edit lender limits"),
    ("dash.standards.edit", "Edit standards", "Intel · Write", "Edit standards"),
]

PERMISSION_SLUGS: frozenset[str] = frozenset(p[0] for p in PERMISSIONS)


def _seed(cur) -> dict:
    report = {"permissions_added": 0, "admin_grants_added": 0, "bootstrap_created": False,
              "modules_pruned": 0}

    # 1. permissions
    for order, (slug, name, category, description) in enumerate(PERMISSIONS, start=1):
        cur.execute("""INSERT INTO qcm.permissions (key, label, category, sort_order, description)
                       VALUES (%(k)s, %(l)s, %(c)s, %(o)s, %(d)s)
                       ON CONFLICT (key) DO NOTHING""",
                    {"k": slug, "l": name, "c": category, "d": description,
                     # admin permissions sort after the pages in the matrix
                     "o": order * 10 if slug.startswith("dash.") else 900 + order})
        report["permissions_added"] += cur.rowcount
        cur.execute("UPDATE qcm.permissions SET description = %(d)s WHERE key = %(k)s AND description IS NULL",
                    {"k": slug, "d": description})

    # 2. Admin role with every permission
    cur.execute("""INSERT INTO qcm.groups (name, description, is_system, created_by)
                   SELECT %(n)s, 'Full access: every permission, including user and role administration',
                          TRUE, 'seed'
                   WHERE NOT EXISTS (SELECT 1 FROM qcm.groups WHERE lower(name) = lower(%(n)s))""",
                {"n": ADMIN_ROLE})
    cur.execute("SELECT id FROM qcm.groups WHERE lower(name) = lower(%(n)s)", {"n": ADMIN_ROLE})
    admin_id = cur.fetchone()[0]
    cur.execute("""INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
                   SELECT %(g)s, p.key, 'seed' FROM qcm.permissions p
                   ON CONFLICT DO NOTHING""", {"g": admin_id})
    report["admin_grants_added"] = cur.rowcount

    # 3. bootstrap admin when there are no users at all
    cur.execute("SELECT EXISTS (SELECT 1 FROM qcm.app_users)")
    if not cur.fetchone()[0]:
        if BOOTSTRAP_ADMIN_EMAIL and BOOTSTRAP_ADMIN_PASSWORD:
            cur.execute("""INSERT INTO qcm.app_users (username, email, name, password_hash, password_set,
                                                      role, created_by)
                           VALUES (lower(%(e)s), lower(%(e)s), %(n)s, %(h)s, TRUE, 'superadmin', 'seed')""",
                        {"e": BOOTSTRAP_ADMIN_EMAIL, "n": BOOTSTRAP_ADMIN_NAME or None,
                         "h": hash_password(BOOTSTRAP_ADMIN_PASSWORD)})
            report["bootstrap_created"] = True
        else:
            logger.warning("qcm.app_users is empty and BOOTSTRAP_ADMIN_EMAIL / BOOTSTRAP_ADMIN_PASSWORD "
                           "are not set: nobody can sign in until a user is created.")

    # 4. bootstrap admin keeps Admin + every module
    if BOOTSTRAP_ADMIN_EMAIL:
        cur.execute("""SELECT id FROM qcm.app_users
                       WHERE lower(email) = lower(%(e)s) OR lower(username) = lower(%(e)s)
                       ORDER BY id LIMIT 1""", {"e": BOOTSTRAP_ADMIN_EMAIL})
        row = cur.fetchone()
        if row:
            uid = row[0]
            cur.execute("""INSERT INTO qcm.user_roles (user_id, role_id, assigned_by)
                           VALUES (%(u)s, %(g)s, 'seed') ON CONFLICT DO NOTHING""", {"u": uid, "g": admin_id})
            for key in MODULE_KEYS:
                cur.execute("""INSERT INTO qcm.user_modules (user_id, module_key) VALUES (%(u)s, %(k)s)
                               ON CONFLICT DO NOTHING""", {"u": uid, "k": key})
            cur.execute("""UPDATE qcm.app_users SET group_id = COALESCE(group_id, %(g)s) WHERE id = %(u)s""",
                        {"u": uid, "g": admin_id})

    # 5. prune modules that left the catalogue
    cur.execute("DELETE FROM qcm.user_modules WHERE NOT (module_key = ANY(%(k)s))", {"k": list(MODULE_KEYS)})
    report["modules_pruned"] = cur.rowcount
    return report


def seed_auth() -> dict:
    """Run the whole seed in one transaction. Returns a small report."""
    report = run_write_tx(_seed)
    try:
        from app.core import auth_cache
        auth_cache.invalidate_all()
    except Exception:  # noqa: BLE001 - cache is best-effort here
        pass
    logger.info("seed_auth: %s", report)
    return report
