"""Content-addressed immutable published snapshots, flock-safe GC, and minimal frozen bundles (P0-2/P0-3/P0-4/P1-1)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError
from mem.core.model import (
    Entry,
    Profile,
    ResolvedView,
    canonical_json,
)
from mem.core.resolver import builtin_profile, resolve_profile_view

from .io import atomic_write_json, atomic_write_text
from .loader import FrozenManifest, LoadedStoreGraph, load_store_graph
from .runtime import (
    active_pinned_snapshots,
    checkout_dir,
    record_publish_provenance,
    snapshots_dir,
    state_lock,
)

RETIRED_SNAPSHOTS_KEEP = 8


def _atomic_symlink(target: str, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    os.symlink(target, tmp_link)
    os.replace(tmp_link, link_path)


def _serialize_entry(e: Entry) -> dict[str, Any]:
    return e.to_export_dict()


def _deserialize_entry(d: dict[str, Any]) -> Entry:
    return Entry(
        uri=str(d["uri"]),
        store=str(d["store"]),
        scope=str(d["scope"]),
        slug=str(d["slug"]),
        sharing=d["sharing"],
        authority=d["authority"],
        title=str(d["title"]),
        when=str(d["when"]),
        body=str(d["body"]),
        rel_path=str(d["rel_path"]),
        cites=tuple(d.get("cites") or ()),
        promoted_from=d.get("promoted_from"),
    )


def _serialize_view(view: ResolvedView) -> dict[str, Any]:
    return {
        "store": view.store,
        "profile": {
            "id": view.profile.id,
            "store": view.profile.store,
            "title": view.profile.title,
            "description": view.profile.description,
            "scopes": list(view.profile.scopes),
            "positive_examples": list(view.profile.positive_examples),
            "negative_examples": list(view.profile.negative_examples),
            "built_in": view.profile.built_in,
        },
        "entries": [
            {"uri": r.entry.uri, "binding": r.binding}
            for r in view.entries
        ],
        "stale_entries": [
            {"uri": r.entry.uri, "reason": r.stale_reason}
            for r in view.stale_entries
        ],
    }


def _build_snapshot_payload(
    graph: LoadedStoreGraph,
    *,
    include_local: bool,
    only_profile: str | None = None,
) -> dict[str, Any]:
    primary = graph.primary
    entries_list = [
        e for e in sorted(graph.effective_entries.values(), key=lambda x: x.uri)
        if include_local or e.sharing == "shared"
    ]
    profiles_payload: dict[str, Any] = {}
    all_profiles: dict[str, Profile] = {
        "all-lazy": builtin_profile("all-lazy", store=primary.config.store),
        "all-eager": builtin_profile("all-eager", store=primary.config.store),
        "none": builtin_profile("none", store=primary.config.store),
        **primary.profiles,
    }
    for pid, prof in sorted(all_profiles.items()):
        if only_profile is not None and pid not in (only_profile, "none"):
            continue
        view = resolve_profile_view(
            store=primary.config.store,
            profile=prof,
            entries=entries_list,
            shared_pins=graph.effective_shared_pins,
            local_pins=graph.effective_local_pins if include_local else {},
            shared_bindings=primary.shared_bindings.get(pid),
            local_bindings=primary.local_bindings.get(pid) if include_local else None,
            include_local=include_local,
        )
        profiles_payload[pid] = _serialize_view(view)

    # Cross-store passthrough profiles (<upstream>:<profile>) using upstream's full effective shared entries
    # strictly intersected with caller's import closure (P1-2 & P1-8)
    for up_store_id, allowed_uris in sorted(graph.import_closure_uris.items()):
        up_store = graph.stores[up_store_id]
        up_entries = list(graph.store_effective_shared.get(up_store_id, {}).values())
        for up_pid, up_prof in sorted(up_store.profiles.items()):
            qual_id = f"{up_store_id}:{up_pid}"
            if only_profile is not None and qual_id != only_profile:
                continue
            view = resolve_profile_view(
                store=primary.config.store,
                profile=up_prof,
                entries=up_entries,
                shared_pins=graph.store_effective_pins.get(up_store_id, up_store.shared_pins),
                local_pins={},
                shared_bindings=up_store.shared_bindings.get(up_pid),
                local_bindings=None,
                include_local=False,
                caller_allowed_uris=allowed_uris,
            )
            profiles_payload[qual_id] = _serialize_view(view)

    # For minimal frozen bundles (P0-3): materialize ONLY entries visible (non-omitted) in `only_profile`!
    if only_profile is not None:
        if only_profile not in profiles_payload:
            raise PublishError(f"Profile {only_profile!r} not found in store {primary.config.store!r}")
        vis_uris = {
            item["uri"]
            for item in profiles_payload[only_profile]["entries"]
            if item["binding"] != "omit"
        }
        entries_list = [e for e in entries_list if e.uri in vis_uris]
        # Strip omitted entries from the frozen profile entry list too
        profiles_payload[only_profile]["entries"] = [
            item for item in profiles_payload[only_profile]["entries"] if item["binding"] != "omit"
        ]

    return {
        "schema": 4,
        "store": primary.config.store,
        "write_confirmation": primary.config.write_confirmation,
        "include_local": include_local,
        "stores": sorted(graph.stores.keys()),
        "entries": [_serialize_entry(e) for e in entries_list],
        "profiles": profiles_payload,
    }


def _materialize_snapshot(
    payload: dict[str, Any],
    *,
    dest_parent: Path,
) -> tuple[str, Path]:
    snap_sha = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    snap_dir = dest_parent / snap_sha
    if (snap_dir / "manifest.json").is_file():
        return snap_sha, snap_dir

    dest_parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".snap_{snap_sha[:12]}_", dir=str(dest_parent)))
    try:
        full_payload = dict(payload, snapshot_sha=snap_sha)
        atomic_write_json(tmp_dir / "manifest.json", full_payload, mode=0o444)
        entries_dir = tmp_dir / "entries"
        entries_dir.mkdir(parents=True, exist_ok=True)
        for ed in payload["entries"]:
            atomic_write_text(
                entries_dir / f"{ed['short_key']}.md",
                str(ed["body"]),
                mode=0o444,
            )
        atomic_write_text(tmp_dir / "FROZEN", f"{snap_sha}\n", mode=0o444)
        try:
            os.replace(tmp_dir, snap_dir)
        except OSError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if not (snap_dir / "manifest.json").is_file():
                raise
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return snap_sha, snap_dir


def _collect_referenced_snapshots_unlocked(base: Path | None = None) -> set[str]:
    refs = set(active_pinned_snapshots(base))
    cbase = (base or snapshots_dir().parent) / "checkouts"
    if cbase.is_dir():
        for link in cbase.rglob("*"):
            if link.is_symlink():
                try:
                    target = link.resolve()
                    if target.parent == snapshots_dir(base):
                        refs.add(target.name)
                except OSError:
                    continue
    return refs


def prune_retired_snapshots(*, base: Path | None = None, keep: int = RETIRED_SNAPSHOTS_KEEP) -> int:
    """Delete unreferenced snapshots under shared GC lock (P1-1)."""
    with state_lock("gc_snapshots", base=base):
        return _prune_retired_snapshots_unlocked(base=base, keep=keep)


def _prune_retired_snapshots_unlocked(*, base: Path | None = None, keep: int = RETIRED_SNAPSHOTS_KEEP) -> int:
    sdir = snapshots_dir(base)
    if not sdir.is_dir():
        return 0
    protected = _collect_referenced_snapshots_unlocked(base)
    candidates: list[tuple[float, Path]] = []
    for child in sdir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name in protected:
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, child))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    removed = 0
    for _, old_dir in candidates[keep:]:
        shutil.rmtree(old_dir, ignore_errors=True)
        removed += 1
    return removed


def publish_store_snapshots(
    repo_root: Path | str,
    *,
    state_base: Path | None = None,
    validate_cites: bool = True,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Build and atomically publish immutable content-addressed snapshots.

    P0-4: `shared_graph` is loaded INDEPENDENTLY with `include_local=False, allow_ambient_remaps=False`
    so `current-shared` NEVER inherits host-local config or import remaps!
    P1-1: Pointer swap + GC run under `gc_snapshots` flock so no concurrent pin can race with deletion.
    """
    if frozen is not None:
        raise FrozenPolicyError("Cannot publish snapshots under --frozen-manifest")
    root = Path(repo_root).expanduser().resolve()

    # Load shared-only graph independently without local config or ambient remaps (P0-4!)
    shared_graph = load_store_graph(
        root,
        include_local=False,
        allow_ambient_remaps=False,
        validate_cites=validate_cites,
    )
    full_graph = load_store_graph(
        root,
        include_local=True,
        allow_ambient_remaps=True,
        validate_cites=validate_cites,
    )

    sdir = snapshots_dir(state_base)
    cdir = checkout_dir(root, state_base)
    cdir.mkdir(parents=True, exist_ok=True)

    shared_payload = _build_snapshot_payload(shared_graph, include_local=False)
    full_payload = _build_snapshot_payload(full_graph, include_local=True)

    with state_lock("gc_snapshots", base=state_base):
        cur_link = cdir / "current"
        prev_full_sha: str | None = None
        if cur_link.is_symlink():
            try:
                prev_full_sha = cur_link.resolve().name
            except OSError:
                prev_full_sha = None

        shared_sha, _ = _materialize_snapshot(shared_payload, dest_parent=sdir)
        full_sha, _ = _materialize_snapshot(full_payload, dest_parent=sdir)

        # Record provenance BEFORE swapping symlinks so a mid-crash never leaves an unlogged swap masking an earlier self-edit (P1!)
        actor_conv = (
            os.environ.get("MEM_CONVERSATION_ID")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        ).strip() or None
        record_publish_provenance(
            repo_root=root,
            from_sha=prev_full_sha,
            to_sha=full_sha,
            conversation_id=actor_conv,
            base=state_base,
        )

        _atomic_symlink(f"../../snapshots/{shared_sha}", cdir / "current-shared")
        _atomic_symlink(f"../../snapshots/{full_sha}", cur_link)

        pdir = cdir / "profiles"
        pdir.mkdir(parents=True, exist_ok=True)
        valid_safe_pids = {pid.replace(":", "__") for pid in full_payload["profiles"].keys()}
        # Prune symlinks for deleted profiles so removed profiles cannot remain injectable or block GC (P2!)
        for existing_link in list(pdir.iterdir()):
            if existing_link.name not in valid_safe_pids:
                existing_link.unlink(missing_ok=True)
        for pid, pinfo in full_payload["profiles"].items():
            if not pinfo["stale_entries"]:
                safe_pid = pid.replace(":", "__")
                _atomic_symlink(f"../../../snapshots/{full_sha}", pdir / safe_pid)

        _prune_retired_snapshots_unlocked(base=state_base)

    return {
        "store": full_graph.primary.config.store,
        "repo_root": str(root),
        "full_snapshot_sha": full_sha,
        "shared_snapshot_sha": shared_sha,
        "profiles_fresh": sorted(
            pid for pid, pinfo in full_payload["profiles"].items() if not pinfo["stale_entries"]
        ),
        "profiles_stale": {
            pid: len(pinfo["stale_entries"])
            for pid, pinfo in full_payload["profiles"].items()
            if pinfo["stale_entries"]
        },
    }


