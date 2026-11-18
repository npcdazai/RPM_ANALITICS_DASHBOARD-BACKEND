"""Phase 0 golden-response harness — the safety net for the three-layer refactor.

See docs/architecture/three-layer-refactor.md §4 and scripts/README.md.

Usage, briefly:
  # One-time, before any refactor PR:
  #   1. Start uvicorn with real Redis.
  python -m scripts.golden capture --tag redis-up
  #   2. Restart uvicorn with REDIS_URL=redis://127.0.0.1:1 (dead port).
  python -m scripts.golden capture --tag redis-down

  # During a refactor, before merging:
  python -m scripts.golden verify --tag redis-up
  python -m scripts.golden verify --tag redis-down

`verify` is the gate — it exits non-zero on any drift and prints a unified
diff per route. `capture` overwrites snapshots unconditionally; keep it
behind a human.
"""
from __future__ import annotations

import argparse
import difflib
import os
import sys
import time
from typing import Any

import requests

from scripts import _routes
from scripts._harness import (
    SNAPSHOT_ROOT,
    Capture,
    canonical_json,
    capture_payload,
    comparable,
    eprint,
    hit,
    human_duration,
    load_local_config,
    login,
    read_snapshot,
    route_slug,
    snapshot_path,
    write_snapshot,
)


# ── route-table expansion ────────────────────────────────────────────────────
def expand(route: dict[str, Any], local_cfg: dict[str, Any]) -> list[tuple[str, dict]]:
    """Expand one route-table entry into (concrete_path, query_dict) pairs."""
    path = route["path"]

    # Fill in parameterized paths from .golden.local.json
    if "param" in route:
        name = route["param"]
        val = local_cfg.get(name)
        if not val:
            eprint(f"skip  {path}  (no {name!r} in .golden.local.json)")
            return []
        path = path.replace("{" + name + "}", str(val))

    variants = route["variants"] or [{}]
    return [(path, dict(v)) for v in variants]


# ── capture ──────────────────────────────────────────────────────────────────
def cmd_capture(args: argparse.Namespace) -> int:
    session = _authed_session(args)
    local_cfg = load_local_config()

    tag_dir = SNAPSHOT_ROOT / args.tag
    tag_dir.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    done = 0
    skipped = 0
    for route in _routes.ROUTES:
        pairs = expand(route, local_cfg)
        if not pairs:
            skipped += 1
            continue
        for path, qs in pairs:
            slug = route_slug(path, qs)
            allow = route.get("allow_status", (200,))
            try:
                cap = hit(
                    session, args.base_url, path, qs,
                    tier=route["tier"],
                    cacheable=route["cacheable"],
                    allow_status=allow,
                )
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001 — surface, don't crash
                eprint(f"ERR   {slug}: {exc}")
                skipped += 1
                continue
            p = write_snapshot(args.tag, slug, cap, volatile=route.get("volatile", []))
            print(f"ok    {slug}  -> {p.relative_to(SNAPSHOT_ROOT.parent)}")
            done += 1

    dur = human_duration(time.monotonic() - started)
    print(f"\n{done} snapshots written to {tag_dir}, {skipped} skipped, {dur}")
    return 0


# ── verify ───────────────────────────────────────────────────────────────────
def cmd_verify(args: argparse.Namespace) -> int:
    session = _authed_session(args)
    local_cfg = load_local_config()

    started = time.monotonic()
    passed: list[str] = []
    failures: list[str] = []
    missing: list[str] = []

    for route in _routes.ROUTES:
        pairs = expand(route, local_cfg)
        for path, qs in pairs:
            slug = route_slug(path, qs)
            prev = read_snapshot(args.tag, slug)
            if prev is None:
                missing.append(slug)
                continue
            allow = route.get("allow_status", (200,))
            try:
                cap = hit(
                    session, args.base_url, path, qs,
                    tier=route["tier"],
                    cacheable=route["cacheable"],
                    allow_status=allow,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{slug}: fetch error {exc}")
                continue
            cap.volatile = route.get("volatile", [])

            now_body = canonical_json(comparable(cap))
            prev_body = canonical_json(prev.get("comparable"))
            now_hdr = {"status": cap.status, "content_type": cap.content_type}
            prev_hdr = {"status": prev.get("status"),
                        "content_type": prev.get("content_type")}

            if now_hdr != prev_hdr:
                failures.append(
                    f"{slug}: header mismatch\n  was {prev_hdr}\n  now {now_hdr}"
                )
                continue
            if now_body != prev_body:
                diff = "\n".join(difflib.unified_diff(
                    prev_body.splitlines(),
                    now_body.splitlines(),
                    fromfile=f"{slug} (snapshot)",
                    tofile=f"{slug} (now)",
                    n=3,
                    lineterm="",
                ))
                failures.append(f"{slug}: body differs\n{diff}")
                continue

            passed.append(slug)

    dur = human_duration(time.monotonic() - started)
    print(f"\nverify @ {args.tag}: {len(passed)} ok, {len(failures)} drift, "
          f"{len(missing)} missing, {dur}\n")
    if missing:
        eprint("missing snapshots — run `capture --tag {}` first:".format(args.tag))
        for s in missing:
            eprint(f"  - {s}")
    for f in failures:
        print(f, file=sys.stderr)
        print("", file=sys.stderr)
    return 0 if not failures and not missing else 1


# ── shared helpers ───────────────────────────────────────────────────────────
def _authed_session(args: argparse.Namespace) -> requests.Session:
    username = args.username or os.getenv("AUTH_USERNAME")
    password = args.password or os.getenv("AUTH_PASSWORD")
    if not username or not password:
        raise SystemExit(
            "need AUTH_USERNAME / AUTH_PASSWORD in env, or --username / --password"
        )
    tok = login(args.base_url, username, password)
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="golden",
                                description="Phase 0 golden-response harness")
    p.add_argument("--base-url", default=os.getenv("GOLDEN_BASE_URL",
                                                   "http://127.0.0.1:8001"))
    p.add_argument("--username", default=None)
    p.add_argument("--password", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    cap = sub.add_parser("capture", help="snapshot every route in the table")
    cap.add_argument("--tag", required=True,
                     help='separator for snapshot sets, e.g. "redis-up"')
    cap.set_defaults(func=cmd_capture)

    ver = sub.add_parser("verify", help="re-run and diff against the snapshots")
    ver.add_argument("--tag", required=True)
    ver.set_defaults(func=cmd_verify)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
