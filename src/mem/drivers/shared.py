"""Shared driver primitives with strict fail-closed frozen visibility, owner PID pinning & verified receipts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from mem import API_VERSION
from mem.core.errors import FrozenPolicyError, LookupError, PublishError
from mem.core.model import Entry, Profile, ResolvedEntry, ResolvedView
from mem.core.render import render_delta_markdown, render_entry_detail, render_view_markdown
from mem.core.resolver import lookup_entries
from mem.store.loader import FrozenManifest
from mem.store.publish import load_published_manifest, manifest_entries
from mem.store.runtime import (
    active_conversation_identity_from_env,
    find_conv_state_any_client,
    pin_session_snapshot,
    read_get_receipt,
    record_get_receipt,
    state_lock,
)

RECEIPT_MARKER_PREFIX = "<!-- MEM_GET_RECEIPT:"
RECEIPT_MARKER_SUFFIX = " -->"
RECEIPT_MARKER_RE = re.compile(r"<!-- MEM_GET_RECEIPT:(\{[^\n]+\}) -->")
_GEN_HEX12_RE = re.compile(r"^[0-9a-f]{12}$")


def _view_from_manifest(manifest: dict[str, Any], profile_id: str) -> ResolvedView:
    profiles = manifest.get("profiles") or {}
    if profile_id not in profiles:
        avail = sorted(profiles.keys())
        raise LookupError(f"Unknown profile {profile_id!r} (available: {avail})")
    pdict = profiles[profile_id]
    pmeta = pdict["profile"]
    prof = Profile(
        id=str(profile_id),
        store=str(pmeta["store"]),
        title=str(pmeta["title"]),
        description=str(pmeta.get("description") or ""),
        scopes=tuple(pmeta.get("scopes") or ()),
        positive_examples=tuple(pmeta.get("positive_examples") or ()),
        negative_examples=tuple(pmeta.get("negative_examples") or ()),
        built_in=bool(pmeta.get("built_in", False)),
    )
    entries_by_uri = {e.uri: e for e in manifest_entries(manifest)}
    resolved: list[ResolvedEntry] = []
    for item in pdict.get("entries") or []:
        ent = entries_by_uri[item["uri"]]
        resolved.append(ResolvedEntry(entry=ent, binding=item["binding"]))
    stale: list[ResolvedEntry] = []
    for item in pdict.get("stale_entries") or []:
        ent = entries_by_uri[item["uri"]]
        stale.append(
            ResolvedEntry(entry=ent, binding="on-demand", stale=True, stale_reason=str(item.get("reason") or "stale"))
        )
    return ResolvedView(
        store=str(manifest["store"]),
        profile=prof,
        entries=tuple(resolved),
        stale_entries=tuple(stale),
    )


def visible_entries_for_profile(
    manifest: dict[str, Any],
    *,
    profile: str | None,
    frozen: FrozenManifest | None,
) -> list[Entry]:
    """Single fail-closed visibility filter shared across `get`, `find`, `export`, and `render` (P0-3)."""
    if frozen is not None:
        eff_profile = profile or frozen.profile
        if eff_profile not in frozen.allowed_profiles:
            raise FrozenPolicyError(
                f"Profile {eff_profile!r} is forbidden by frozen manifest (allowed: {sorted(frozen.allowed_profiles)})"
            )
        view = _view_from_manifest(manifest, eff_profile)
        return [r.entry for r in view.entries if r.binding != "omit"]

    entries = manifest_entries(manifest)
    if profile is not None:
        view = _view_from_manifest(manifest, profile)
        vis_uris = {r.entry.uri for r in view.entries if r.binding != "omit"}
        return [e for e in entries if e.uri in vis_uris]
    return entries


def _available_profile_summaries(
    manifest: dict[str, Any],
    *,
    frozen: FrozenManifest | None = None,
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for pid, pinfo in sorted((manifest.get("profiles") or {}).items()):
        if frozen is not None and pid not in frozen.allowed_profiles:
            continue
        out.append((pid, str(pinfo["profile"]["title"])))
    return out


def render_profile_payload(
    *,
    repo_root: Path | str | None = None,
    profile: str,
    snapshot_sha: str | None = None,
    shared_only: bool = False,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
    require_fresh: bool = True,
    injection_id: str | None = None,
    conversation_id: str | None = None,
    generation_id: str | None = None,
) -> dict[str, Any]:
    """Render a profile from an immutable published snapshot or verified frozen manifest (0 writes to `.memory/`)."""
    if frozen is not None and profile not in frozen.allowed_profiles:
        raise FrozenPolicyError(
            f"Profile {profile!r} is not permitted by frozen manifest (allowed: {sorted(frozen.allowed_profiles)})"
        )
    manifest = load_published_manifest(
        repo_root=repo_root,
        snapshot_sha=snapshot_sha,
        shared_only=shared_only,
        state_base=state_base,
        frozen=frozen,
    )
    snap_sha = str(manifest.get("snapshot_sha") or snapshot_sha or "unknown")
    view = _view_from_manifest(manifest, profile)
    if require_fresh and view.stale_entries:
        stale_uris = [s.entry.uri for s in view.stale_entries]
        raise PublishError(
            f"Profile {profile!r} has {len(stale_uris)} stale entry binding(s); "
            f"author must run `mem publish --profile {profile}` first: {stale_uris[:5]}"
        )

    ctx_flags = ""
    if conversation_id:
        ctx_flags += f" --conversation-id {conversation_id}"
    if generation_id:
        ctx_flags += f" --generation-id {generation_id}"
    get_prefix = (
        f"mem --frozen-manifest {frozen.path} get{ctx_flags}"
        if frozen is not None
        else f"mem get --workspace {Path(repo_root).resolve()}{ctx_flags}"
        if (repo_root is not None and conversation_id)
        else f"mem get --workspace {Path(repo_root).resolve()} --snapshot {snap_sha}{ctx_flags}"
        if repo_root is not None
        else f"mem get --snapshot {snap_sha}{ctx_flags}"
    )
    md = render_view_markdown(
        view,
        snapshot_sha=snap_sha,
        get_cmd_prefix=get_prefix,
        write_confirmation=str(manifest.get("write_confirmation") or "confirm-structural"),
        available_profiles=_available_profile_summaries(manifest, frozen=frozen),
        injection_id=injection_id,
    )
    visible_entries = [r for r in view.entries if r.binding != "omit"]
    return {
        "api_version": API_VERSION,
        "store": view.store,
        "profile": view.profile.id,
        "snapshot_sha": snap_sha,
        "markdown": md,
        "counts": {
            "pin": len(view.pinned),
            "preload": len(view.preloaded),
            "on_demand": len(view.on_demand),
            "omit": len(view.omitted),
            "stale": len(view.stale_entries),
        },
        "stale_entries": [
            {"uri": s.entry.uri, "reason": s.stale_reason} for s in view.stale_entries
        ],
        "entries": [
            {
                "uri": r.entry.uri,
                "short_key": r.entry.short_key,
                "authority": r.entry.authority,
                "sharing": r.entry.sharing,
                "binding": r.binding,
                "title": r.entry.title,
                "when": r.entry.when,
            }
            for r in visible_entries
        ],
    }


def render_delta_payload(
    *,
    repo_root: Path | str,
    profile: str,
    old_snapshot_sha: str,
    new_snapshot_sha: str,
    state_base: Path | None = None,
    injection_id: str | None = None,
    conversation_id: str | None = None,
    generation_id: str | None = None,
) -> dict[str, Any]:
    """Compute a minimal delta markdown between `old_snapshot_sha` and `new_snapshot_sha` for `profile`."""
    old_manifest = load_published_manifest(
        repo_root=repo_root,
        snapshot_sha=old_snapshot_sha,
        shared_only=False,
        state_base=state_base,
    )
    new_manifest = load_published_manifest(
        repo_root=repo_root,
        snapshot_sha=new_snapshot_sha,
        shared_only=False,
        state_base=state_base,
    )
    old_view = _view_from_manifest(old_manifest, profile)
    new_view = _view_from_manifest(new_manifest, profile)
    if new_view.stale_entries:
        raise PublishError(
            f"Profile {profile!r} has {len(new_view.stale_entries)} stale binding(s) in {new_snapshot_sha[:12]}"
        )
    ws_resolved = Path(repo_root).expanduser().resolve()
    cmd_parts = ["mem", "get", "--workspace", str(ws_resolved)]
    if conversation_id:
        cmd_parts.extend(["--conversation-id", conversation_id])
    else:
        cmd_parts.extend(["--snapshot", new_snapshot_sha])
    if generation_id:
        cmd_parts.extend(["--generation-id", generation_id])
    delta_md = render_delta_markdown(
        old_view,
        new_view,
        old_snapshot_sha=old_snapshot_sha,
        new_snapshot_sha=new_snapshot_sha,
        old_write_confirmation=str(old_manifest.get("write_confirmation") or "confirm-structural"),
        new_write_confirmation=str(new_manifest.get("write_confirmation") or "confirm-structural"),
        get_cmd_prefix=" ".join(cmd_parts),
        injection_id=injection_id,
    )
    return {
        "api_version": API_VERSION,
        "store": new_view.store,
        "profile": new_view.profile.id,
        "old_snapshot_sha": old_snapshot_sha,
        "new_snapshot_sha": new_snapshot_sha,
        "markdown": delta_md,
    }


def prepare_session_payload(
    *,
    repo_root: Path | str | None,
    profile: str,
    mode: str = "mainline",
    client: str = "codex",
    session_id: str | None = None,
    owner_pid: int | None = None,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Versioned `mem prepare --json` contract consumed by `codex-subagent`, `agy`, and `claude` (P1-1, P1-9)."""
    if mode not in ("mainline", "readonly"):
        raise LookupError(f"Unsupported mode {mode!r} (expected 'mainline' or 'readonly')")
    if frozen is not None and mode != "readonly":
        raise FrozenPolicyError("Frozen manifest requires mode='readonly'")

    if frozen is None and repo_root is not None:
        # Acquire snapshot & register session pin inside ONE gc_snapshots critical section (P1-1!)
        with state_lock("gc_snapshots", base=state_base):
            rendered = render_profile_payload(
                repo_root=repo_root,
                profile=profile,
                shared_only=False,
                state_base=state_base,
                frozen=None,
                require_fresh=True,
            )
            snap_sha = rendered["snapshot_sha"]
            sid = session_id or f"{client}-{owner_pid or os.getpid()}-{time.time_ns()}"
            pin_session_snapshot(
                session_id=sid,
                snapshot_sha=snap_sha,
                repo_root=Path(repo_root).expanduser().resolve(),
                profile=profile,
                owner_pid=owner_pid,
                base=state_base,
            )
    else:
        rendered = render_profile_payload(
            repo_root=repo_root,
            profile=profile,
            shared_only=(frozen is not None),
            state_base=state_base,
            frozen=frozen,
            require_fresh=True,
        )
        snap_sha = rendered["snapshot_sha"]
        sid = session_id or f"{client}-{owner_pid or os.getpid()}-{time.time_ns()}"

    gen_id = hashlib.sha256(f"{sid}\0{snap_sha}\0{profile}".encode("utf-8")).hexdigest()[:12]
    eff_cwd = (
        str(Path(repo_root).expanduser().resolve())
        if repo_root is not None
        else str(Path.cwd().resolve())
    )

    env: dict[str, str] = {
        "MEM_API_VERSION": str(API_VERSION),
        "MEM_CLIENT": client,
        "MEM_PROFILE": profile,
        "MEM_MODE": mode,
        "MEM_SNAPSHOT": snap_sha,
        "MEM_SESSION_ID": sid,
        "MEM_GENERATION_ID": gen_id,
    }
    if repo_root is not None and frozen is None:
        env["MEM_WORKSPACE"] = eff_cwd
    if frozen is not None:
        env["MEM_FROZEN_MANIFEST"] = str(frozen.path)
        env["MEM_FROZEN_SHA256"] = frozen.outer_file_sha256
    if state_base is not None:
        env["MEM_STATE_DIR"] = str(state_base)

    return {
        "api_version": API_VERSION,
        "client": client,
        "effective_cwd": eff_cwd,
        "workspace": eff_cwd,
        "memory_source": str(frozen.path) if frozen is not None else eff_cwd,
        "store": rendered["store"],
        "profile": profile,
        "mode": mode,
        "snapshot_sha": snap_sha,
        "session_id": sid,
        "generation_id": gen_id,
        "counts": rendered["counts"],
        "instructions": rendered["markdown"],
        "env": env,
    }