def materialize_frozen_bundle(
    repo_root: Path | str,
    *,
    bundle_dir: Path | str,
    profile: str,
    validate_cites: bool = True,
) -> tuple[str, Path]:
    """Materialize a minimal shared-only snapshot bundle for ONLY `profile` (P0-1/P0-2/P0-3/P0-4)."""
    root = Path(repo_root).expanduser().resolve()
    bdir = Path(bundle_dir).expanduser().resolve()
    graph = load_store_graph(
        root,
        include_local=False,
        allow_ambient_remaps=False,
        validate_cites=validate_cites,
    )
    payload = _build_snapshot_payload(graph, include_local=False, only_profile=profile)
    if profile not in payload["profiles"]:
        raise PublishError(f"Profile {profile!r} not found in store {graph.primary.config.store!r}")
    if payload["profiles"][profile]["stale_entries"]:
        raise PublishError(
            f"Cannot freeze bundle with stale entries in profile {profile!r}: "
            f"{payload['profiles'][profile]['stale_entries']}"
        )
    return _materialize_snapshot(payload, dest_parent=bdir)


def load_published_manifest(
    repo_root: Path | str | None = None,
    *,
    snapshot_sha: str | None = None,
    snapshot_dir: Path | None = None,
    shared_only: bool = False,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Load an immutable snapshot manifest (zero writes to `.memory/`)."""
    if frozen is not None:
        if frozen.verified_snapshot_manifest is None:
            raise FrozenPolicyError("Frozen manifest missing verified inner snapshot payload")
        return frozen.verified_snapshot_manifest

    if snapshot_dir is not None:
        mpath = snapshot_dir / "manifest.json"
        return json.loads(mpath.read_text(encoding="utf-8"))

    if snapshot_sha:
        mpath = snapshots_dir(state_base) / snapshot_sha / "manifest.json"
        if not mpath.is_file():
            raise PublishError(f"Snapshot {snapshot_sha} not found in {snapshots_dir(state_base)}")
        return json.loads(mpath.read_text(encoding="utf-8"))

    if repo_root is None:
        raise PublishError("Either repo_root, snapshot_sha, snapshot_dir, or frozen manifest is required")
    root = Path(repo_root).expanduser().resolve()
    cdir = checkout_dir(root, state_base)
    link = cdir / ("current-shared" if shared_only else "current")
    if link.is_symlink():
        target = link.resolve()
        mpath = target / "manifest.json"
        if mpath.is_file():
            return json.loads(mpath.read_text(encoding="utf-8"))

    pub = publish_store_snapshots(root, state_base=state_base, validate_cites=False)
    sha = pub["shared_snapshot_sha"] if shared_only else pub["full_snapshot_sha"]
    return load_published_manifest(snapshot_sha=sha, state_base=state_base)


def latest_profile_snapshot_sha(
    repo_root: Path | str,
    profile: str,
    *,
    state_base: Path | None = None,
) -> str | None:
    """Return the latest published fresh snapshot SHA containing `profile` (returns None if profile was deleted)."""
    root = Path(repo_root).expanduser().resolve()
    cdir = checkout_dir(root, state_base)
    safe_pid = profile.replace(":", "__")
    plink = cdir / "profiles" / safe_pid
    if plink.is_symlink():
        try:
            target = plink.resolve()
            if (target / "manifest.json").is_file():
                return target.name
        except OSError:
            pass
    cur = cdir / "current"
    if cur.is_symlink():
        try:
            target = cur.resolve()
            mpath = target / "manifest.json"
            if mpath.is_file():
                mdata = json.loads(mpath.read_text(encoding="utf-8"))
                if profile in (mdata.get("profiles") or {}):
                    return target.name
        except (OSError, ValueError):
            pass
    return None


def manifest_entries(manifest: dict[str, Any]) -> list[Entry]:
    return [_deserialize_entry(d) for d in manifest.get("entries") or []]
