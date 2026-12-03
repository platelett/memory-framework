"""Pure scope glob matching, import DAG acyclicity, and cross-store closure checks (zero I/O)."""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable

from .errors import GraphError, ValidationError
from .model import Entry, ImportSpec, StoreConfig


def _normalize_scope_path(path: str) -> str:
    return path.strip().strip("/")


def match_scope_pattern(entry: Entry, pattern: str, *, default_store: str) -> bool:
    """Match an entry against a scope glob pattern.

    Supported forms:
      - `**` or `*` -> matches any scope within `default_store` (or any store if `**` is bare and unqualified?
        Strict Fail-Closed: bare patterns match ONLY `default_store` unless pattern starts with `*://` or `<store>://`
        or `<store>:`! Special literal `**` alone matches any entry already permitted into the current store's closure.)
      - `<store>://<scope_glob>` -> matches entries from `<store>` whose `<scope>/<slug>` or `<scope>` matches `<scope_glob>`
      - `<scope_glob>` -> matches entries in `default_store` whose `<scope>/<slug>` or `<scope>` matches `<scope_glob>`
    """
    pat = pattern.strip()
    if not pat:
        return False
    if pat == "**":
        return True

    if "://" in pat:
        pat_store, pat_path = pat.split("://", 1)
        if pat_store != "*" and pat_store != entry.store:
            return False
    else:
        if entry.store != default_store:
            return False
        pat_path = pat

    pat_path = _normalize_scope_path(pat_path)
    if pat_path == "**":
        return True

    scope_norm = _normalize_scope_path(entry.scope)
    full_norm = f"{scope_norm}/{entry.slug}" if scope_norm else entry.slug

    # Handle `prefix/**` cleanly (matches `prefix`, `prefix/sub`, and `prefix/slug`)
    if pat_path.endswith("/**"):
        prefix = pat_path[:-3].rstrip("/")
        if not prefix:
            return True
        if scope_norm == prefix or scope_norm.startswith(prefix + "/"):
            return True
        if full_norm == prefix or full_norm.startswith(prefix + "/"):
            return True
        return False

    return fnmatch.fnmatchcase(scope_norm, pat_path) or fnmatch.fnmatchcase(full_norm, pat_path)


def matches_any_scope(entry: Entry, patterns: Iterable[str], *, default_store: str) -> bool:
    return any(match_scope_pattern(entry, p, default_store=default_store) for p in patterns)


def validate_import_dag(stores: dict[str, StoreConfig]) -> list[str]:
    """Topological sort & cycle detection across store import graphs. Returns upstream-first order."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    order: list[str] = []
    stack: list[str] = []

    def dfs(sid: str) -> None:
        st = state.get(sid, 0)
        if st == 2:
            return
        if st == 1:
            idx = stack.index(sid)
            cycle = " -> ".join(stack[idx:] + [sid])
            raise GraphError(f"Import cycle detected: {cycle}")
        if sid not in stores:
            raise GraphError(f"Imported store not loaded: {sid}")
        state[sid] = 1
        stack.append(sid)
        for imp in stores[sid].imports:
            if imp.store not in stores:
                raise GraphError(f"Store {sid!r} imports missing store {imp.store!r}")
            dfs(imp.store)
        stack.pop()
        state[sid] = 2
        order.append(sid)

    for sid in sorted(stores):
        dfs(sid)
    return order


def filter_imported_entries(
    upstream_entries: Iterable[Entry],
    imp: ImportSpec,
) -> list[Entry]:
    """Slice upstream entries strictly to shared-only entries matching `imp.scopes` (P0-3 & P1-8)."""
    selected: list[Entry] = []
    for entry in upstream_entries:
        # Upstream imports NEVER leak host-local entries (P0-3)
        if entry.sharing != "shared":
            continue
        if matches_any_scope(entry, imp.scopes, default_store=imp.store):
            selected.append(entry)
    return selected


def assert_unique_short_keys(entries: Iterable[Entry]) -> None:
    """Assert 12-hex short-key uniqueness across the effective multi-store graph (P1-8)."""
    seen: dict[str, str] = {}
    collisions: list[str] = []
    for entry in entries:
        sk = entry.short_key
        prev = seen.get(sk)
        if prev is not None and prev != entry.uri:
            collisions.append(f"{sk}: {prev} vs {entry.uri}")
        else:
            seen[sk] = entry.uri
    if collisions:
        raise ValidationError(
            "12-hex short_key collision across effective graph (use distinct URIs or full URI): "
            + "; ".join(sorted(collisions))
        )
