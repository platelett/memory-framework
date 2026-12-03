"""Strict Option-A author-driven binding publication with writer lock, unpin masking & orphan pruning (P1-3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError
from mem.core.graph import matches_any_scope
from mem.core.model import BINDING_KINDS, BUILTIN_PROFILES, Entry
from mem.store.io import atomic_write_text, format_bindings_toml, format_pins_toml
from mem.store.loader import FrozenManifest, load_store_graph
from mem.store.publish import publish_store_snapshots
from mem.store.runtime import store_writer_lock


def _parse_bind_args(bind_args: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in bind_args:
        if "=" not in raw:
            raise PublishError(f"Invalid --bind argument (expected <uri_or_short_key>=<binding>): {raw!r}")
        k, v = raw.split("=", 1)
        k = k.strip()
        v = v.strip()
        if v not in (*BINDING_KINDS, "unpinned"):
            raise PublishError(f"Invalid binding {v!r} for {k!r} (expected {BINDING_KINDS} or 'unpinned')")
        out[k] = v
    return out


def _resolve_target_uri(key: str, entries: dict[str, Entry]) -> Entry:
    if key in entries:
        return entries[key]
    by_short = [e for e in entries.values() if e.short_key == key]
    if len(by_short) == 1:
        return by_short[0]
    by_legacy = [e for e in entries.values() if e.legacy_id == key]
    if len(by_legacy) == 1:
        return by_legacy[0]
    raise PublishError(f"Unknown or ambiguous entry identifier in publish binding: {key!r}")


def publish_bindings(
    repo_root: Path | str,
    *,
    profile: str | None = None,
    bind_args: list[str] | None = None,
    unpin_args: list[str] | None = None,
    prune_orphans: bool = True,
    submission_path: Path | str | None = None,
    state_base: Path | None = None,
    validate_cites: bool = True,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Apply author-provided bindings for `profile` (Option A strict digest semantics) under a writer lock.

    - Supports explicit `--unpin <uri>` AND masks inherited upstream pins when binding a downstream entry
      to non-pin (`preload` / `on-demand` / `omit`)!
    - Prunes orphan bindings for deleted URIs so deleted entries cannot silently revive.
    - NEVER silently marks other standard profiles fresh (Option A — no `--keep-bindings`).
    """
    if frozen is not None:
        raise FrozenPolicyError("`mem publish` is forbidden under --frozen-manifest")

    root = Path(repo_root).expanduser().resolve()
    with store_writer_lock(root):
        graph = load_store_graph(root, include_local=True, validate_cites=validate_cites)
        primary = graph.primary

        decisions: dict[str, str] = {}
        if submission_path is not None:
            sub = json.loads(Path(submission_path).read_text(encoding="utf-8"))
            if not isinstance(sub, dict):
                raise PublishError("Submission JSON must be an object")
            if profile is None and sub.get("profile"):
                profile = str(sub["profile"])
            raw_ents = sub.get("bindings") or sub.get("entries") or {}
            if not isinstance(raw_ents, dict):
                raise PublishError("Submission JSON 'bindings' must be a dict")
            for k, v in raw_ents.items():
                if v not in (*BINDING_KINDS, "unpinned"):
                    raise PublishError(f"Invalid binding {v!r} for {k!r}")
                decisions[str(k)] = str(v)

        if bind_args:
            decisions.update(_parse_bind_args(bind_args))
        for raw_u in unpin_args or []:
            decisions[raw_u.strip()] = "unpinned"

        valid_uris = set(graph.effective_entries.keys())
        shared_pins_map: dict[str, tuple[str, str]] = {
            uri: ("pin" if r.binding == "pin" else "unpinned", r.digest)
            for uri, r in primary.shared_pins.items()
        }
        local_pins_map: dict[str, tuple[str, str]] = {
            uri: ("pin" if r.binding == "pin" else "unpinned", r.digest)
            for uri, r in primary.local_pins.items()
        }
        pins_touched: set[str] = set()

        # Prune orphan pins for deleted URIs (P1-3)
        if prune_orphans:
            for sharing, pmap in (("shared", shared_pins_map), ("local", local_pins_map)):
                orphans = [u for u in pmap if u not in valid_uris]
                if orphans:
                    for u in orphans:
                        pmap.pop(u, None)
                    pins_touched.add(sharing)

        prof_obj = primary.profiles.get(profile) if (profile and profile not in BUILTIN_PROFILES) else None
        if profile and profile not in BUILTIN_PROFILES and prof_obj is None:
            raise PublishError(f"Unknown profile {profile!r} in store {primary.config.store!r}")

        shared_prof_map: dict[str, tuple[str, str]] = {}
        local_prof_map: dict[str, tuple[str, str]] = {}
        if prof_obj is not None:
            if profile in primary.shared_bindings:
                shared_prof_map = {
                    u: (r.binding, r.digest) for u, r in primary.shared_bindings[profile].entries.items()
                }
            if profile in primary.local_bindings:
                local_prof_map = {
                    u: (r.binding, r.digest) for u, r in primary.local_bindings[profile].entries.items()
                }
        prof_touched: set[str] = set()

        if prune_orphans and prof_obj is not None:
            for sharing, bmap in (("shared", shared_prof_map), ("local", local_prof_map)):
                orphans = [u for u in bmap if u not in valid_uris]
                if orphans:
                    for u in orphans:
                        bmap.pop(u, None)
                    prof_touched.add(sharing)

        for raw_key, bkind in decisions.items():
            entry = _resolve_target_uri(raw_key, graph.effective_entries)
            sharing = entry.sharing
            target_pins = shared_pins_map if sharing == "shared" else local_pins_map
            eff_pins = graph.effective_shared_pins if sharing == "shared" else graph.effective_local_pins

            if bkind == "pin":
                target_pins[entry.uri] = ("pin", entry.content_digest)
                pins_touched.add(sharing)
                if prof_obj is not None:
                    (shared_prof_map if sharing == "shared" else local_prof_map).pop(entry.uri, None)
                    prof_touched.add(sharing)
            elif bkind == "unpinned":
                # Explicitly mask even an inherited upstream pin!
                target_pins[entry.uri] = ("unpinned", entry.content_digest)
                pins_touched.add(sharing)
            else:
                # Mask any local OR inherited pin so downstream `omit`/`on-demand`/`preload` takes effect (P1-3!)
                if entry.uri in target_pins or (entry.uri in eff_pins and eff_pins[entry.uri].binding == "pin"):
                    target_pins[entry.uri] = ("unpinned", entry.content_digest)
                    pins_touched.add(sharing)
                if prof_obj is None:
                    raise PublishError(
                        f"Non-pin binding {bkind!r} for {entry.uri} requires a standard --profile (got {profile!r})"
                    )
                if not matches_any_scope(entry, prof_obj.scopes, default_store=prof_obj.store):
                    raise PublishError(
                        f"Entry {entry.uri} is outside profile {prof_obj.id!r} scopes {prof_obj.scopes}"
                    )
                tmap = shared_prof_map if sharing == "shared" else local_prof_map
                tmap[entry.uri] = (bkind, entry.content_digest)
                prof_touched.add(sharing)

        for sharing in sorted(pins_touched):
            bdir = primary.memory_dir / ("bindings" if sharing == "shared" else "bindings.local")
            bdir.mkdir(parents=True, exist_ok=True)
            tmap = shared_pins_map if sharing == "shared" else local_pins_map
            atomic_write_text(bdir / "_pins.toml", format_pins_toml(tmap))

        if prof_obj is not None:
            for sharing in sorted(prof_touched):
                bdir = primary.memory_dir / ("bindings" if sharing == "shared" else "bindings.local")
                bdir.mkdir(parents=True, exist_ok=True)
                tmap = shared_prof_map if sharing == "shared" else local_prof_map
                atomic_write_text(
                    bdir / f"{prof_obj.id}.toml",
                    format_bindings_toml(
                        profile=prof_obj.id,
                        profile_digest=prof_obj.digest,
                        entries=tmap,
                    ),
                )

        # Prune orphan bindings across EVERY profile in bindings/ & bindings.local/ (not just active profile! P1-3)
        if prune_orphans:
            for sharing, bmap_all in (("shared", primary.shared_bindings), ("local", primary.local_bindings)):
                bdir = primary.memory_dir / ("bindings" if sharing == "shared" else "bindings.local")
                for other_pid, pb in sorted(bmap_all.items()):
                    if prof_obj is not None and other_pid == prof_obj.id:
                        continue
                    cleaned = {u: (r.binding, r.digest) for u, r in pb.entries.items() if u in valid_uris}
                    if len(cleaned) != len(pb.entries):
                        bdir.mkdir(parents=True, exist_ok=True)
                        atomic_write_text(
                            bdir / f"{other_pid}.toml",
                            format_bindings_toml(
                                profile=other_pid,
                                profile_digest=pb.profile_digest,
                                entries=cleaned,
                            ),
                        )

        return publish_store_snapshots(root, state_base=state_base, validate_cites=validate_cites)
