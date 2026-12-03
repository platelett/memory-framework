"""Comprehensive store validation (`mem check`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mem.core.graph import assert_unique_short_keys
from mem.core.resolver import resolve_profile_view
from mem.store.loader import FrozenManifest, load_store_graph


def check_store(
    repo_root: Path | str,
    *,
    include_local: bool = True,
    validate_cites: bool = True,
    require_fresh: bool = False,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Validate store schema, DAG imports, short keys, cites confinement, and profile freshness."""
    graph = load_store_graph(
        repo_root,
        include_local=include_local,
        validate_cites=validate_cites,
        frozen=frozen,
    )
    entries = list(graph.effective_entries.values())
    assert_unique_short_keys(entries)

    primary = graph.primary
    profile_reports: dict[str, Any] = {}
    stale_total = 0

    for pid, prof in sorted(primary.profiles.items()):
        view = resolve_profile_view(
            store=primary.config.store,
            profile=prof,
            entries=entries,
            shared_pins=graph.effective_shared_pins,
            local_pins=graph.effective_local_pins if include_local else {},
            shared_bindings=primary.shared_bindings.get(pid),
            local_bindings=primary.local_bindings.get(pid) if include_local else None,
            include_local=include_local,
        )
        stale_list = [
            {"uri": s.entry.uri, "sharing": s.entry.sharing, "reason": s.stale_reason}
            for s in view.stale_entries
        ]
        stale_total += len(stale_list)
        profile_reports[pid] = {
            "pin": len(view.pinned),
            "preload": len(view.preloaded),
            "on_demand": len(view.on_demand),
            "omit": len(view.omitted),
            "stale": len(stale_list),
            "stale_entries": stale_list,
        }

    ok = (stale_total == 0) if require_fresh else True
    return {
        "ok": ok,
        "store": primary.config.store,
        "repo_root": str(primary.root),
        "stores_in_dag": graph.topo_order,
        "entries_total": len(entries),
        "entries_shared": sum(1 for e in entries if e.sharing == "shared"),
        "entries_local": sum(1 for e in entries if e.sharing == "local"),
        "profiles": profile_reports,
        "stale_total": stale_total,
    }
