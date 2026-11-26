"""Database-backed RBAC and account flows.

    modules.py     module catalogue (per-user feature allocation)
    seed.py        PERMISSIONS catalogue + idempotent seed_auth()
    password.py    bcrypt hashing (legacy PBKDF2 hashes still verify)
    tokens.py      JWT sign/verify for session / set_password / reset_password
    repo.py        SQL: users with roles/permissions/modules, roles, sessions
    middleware.py  FastAPI dependencies: auth, check_permission, require_module,
                   plus the activity-log route class
    errors.py      AuthError -> {"detail", "code"} responses
    mailer.py      SMTP sender with a log-the-link dev fallback
    migrate.py     `python -m app.auth.migrate`: SQL migration 015 + seed
"""
