"""Parent-selected subagent memory shared by the Claude Code and Codex hook drivers.

The parent agent names a profile for every subagent it starts (`inherit`, `none`, or a store profile); the hook
that sees the spawn records the choice, and the hook that sees the child start binds the child conversation to it
and injects that profile through the shared session engine. Children are never given memory by default.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from mem.store.publish import load_published_manifest
from mem.store.runtime import load_conv_state, save_conv_state, state_lock

PROFILE_HEADER_RE = re.compile(r"^Memory-Profile:\s*([a-z0-9][a-z0-9_:-]*)\s*$")
RESERVED_CHOICES = ("inherit", "none")

# Keys copied from a parent's state into a forked child whose history already carries the parent's injections.
_SEED_KEYS = (
    "binding_kind",
    "binding_frozen_sha256",
    "frozen_sha256",
    "workspace",
    "profile",
    "snapshot_sha",
    "snapshot_ts",
    "generation_id",
    "injection_id",
    "active_injections",
    "compaction_seq",
)


def profile_from_prompt(prompt: str) -> str | None:
    """Return the profile named on the first line of a subagent prompt (`Memory-Profile: <profile>`)."""
    lines = prompt.splitlines()
    first = lines[0].strip() if lines else ""
    m = PROFILE_HEADER_RE.match(first)
    return m.group(1) if m else None


def own_profile(cstate: dict[str, Any], *, is_root: bool, default_profile: str) -> str:
    """The profile a conversation runs with (what `inherit` resolves to)."""
    return str(cstate.get("profile") or (default_profile if is_root else "none"))


def available_profiles(
    cstate: dict[str, Any],
    *,
    workspace: str | None,
    frozen: Any | None,
    state_base: Path | None = None,
) -> list[str]:
    """Profiles a subagent may be given, from the spawner's pinned snapshot (empty if it cannot be read)."""
    if frozen is not None:
        return sorted(frozen.allowed_profiles)
    ws = str(cstate.get("workspace") or workspace or "").strip()
    if not ws:
        return []
    try:
        manifest = load_published_manifest(
            repo_root=ws,
            snapshot_sha=str(cstate.get("snapshot_sha") or "").strip() or None,
            shared_only=False,
            state_base=state_base,
        )
    except Exception:
        return []
    return sorted(str(p) for p in (manifest.get("profiles") or {}))


def resolve_choice(
    chosen: str,
    *,
    own: str,
    known: list[str],
    frozen: Any | None,
) -> tuple[str | None, str | None]:
    """Resolve a parent's choice to a concrete profile. Returns `(profile, None)` or `(None, deny_reason)`."""
    profile = own if chosen == "inherit" else chosen
    if frozen is not None and profile not in frozen.allowed_profiles:
        return None, f"Profile `{profile}` is forbidden by the frozen manifest."
    if profile != "none" and known and profile not in known:
        return None, f"Unknown profile `{profile}`. Choose one of: {choices_text(known)}."
    return profile, None


def choices_text(known: list[str]) -> str:
    return ", ".join(f"`{p}`" for p in (*RESERVED_CHOICES, *[k for k in known if k not in RESERVED_CHOICES]))


def bind_child(
    client: str,
    child_conv: str,
    *,
    profile: str,
    workspace: str | None,
    parent_conv: str,
    parent_state: dict[str, Any] | None,
    child_seen_injs: set[str],
    child_checkpoints: int,
    frozen: Any | None,
    state_base: Path | None = None,
) -> None:
    """Bind a new child conversation to the profile its parent chose.

    A forked child (its transcript already carries the parent's whole injection chain) running the parent's own
    profile starts from the parent's state, so the engine sends it nothing or a Delta instead of a duplicate Full.
    """
    with state_lock(f"{client}_conv:{child_conv}", base=state_base):
        child: dict[str, Any] = {}
        parent_chain = (parent_state or {}).get("active_injections") or []
        if (
            parent_state
            and parent_state.get("profile") == profile
            and parent_state.get("injection_id")
            and isinstance(parent_chain, list)
            and parent_chain
            and all(i in child_seen_injs for i in parent_chain)
        ):
            child = {k: parent_state[k] for k in _SEED_KEYS if k in parent_state}
            child["checkpoints"] = child_checkpoints
        child["conversation_id"] = child_conv
        child["parent_conversation_id"] = parent_conv
        child["profile"] = profile
        if frozen is not None:
            child["binding_kind"] = "frozen"
            child["binding_frozen_sha256"] = frozen.outer_file_sha256
            child["frozen_sha256"] = frozen.outer_file_sha256
        else:
            child.setdefault("binding_kind", "live")
            if workspace:
                child["workspace"] = workspace
        save_conv_state(client, child_conv, child, state_base)


def load_parent_state(client: str, conv_id: str, state_base: Path | None = None) -> dict[str, Any]:
    with state_lock(f"{client}_conv:{conv_id}", base=state_base):
        return load_conv_state(client, conv_id, state_base)
