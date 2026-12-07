"""Shared stateful prompt-hook engine used by `magy` (`agy`), `mcodex` (`codex`) and `mclaude` (`claude`).

Implements unified v4 semantics across clients:
- Live `mainline` & `readonly`: Full injection on turn 1 / compaction / explicit switch; compact Delta on
  external `mem publish`; silent advance (0-byte echo) on self-authored `mem publish` or empty diff.
- `/resume`: preserves prior `(workspace, profile)` by default; switches only on explicit `MEM_EXPLICIT_PROFILE=1`.
- `frozen`: strictly pinned to immutable frozen bundle, fail-closed on live/mismatched/untracked resume
  (validated BEFORE any state mutation!), zero live fs access.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError
from mem.store.publish import latest_profile_snapshot_sha
from mem.store.runtime import (
    is_self_authored_transition,
    load_conv_state,
    pin_session_snapshot,
    refresh_session_pin,
    save_conv_state,
    state_lock,
    unpin_session_snapshot,
)

from .shared import (
    build_reloaded_entries_section,
    render_delta_payload,
    render_profile_payload,
)

MEM_HEADER_RE = re.compile(r"# Workspace memory(?: delta)? - profile `([^`]+)`(?: \(injection ([0-9a-f]+)\))?")
_HEX12_RE = re.compile(r"^[0-9a-f]{12}$")


def _safe_generation_id(existing: Any, conv_id: str, snap_key: str, profile: str) -> str:
    """Validate saved `generation_id` against strict 12-hex format before embedding in `mem get` hints (audit P1-1)."""
    if isinstance(existing, str) and _HEX12_RE.fullmatch(existing):
        return existing
    return hashlib.sha256(f"{conv_id}\0{snap_key}\0{profile}".encode("utf-8")).hexdigest()[:12]


def mark_compacted_pending(
    client: str,
    conversation_id: str,
    *,
    state_base: Path | None = None,
    seen_checkpoints: int | None = None,
    seen_injs_after_compact: set[str] | None = None,
) -> None:
    """Mark a conversation as freshly compacted (idempotent if `SessionStart(compact)` already recovered it)."""
    with state_lock(f"{client}_conv:{conversation_id}", base=state_base):
        cstate = load_conv_state(client, conversation_id, state_base)
        if not cstate:
            return
        # If compaction was already recovered (e.g. `SessionStart(compact)` already wrote the post-compact Full
        # injection into the rollout at the same checkpoint), do NOT trigger a duplicate re-injection (audit P2-2).
        if (
            seen_checkpoints is not None
            and seen_injs_after_compact is not None
            and int(cstate.get("checkpoints") or 0) == seen_checkpoints
            and cstate.get("injection_id")
            and cstate.get("injection_id") in seen_injs_after_compact
        ):
            return
        cstate["compacted_pending"] = True
        save_conv_state(client, conversation_id, cstate, state_base)


def _validate_frozen_binding_before_mutation(
    cstate: dict[str, Any],
    *,
    frozen: Any,
    has_prior_history: bool,
) -> None:
    """Validate immutable frozen session binding BEFORE any explicit-override or state mutation (audit P0-2)."""
    has_existing_record = bool(
        cstate.get("binding_kind")
        or cstate.get("profile")
        or cstate.get("workspace")
        or cstate.get("injection_id")
        or cstate.get("frozen_sha256")
        or cstate.get("conversation_id")
    )
    if has_existing_record:
        bkind = cstate.get("binding_kind")
        bsha = cstate.get("binding_frozen_sha256") or cstate.get("frozen_sha256")
        # Pre-upgrade sidecar compatibility: only treated as frozen if frozen_sha256 matches AND no live workspace
        is_matching_frozen = (
            (bkind == "frozen" and bsha == frozen.outer_file_sha256)
            or (bkind is None and bsha == frozen.outer_file_sha256 and not cstate.get("workspace"))
        )
        if not is_matching_frozen:
            raise FrozenPolicyError(
                "Refusing to resume a live or mismatched conversation under --frozen-manifest; "
                "start a fresh frozen conversation."
            )
    elif has_prior_history:
        # Missing/cleared sidecar yet transcript already carries prior history -> fail closed!
        raise FrozenPolicyError(
            "Refusing to resume an untracked conversation with prior history under --frozen-manifest; "
            "start a fresh frozen conversation."
        )


def evaluate_prompt_injection(
    *,
    client: str,
    conv_id: str,
    root_conv_id: str,
    seen_prof: str | None,
    seen_inj: str | None,
    seen_injs: set[str],
    checkpoints: int,
    env: dict[str, str],
    frozen: Any | None = None,
    state_base: Path | None = None,
    force_compacted: bool = False,
    has_prior_turns: bool = False,
) -> str | None:
    """Evaluate what memory text (Full, Delta, or None) to inject before a model prompt turn."""
    workspace = (env.get("MEM_WORKSPACE") or "").strip() or None
    default_profile = (env.get("MEM_PROFILE") or "").strip() or (frozen.profile if frozen else "all-lazy")
    launch_nonce = (env.get("MEM_LAUNCH_NONCE") or "").strip()
    explicit_override = env.get("MEM_EXPLICIT_PROFILE") == "1"
    owner_pid = int(env.get("MEM_OWNER_PID") or os.getppid())
    pin_sid = f"{client}-{conv_id}"

    with state_lock(f"{client}_conv:{conv_id}", base=state_base):
        cstate = load_conv_state(client, conv_id, state_base)

        # P0-2: Validate frozen binding BEFORE ANY explicit-override or state mutation!
        if frozen is not None:
            has_prior_history = bool(has_prior_turns or seen_prof or seen_inj or seen_injs or checkpoints > 0)
            _validate_frozen_binding_before_mutation(
                cstate,
                frozen=frozen,
                has_prior_history=has_prior_history,
            )

        nonce_changed = bool(launch_nonce and cstate.get("launch_nonce") != launch_nonce)

        existing_profile = cstate.get("profile")
        existing_ws = cstate.get("workspace")
        if conv_id == root_conv_id and existing_profile:
            if explicit_override and nonce_changed:
                if frozen is not None and default_profile not in frozen.allowed_profiles:
                    raise FrozenPolicyError(
                        f"Conversation profile {default_profile!r} is forbidden by frozen manifest "
                        f"(allowed: {sorted(frozen.allowed_profiles)})"
                    )
                target_ws = None if frozen is not None else workspace
                cstate["launch_nonce"] = launch_nonce
                if existing_profile != default_profile or (frozen is None and target_ws and existing_ws != target_ws):
                    cstate["profile"] = default_profile
                    cstate["workspace"] = target_ws
                    cstate["snapshot_sha"] = None if frozen is None else frozen.snapshot_sha
                    cstate["frozen_sha256"] = frozen.outer_file_sha256 if frozen is not None else None
                    cstate["generation_id"] = None
                    cstate["injection_id"] = None
                    cstate["active_injections"] = []
                    cstate["compacted_pending"] = False
                save_conv_state(client, conv_id, cstate, state_base)
            elif nonce_changed:
                cstate["launch_nonce"] = launch_nonce
                save_conv_state(client, conv_id, cstate, state_base)
        elif conv_id == root_conv_id and not existing_profile and launch_nonce:
            cstate["launch_nonce"] = launch_nonce

        profile = str(cstate.get("profile") or (default_profile if conv_id == root_conv_id else "none"))
        if frozen is not None and profile not in frozen.allowed_profiles:
            raise FrozenPolicyError(
                f"Conversation profile {profile!r} is forbidden by frozen manifest "
                f"(allowed: {sorted(frozen.allowed_profiles)})"
            )

        if profile == "none":
            if frozen is None:
                old_ws = cstate.get("workspace") or workspace
                unpin_session_snapshot(
                    pin_sid,
                    repo_root=Path(old_ws) if (old_ws and Path(old_ws).is_dir()) else None,
                    base=state_base,
                )
                if workspace:
                    cstate["workspace"] = cstate.get("workspace") or workspace
                cstate.setdefault("binding_kind", "live")
            else:
                cstate["binding_kind"] = "frozen"
                cstate["binding_frozen_sha256"] = frozen.outer_file_sha256
                cstate["frozen_sha256"] = frozen.outer_file_sha256
            cstate["conversation_id"] = conv_id
            cstate["profile"] = "none"
            cstate["snapshot_sha"] = None
            cstate["injection_id"] = None
            cstate["active_injections"] = []
            cstate["compacted_pending"] = False
            save_conv_state(client, conv_id, cstate, state_base)
            return None

        eff_workspace: str | None = None
        if frozen is None:
            saved_ws = str(cstate.get("workspace") or "").strip()
            if saved_ws:
                if not (Path(saved_ws) / ".memory" / "memory.toml").is_file():
                    raise PublishError(
                        f"Saved conversation workspace is unavailable or not a v4 store: {saved_ws}"
                    )
                eff_workspace = saved_ws
            elif workspace:
                eff_workspace = workspace
                if existing_profile and not saved_ws:
                    cstate["snapshot_sha"] = None
                    cstate["injection_id"] = None
                    cstate["active_injections"] = []

        expected_inj = cstate.get("injection_id")
        active_injs = cstate.get("active_injections")
        if not isinstance(active_injs, list) or not active_injs:
            active_injs = [expected_inj] if expected_inj else []
        prev_checkpoints = int(cstate.get("checkpoints") or 0)
        all_chain_present = bool(active_injs) and all(iid in seen_injs for iid in active_injs)
        compacted_flag = bool(force_compacted or cstate.get("compacted_pending"))
        compacted = bool(
            expected_inj
            and (compacted_flag or not all_chain_present or seen_inj != expected_inj or checkpoints > prev_checkpoints)
        )
        already_injected = bool(expected_inj and not compacted and seen_prof == profile)
        compaction_seq = int(cstate.get("compaction_seq") or 0) + (1 if compacted else 0)

        # 1. Live stores (BOTH `mainline` and `readonly`; NEVER `frozen`)
        if frozen is None and eff_workspace:
            ws_path = Path(eff_workspace)
            prev_snap = str(cstate.get("snapshot_sha") or "").strip() or None
            prev_snap_ts = float(cstate.get("snapshot_ts") or 0.0)
            with state_lock("gc_snapshots", base=state_base):
                latest_snap = latest_profile_snapshot_sha(ws_path, profile, state_base=state_base)
                if not latest_snap:
                    latest_snap = render_profile_payload(
                        repo_root=ws_path,
                        profile=profile,
                        shared_only=False,
                        state_base=state_base,
                        require_fresh=True,
                    )["snapshot_sha"]

                # Case A: Unchanged snapshot -> heartbeat/re-pin & 0 bytes!
                if already_injected and prev_snap == latest_snap:
                    if nonce_changed or not refresh_session_pin(pin_sid, base=state_base):
                        pin_session_snapshot(
                            session_id=pin_sid,
                            snapshot_sha=latest_snap,
                            repo_root=ws_path,
                            profile=profile,
                            owner_pid=owner_pid,
                            base=state_base,
                        )
                    return None

                # Case B: Snapshot advanced while uncompacted -> self-author skip OR compact Delta!
                if already_injected and prev_snap and latest_snap != prev_snap:
                    if is_self_authored_transition(
                        repo_root=ws_path,
                        from_sha=prev_snap,
                        to_sha=latest_snap,
                        conversation_id=conv_id,
                        min_ts=prev_snap_ts,
                        base=state_base,
                    ):
                        pin_session_snapshot(
                            session_id=pin_sid,
                            snapshot_sha=latest_snap,
                            repo_root=ws_path,
                            profile=profile,
                            owner_pid=owner_pid,
                            base=state_base,
                        )
                        cstate["snapshot_sha"] = latest_snap
                        cstate["snapshot_ts"] = time.time()
                        cstate["workspace"] = eff_workspace
                        save_conv_state(client, conv_id, cstate, state_base)
                        return None

                    delta_inj_id = hashlib.sha256(
                        f"{conv_id}\0{profile}\0delta\0{prev_snap}\0{latest_snap}\0{checkpoints}\0{compaction_seq}".encode("utf-8")
                    ).hexdigest()[:12]
                    gen_id = _safe_generation_id(cstate.get("generation_id"), conv_id, latest_snap, profile)
                    try:
                        delta_res = render_delta_payload(
                            repo_root=ws_path,
                            profile=profile,
                            old_snapshot_sha=prev_snap,
                            new_snapshot_sha=latest_snap,
                            state_base=state_base,
                            injection_id=delta_inj_id,
                            conversation_id=conv_id,
                            generation_id=gen_id,
                        )
                    except PublishError:
                        delta_res = None

                    if delta_res is not None:
                        pin_session_snapshot(
                            session_id=pin_sid,
                            snapshot_sha=latest_snap,
                            repo_root=ws_path,
                            profile=profile,
                            owner_pid=owner_pid,
                            base=state_base,
                        )
                        cstate["snapshot_sha"] = latest_snap
                        cstate["snapshot_ts"] = time.time()
                        cstate["workspace"] = eff_workspace
                        cstate["generation_id"] = gen_id
                        if not delta_res["markdown"]:
                            save_conv_state(client, conv_id, cstate, state_base)
                            return None
                        cstate["injection_id"] = delta_inj_id
                        cstate["active_injections"] = [*active_injs, delta_inj_id]
                        cstate["checkpoints"] = checkpoints
                        cstate["compacted_pending"] = False
                        save_conv_state(client, conv_id, cstate, state_base)
                        return str(delta_res["markdown"])

                # Case C: Fresh session, compacted (consolidates onto latest!), explicit switch, or old snapshot GC'd -> Full!
                inj_id = hashlib.sha256(
                    f"{conv_id}\0{profile}\0{latest_snap}\0{checkpoints}\0{compaction_seq}".encode("utf-8")
                ).hexdigest()[:12]
                gen_id = _safe_generation_id(cstate.get("generation_id"), conv_id, latest_snap, profile)
                rendered = render_profile_payload(
                    repo_root=ws_path,
                    profile=profile,
                    snapshot_sha=latest_snap,
                    shared_only=False,
                    state_base=state_base,
                    frozen=None,
                    require_fresh=True,
                    injection_id=inj_id,
                    conversation_id=conv_id,
                    generation_id=gen_id,
                )
                eff_snap = rendered["snapshot_sha"]
                pin_session_snapshot(
                    session_id=pin_sid,
                    snapshot_sha=eff_snap,
                    repo_root=ws_path,
                    profile=profile,
                    owner_pid=owner_pid,
                    base=state_base,
                )
        else:
            # 2. Frozen mode (Arena / replay): strictly pinned to `frozen.snapshot_sha`, NEVER live delta!
            frozen_matches = (
                frozen is not None
                and cstate.get("snapshot_sha") == frozen.snapshot_sha
                and cstate.get("frozen_sha256") == frozen.outer_file_sha256
            )
            if already_injected and (frozen is None or frozen_matches):
                return None
            probe_snap = (frozen.snapshot_sha if frozen is not None else None) or str(cstate.get("snapshot_sha") or "frozen")
            inj_id = hashlib.sha256(
                f"{conv_id}\0{profile}\0{probe_snap}\0{checkpoints}\0{compaction_seq}".encode("utf-8")
            ).hexdigest()[:12]
            gen_id = _safe_generation_id(cstate.get("generation_id"), conv_id, probe_snap, profile)
            rendered = render_profile_payload(
                repo_root=eff_workspace,
                profile=profile,
                snapshot_sha=None if frozen is not None else probe_snap,
                shared_only=(frozen is not None),
                state_base=state_base,
                frozen=frozen,
                require_fresh=True,
                injection_id=inj_id,
                conversation_id=conv_id,
                generation_id=gen_id,
            )
            eff_snap = rendered["snapshot_sha"]

        reloaded = ""
        if compacted:
            reloaded = build_reloaded_entries_section(
                conversation_id=conv_id,
                generation_id=gen_id,
                snapshot_sha=eff_snap,
                profile=profile,
                repo_root=eff_workspace,
                state_base=state_base,
                frozen=frozen,
            )

        cstate.update(
            {
                "conversation_id": conv_id,
                "binding_kind": "frozen" if frozen is not None else "live",
                "binding_frozen_sha256": frozen.outer_file_sha256 if frozen is not None else None,
                "workspace": eff_workspace,
                "profile": profile,
                "snapshot_sha": eff_snap,
                "snapshot_ts": time.time(),
                "frozen_sha256": frozen.outer_file_sha256 if frozen is not None else None,
                "generation_id": gen_id,
                "injection_id": inj_id,
                "active_injections": [inj_id],
                "checkpoints": checkpoints,
                "compaction_seq": compaction_seq,
                "compacted_pending": False,
            }
        )
        save_conv_state(client, conv_id, cstate, state_base)

    full_text = rendered["markdown"] + reloaded
    return full_text if full_text.strip() else None