def execute_get(
    *,
    queries: list[str],
    repo_root: Path | str | None = None,
    profile: str | None = None,
    snapshot_sha: str | None = None,
    conversation_id: str | None = None,
    generation_id: str | None = None,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Execute `mem get` against an immutable snapshot with fail-closed frozen visibility (P0-3, P1-4)."""
    eff_snap = snapshot_sha
    pref_client, env_cid = active_conversation_identity_from_env()
    cid = (conversation_id or "").strip() or env_cid
    cobj = find_conv_state_any_client(cid, preferred_client=pref_client, base=state_base) if cid else None
    cobj_compatible = False
    if cobj:
        c_ws = cobj.get("workspace")
        ws_ok = (
            frozen is not None
            or repo_root is None
            or not c_ws
            or Path(c_ws).resolve() == Path(repo_root).expanduser().resolve()
        )
        snap_ok = not snapshot_sha or snapshot_sha == cobj.get("snapshot_sha")
        cobj_compatible = bool(ws_ok and snap_ok)
        if frozen is None and not eff_snap and ws_ok and isinstance(cobj.get("snapshot_sha"), str) and cobj["snapshot_sha"]:
            # Resolve active conversation's pinned snapshot so silent advances stay consistent without breaking after GC (P1!)
            eff_snap = cobj["snapshot_sha"]
    manifest = load_published_manifest(
        repo_root=repo_root,
        snapshot_sha=eff_snap,
        shared_only=(frozen is not None),
        state_base=state_base,
        frozen=frozen,
    )
    snap_sha = str(manifest.get("snapshot_sha") or eff_snap or "unknown")
    entries = visible_entries_for_profile(manifest, profile=profile, frozen=frozen)

    matched, misses = lookup_entries(entries, queries)
    if misses:
        raise LookupError(f"No matching memory entry for: {misses}")

    receipt_items = [
        {"short_key": e.short_key, "uri": e.uri, "title": e.title}
        for e in matched
    ]
    raw_cobj_gen = str(cobj.get("generation_id") or "").strip() if (cobj and cobj_compatible) else ""
    cobj_gen = raw_cobj_gen if _GEN_HEX12_RE.fullmatch(raw_cobj_gen) else ""
    explicit_gen = (generation_id or "").strip()
    gid = explicit_gen or cobj_gen or os.environ.get("MEM_GENERATION_ID", "").strip() or snap_sha[:12]
    if cid and (explicit_gen or cobj_compatible or not cobj):
        record_get_receipt(
            conversation_id=cid,
            generation_id=gid,
            entries=receipt_items,
            base=state_base,
        )

    text = render_entry_detail(matched)
    receipt_payload = {
        "snapshot": snap_sha[:12],
        "conversation_id": cid or None,
        "generation_id": gid,
        "keys": [e.short_key for e in matched],
    }
    marker = f"{RECEIPT_MARKER_PREFIX}{json.dumps(receipt_payload, separators=(',', ':'))}{RECEIPT_MARKER_SUFFIX}"
    return {
        "api_version": API_VERSION,
        "snapshot_sha": snap_sha,
        "conversation_id": cid or None,
        "generation_id": gid,
        "matched": [e.to_export_dict() for e in matched],
        "text": text + "\n" + marker + "\n",
        "receipt": receipt_payload,
    }


def extract_receipt_from_tool_output(output_text: str) -> dict[str, Any] | None:
    """Parse structured `mem get` receipt marker emitted into tool output."""
    m = RECEIPT_MARKER_RE.search(output_text or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_reloaded_entries_section(
    *,
    conversation_id: str,
    generation_id: str,
    snapshot_sha: str,
    profile: str | None = None,
    repo_root: Path | str | None = None,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> str:
    """Re-inject previously loaded on-demand entries for `(conversation_id, generation_id)` after compaction."""
    loaded = read_get_receipt(
        conversation_id=conversation_id,
        generation_id=generation_id,
        base=state_base,
    )
    if not loaded:
        return ""
    keys = [str(item["short_key"]) for item in loaded if item.get("short_key")]
    if not keys:
        return ""
    # Filter against valid visible short keys in snapshot so a stale/bad key never aborts compaction reload (P1-4!)
    manifest = load_published_manifest(
        repo_root=repo_root,
        snapshot_sha=snapshot_sha,
        shared_only=(frozen is not None),
        state_base=state_base,
        frozen=frozen,
    )
    valid_keys = {e.short_key for e in visible_entries_for_profile(manifest, profile=profile, frozen=frozen)}
    filtered_keys = [k for k in keys if k in valid_keys]
    if not filtered_keys:
        return ""
    res = execute_get(
        queries=filtered_keys,
        repo_root=repo_root,
        profile=profile,
        snapshot_sha=snapshot_sha,
        state_base=state_base,
        frozen=frozen,
    )
    return "\n## Previously loaded on-demand entries (preserved across compaction)\n\n" + render_entry_detail(
        [
            Entry(
                uri=d["uri"],
                store=d["store"],
                scope=d["scope"],
                slug=d["slug"],
                sharing=d["sharing"],
                authority=d["authority"],
                title=d["title"],
                when=d["when"],
                body=d["body"],
                rel_path=d["rel_path"],
                cites=tuple(d.get("cites") or ()),
                promoted_from=d.get("promoted_from"),
            )
            for d in res["matched"]
        ]
    )
