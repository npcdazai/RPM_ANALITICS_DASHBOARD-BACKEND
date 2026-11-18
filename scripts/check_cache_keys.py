"""Cache-key registry — static audit of every `cached_endpoint(...)` call.

The Redis cache key is a cross-deploy contract (`qm:v:{key}`): a key rename
orphans a warm entry and causes a cold-start latency spike. The POR
(docs/architecture/three-layer-refactor.md §5) deliberately keeps keys
textually in routers rather than centralizing them in a registry; this
script is the review tool instead.

What it does
    * Parses every file in app/routers/ with ast (no execution — safe on
      a machine with no DB creds).
    * Finds every call whose function name is `cached_endpoint`.
    * Extracts the first positional arg as a human-readable key pattern:
        - string literal       -> the string as-is
        - f-string             -> rebuilt with `{name}` placeholders
        - Name (e.g. `key`)    -> resolved to the nearest string / f-string
                                   literal assigned to that name earlier in
                                   the same function
        - anything else        -> "<dynamic>" + the AST dump
    * Prints the registry (file:line  pattern) sorted by pattern.
    * Fails loudly on duplicate patterns.
    * Fails loudly if any router that imports `cached_endpoint` contains
      zero calls (import-but-no-use is a red flag).

Run from the backend root:
    python -m scripts.check_cache_keys

Exits 0 on a clean registry, 1 on any finding.
"""
from __future__ import annotations

import ast
import sys
from collections import defaultdict
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROUTERS_DIR = HERE.parent / "app" / "routers"


def _reconstruct_fstring(node: ast.JoinedStr) -> str:
    """Rebuild an f-string's template, substituting `{name}` for each
    FormattedValue so renames of local variables don't cause false
    duplicate reports.
    """
    out: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            out.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            inner = part.value
            if isinstance(inner, ast.Name):
                out.append("{" + inner.id + "}")
            elif isinstance(inner, ast.BoolOp) and isinstance(inner.op, ast.Or):
                # Common pattern: `{d_from or 'all'}` -> normalize to the lhs.
                left = inner.values[0]
                if isinstance(left, ast.Name):
                    out.append("{" + left.id + "}")
                else:
                    out.append("{<expr>}")
            else:
                out.append("{<expr>}")
        else:
            out.append("{<expr>}")
    return "".join(out)


def _resolve_name(name: str, scope: ast.AST) -> str | None:
    """Walk the function body for the most recent assignment of `name` to a
    string literal or f-string, and return its reconstructed pattern.
    Returns None if we can't resolve it statically.
    """
    found: str | None = None
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    val = node.value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        found = val.value
                    elif isinstance(val, ast.JoinedStr):
                        found = _reconstruct_fstring(val)
    return found


def _extract_key(call: ast.Call, scope: ast.AST) -> str:
    """Return a human-readable pattern for the key arg of a cached_endpoint call."""
    # Positional first; fall back to keyword `key=`.
    arg: ast.AST | None = None
    if call.args:
        arg = call.args[0]
    else:
        for kw in call.keywords:
            if kw.arg == "key":
                arg = kw.value
                break
    if arg is None:
        return "<missing>"
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.JoinedStr):
        return _reconstruct_fstring(arg)
    if isinstance(arg, ast.Name):
        resolved = _resolve_name(arg.id, scope)
        return resolved if resolved is not None else f"<dynamic:{arg.id}>"
    return "<dynamic>"


def _is_cached_endpoint_call(call: ast.Call) -> bool:
    """True for `cached_endpoint(...)` and `cache.cached_endpoint(...)`."""
    f = call.func
    if isinstance(f, ast.Name) and f.id == "cached_endpoint":
        return True
    if isinstance(f, ast.Attribute) and f.attr == "cached_endpoint":
        return True
    return False


def _collect(path: Path) -> list[tuple[int, str, bool]]:
    """Return [(line, pattern, is_heavy)] for every cached_endpoint call
    in `path`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    out: list[tuple[int, str, bool]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            if not _is_cached_endpoint_call(call):
                continue
            key = _extract_key(call, fn)
            heavy = any(
                kw.arg == "heavy"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
                for kw in call.keywords
            )
            out.append((call.lineno, key, heavy))
    return out


def _imports_cached_endpoint(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(alias.name == "cached_endpoint" for alias in node.names):
                return True
    return False


def main() -> int:
    if not ROUTERS_DIR.is_dir():
        print(f"ERR: {ROUTERS_DIR} not found", file=sys.stderr)
        return 1

    registry: list[tuple[str, int, str, bool]] = []  # (router, line, pattern, heavy)
    orphan_imports: list[str] = []

    for p in sorted(ROUTERS_DIR.glob("*.py")):
        if p.name.startswith("_"):
            continue
        calls = _collect(p)
        if not calls:
            if _imports_cached_endpoint(p):
                orphan_imports.append(p.name)
            continue
        for line, pattern, heavy in calls:
            registry.append((p.name, line, pattern, heavy))

    # Report + checks.
    print(f"Cache-key registry — {len(registry)} call sites across "
          f"{len({r[0] for r in registry})} routers\n")
    width = max((len(p) for _, _, p, _ in registry), default=10)
    for pattern, line, router, heavy in sorted(
        ((p, l, r, h) for r, l, p, h in registry), key=lambda t: (t[0], t[2])
    ):
        heavy_tag = "  heavy" if heavy else ""
        print(f"  {pattern:<{width}}  {router}:{line}{heavy_tag}")

    findings = 0

    # Duplicate check (same pattern used by two different routers).
    by_pattern: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for router, line, pattern, _ in registry:
        by_pattern[pattern].append((router, line))
    duplicates = {p: sites for p, sites in by_pattern.items()
                  if len({r for r, _ in sites}) > 1}
    if duplicates:
        findings += len(duplicates)
        print("\nDUPLICATE KEYS (same pattern, different routers):", file=sys.stderr)
        for pattern, sites in duplicates.items():
            print(f"  {pattern}", file=sys.stderr)
            for r, l in sites:
                print(f"    - {r}:{l}", file=sys.stderr)

    # Orphan import check.
    if orphan_imports:
        findings += len(orphan_imports)
        print(
            "\nORPHAN cached_endpoint IMPORTS (imported, never called):",
            file=sys.stderr,
        )
        for name in orphan_imports:
            print(f"  - app/routers/{name}", file=sys.stderr)

    # Dynamic/unresolved check — informational, not a failure. These are the
    # keys where the first arg is a variable we could not statically resolve
    # to a string template. If you add a new one, verify by hand.
    dynamic = [(r, l, p) for r, l, p, _ in registry if p.startswith("<")]
    if dynamic:
        print("\nUnresolved key references (not a failure, but review):")
        for r, l, p in dynamic:
            print(f"  - {r}:{l}  {p}")

    if findings:
        print(f"\nFAIL — {findings} finding(s)", file=sys.stderr)
        return 1
    print("\nOK — no duplicates, no orphan imports")
    return 0


if __name__ == "__main__":
    sys.exit(main())
