"""Native `agy` hook driver matching real agy camelCase protocol, mutual exclusion, and verified receipts (P0-6, P1-4)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError
from mem.store.loader import active_frozen_manifest
from mem.store.publish import latest_profile_snapshot_sha
from mem.store.runtime import (
    is_self_authored_transition,
    pin_session_snapshot,
    record_get_receipt,
    refresh_session_pin,
    state_lock,
    state_root,
    unpin_session_snapshot,
)

from .shared import (
    build_reloaded_entries_section,
    extract_receipt_from_tool_output,
    render_delta_payload,
    render_profile_payload,
)

_MEM_HEADER_RE = re.compile(r"# Workspace memory(?: delta)? - profile `([^`]+)`(?: \(injection ([0-9a-f]+)\))?")
_SUBAGENT_PROFILE_RE = re.compile(r"^Memory-Profile:\s*([a-z0-9][a-z0-9_:-]*)\s*$")
_CHILD_CONV_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.IGNORECASE)


def _conversation_state_path(conversation_id: str, base: Path | None = None) -> Path:
    safe = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]
    return (base or state_root()) / "agy_conversations" / f"{safe}.json"


def _load_conv_state(conversation_id: str, base: Path | None = None) -> dict[str, Any]:
    p = _conversation_state_path(conversation_id, base)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_conv_state(conversation_id: str, data: dict[str, Any], base: Path | None = None) -> None:
    p = _conversation_state_path(conversation_id, base)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _read_transcript_state(payload: dict[str, Any]) -> tuple[str | None, str | None, set[str], int]:
    """Read native `transcriptPath` (JSONL) or fallback `transcript_text`.

    Returns `(last_prof, last_inj, all_seen_inj_ids, checkpoint_count)` so loss of either the base Full
    injection OR any intermediate Delta is always detected as truncation/compaction (audit P1).
    """
    tpath_raw = payload.get("transcriptPath") or payload.get("transcript_path")
    checkpoints = 0
    last_prof: str | None = None
    last_inj: str | None = None
    seen_injs: set[str] = set()

    if isinstance(tpath_raw, str) and tpath_raw.strip():
        tp = Path(tpath_raw)
        if tp.is_file():
            try:
                for line in tp.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("type") == "CHECKPOINT" or obj.get("checkpoint"):
                        checkpoints += 1
                    # Scan ONLY systemMessage steps for our own injection header (prevents prose forgery!)
                    sys_msg = ""
                    if isinstance(obj.get("systemMessage"), dict):
                        sys_msg = str(obj["systemMessage"].get("systemMessage") or "")
                    elif obj.get("role") == "system" and isinstance(obj.get("text"), str):
                        sys_msg = obj["text"]
                    elif isinstance(obj.get("content"), str) and obj.get("type") == "SYSTEM_MESSAGE":
                        sys_msg = obj["content"]
                    if sys_msg:
                        for m in _MEM_HEADER_RE.finditer(sys_msg):
                            last_prof, last_inj = m.group(1), m.group(2)
                            if last_inj:
                                seen_injs.add(last_inj)
                return last_prof, last_inj, seen_injs, checkpoints
            except OSError:
                pass

    # Fallback for unit tests passing synthetic `transcript_text`
    txt = str(payload.get("transcript_text") or "")
    for m in _MEM_HEADER_RE.finditer(txt):
        last_prof, last_inj = m.group(1), m.group(2)
        if last_inj:
            seen_injs.add(last_inj)
    return last_prof, last_inj, seen_injs, checkpoints


def _extract_tool_call(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Extract `(tool_name, call_id, tool_args)` supporting both native `toolCall` and flat test shape."""
    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        name = str(tc.get("name") or "")
        cid = str(tc.get("id") or "")
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        return name, cid, args
    name = str(payload.get("tool_name") or "")
    cid = str(payload.get("tool_call_id") or "")
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    return name, cid, args


def _neutral_response(event: str) -> dict[str, Any]:
    return {"decision": "allow"} if event == "PreToolUse" else {}


def _extract_subagent_prompts(tool_args: dict[str, Any]) -> list[str]:
    """Extract all prompts from both single `Prompt` and native batched `Subagents` list (P0-6)."""
    prompts: list[str] = []
    if isinstance(tool_args.get("Prompt"), str) and tool_args["Prompt"].strip():
        prompts.append(tool_args["Prompt"])
    subagents = tool_args.get("Subagents") or tool_args.get("subagents")
    if isinstance(subagents, list):
        for item in subagents:
            if isinstance(item, dict) and isinstance(item.get("Prompt"), str):
                prompts.append(item["Prompt"])
    return prompts


def handle_agy_hook(
    event: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_base: Path | None = None,
    frozen_override: Any | None = None,
) -> dict[str, Any]:
    """Handle one native `agy` hook event when `MEM_AGY_HOOKS=1` (mutual exclusion with v3 `MEMORY_AGY_HOOKS=1`, P0-6)."""
    e = env if env is not None else dict(os.environ)
    if e.get("MEM_AGY_HOOKS") != "1":
        return _neutral_response(event)

    # Hard mutual exclusion: refuse dual v3 + v4 hook activation (P0-6!)
    if e.get("MEMORY_AGY_HOOKS") == "1":
        raise FrozenPolicyError(
            "Both MEM_AGY_HOOKS=1 (v4) and MEMORY_AGY_HOOKS=1 (v3) are set; select exactly one hook generation"
        )

    frozen = frozen_override if frozen_override is not None else active_frozen_manifest(e.get("MEM_FROZEN_MANIFEST") or None)
    workspace = e.get("MEM_WORKSPACE", "").strip() or None
    default_profile = e.get("MEM_PROFILE", "").strip() or (frozen.profile if frozen else "all-lazy")
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or "default")
    root_conv_id = str(payload.get("rootConversationId") or payload.get("root_conversation_id") or conv_id)

    if event == "PreToolUse":
        tool_name, call_id, tool_args = _extract_tool_call(payload)
        if tool_name == "invoke_subagent":
            prompts = _extract_subagent_prompts(tool_args)
            if not prompts:
                return {
                    "decision": "deny",
                    "reason": "Memory Framework v4: invoke_subagent call has no Prompt.",
                }
            selected: list[str] = []
            with state_lock(f"agy_conv:{conv_id}", base=state_base):
                cstate = _load_conv_state(conv_id, state_base)
                own_profile = str(cstate.get("profile") or (default_profile if conv_id == root_conv_id else "none"))
                for idx, prompt in enumerate(prompts, 1):
                    first_line = prompt.splitlines()[0].strip() if prompt.splitlines() else ""
                    m = _SUBAGENT_PROFILE_RE.match(first_line)
                    if not m:
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Memory Framework v4: Subagent {idx} `Prompt` must start with "
                                "`Memory-Profile: <profile>`."
                            ),
                        }
                    chosen = m.group(1)
                    if chosen == "inherit":
                        chosen = own_profile
                    if frozen is not None and chosen not in frozen.allowed_profiles:
                        return {
                            "decision": "deny",
                            "reason": f"Memory Framework v4: Profile `{chosen}` (subagent {idx}) is forbidden by frozen manifest.",
                        }
                    selected.append(chosen)
                if call_id:
                    pending = cstate.setdefault("pending_subagents", {})
                    pending[call_id] = selected
                    for old_k in list(pending)[:-32]:
                        pending.pop(old_k, None)
                    _save_conv_state(conv_id, cstate, state_base)
        return {"decision": "allow"}

    if event == "PostToolUse":
        tool_name, call_id, tool_args = _extract_tool_call(payload)
        if payload.get("error"):
            return {}
        result_text = str(payload.get("result") if "result" in payload else (payload.get("tool_output") or ""))

        if tool_name == "invoke_subagent" and call_id:
            with state_lock(f"agy_conv:{conv_id}", base=state_base):
                cstate = _load_conv_state(conv_id, state_base)
                pending = cstate.get("pending_subagents")
                assigned_list = pending.pop(call_id, None) if isinstance(pending, dict) else None
                if assigned_list:
                    _save_conv_state(conv_id, cstate, state_base)
            if isinstance(assigned_list, str):
                assigned_list = [assigned_list]
            if isinstance(assigned_list, list) and assigned_list:
                children = list(dict.fromkeys(m.lower() for m in _CHILD_CONV_RE.findall(result_text)))
                if len(children) != len(assigned_list) and len(set(assigned_list)) == 1:
                    assigned_list = assigned_list[:1] * len(children)
                if len(children) == len(assigned_list):
                    parent_ws = cstate.get("workspace") or workspace
                    for child_id, prof_choice in zip(children, assigned_list):
                        with state_lock(f"agy_conv:{child_id}", base=state_base):
                            ch = _load_conv_state(child_id, state_base)
                            ch["profile"] = prof_choice
                            if parent_ws and frozen is None:
                                ch["workspace"] = parent_ws
                            _save_conv_state(child_id, ch, state_base)
            return {}

        # P1-4: Never trust command stdout markers for receipt recording — `mem get` records receipts directly
        # via its trusted CLI channel into `$MEM_STATE_DIR/receipts/`, immune to stdout forgery!
        return {}

    if event == "PreInvocation":
        with state_lock(f"agy_conv:{conv_id}", base=state_base):
            cstate = _load_conv_state(conv_id, state_base)
            launch_nonce = (e.get("MEM_LAUNCH_NONCE") or "").strip()
            explicit_override = e.get("MEM_EXPLICIT_PROFILE") == "1"
            owner_pid = int(e.get("MEM_OWNER_PID") or os.getppid())
            nonce_changed = bool(launch_nonce and cstate.get("launch_nonce") != launch_nonce)

            # Determine effective `(workspace, profile)` for this conversation:
            # - Interactive `/resume` preserves existing `(workspace, profile)` by default.
            # - Explicit CLI `--profile` (`MEM_EXPLICIT_PROFILE=1`) on a fresh launch reconciles `(workspace, profile)`.
            existing_profile = cstate.get("profile")
            existing_ws = cstate.get("workspace")
            if conv_id == root_conv_id and existing_profile:
                if explicit_override and nonce_changed:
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
                    _save_conv_state(conv_id, cstate, state_base)
                elif nonce_changed:
                    cstate["launch_nonce"] = launch_nonce
                    _save_conv_state(conv_id, cstate, state_base)
            elif conv_id == root_conv_id and not existing_profile and launch_nonce:
                cstate["launch_nonce"] = launch_nonce

            profile = str(cstate.get("profile") or (default_profile if conv_id == root_conv_id else "none"))
            if frozen is not None:
                if profile not in frozen.allowed_profiles:
                    raise FrozenPolicyError(
                        f"Conversation profile {profile!r} is forbidden by frozen manifest "
                        f"(allowed: {sorted(frozen.allowed_profiles)})"
                    )
                # Refuse resuming a conversation already polluted by live or a different frozen bundle (P1!)
                if cstate.get("injection_id") and cstate.get("frozen_sha256") != frozen.outer_file_sha256:
                    raise FrozenPolicyError(
                        "Refusing to resume a live or mismatched conversation under --frozen-manifest; "
                        "start a fresh frozen conversation."
                    )
            if profile == "none":
                if frozen is None:
                    old_ws = cstate.get("workspace") or workspace
                    unpin_session_snapshot(
                        f"agy-{conv_id}",
                        repo_root=Path(old_ws) if (old_ws and Path(old_ws).is_dir()) else None,
                        base=state_base,
                    )
                    if workspace:
                        cstate["workspace"] = cstate.get("workspace") or workspace
                else:
                    cstate["frozen_sha256"] = frozen.outer_file_sha256
                cstate["profile"] = "none"
                cstate["snapshot_sha"] = None
                cstate["injection_id"] = None
                cstate["active_injections"] = []
                _save_conv_state(conv_id, cstate, state_base)
                return {}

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
                    # Pre-diff legacy cstate without saved workspace: never diff an unknown old workspace against launcher workspace!
                    if existing_profile and not saved_ws:
                        cstate["snapshot_sha"] = None
                        cstate["injection_id"] = None
                        cstate["active_injections"] = []

            seen_prof, seen_inj, seen_injs, checkpoints = _read_transcript_state(payload)
            expected_inj = cstate.get("injection_id")
            active_injs = cstate.get("active_injections")
            if not isinstance(active_injs, list) or not active_injs:
                active_injs = [expected_inj] if expected_inj else []
            prev_checkpoints = int(cstate.get("checkpoints") or 0)
            all_chain_present = bool(active_injs) and all(iid in seen_injs for iid in active_injs)
            compacted = bool(expected_inj and (not all_chain_present or seen_inj != expected_inj or checkpoints > prev_checkpoints))
            already_injected = bool(expected_inj and not compacted and seen_prof == profile)

            # 1. Live stores (BOTH `mainline` and `readonly`; NEVER `frozen`): track latest fresh published snapshot.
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

                    # Case A: Already injected, not compacted, snapshot unchanged -> refresh or re-pin with live owner_pid!
                    if already_injected and prev_snap == latest_snap:
                        if nonce_changed or not refresh_session_pin(f"agy-{conv_id}", base=state_base):
                            pin_session_snapshot(
                                session_id=f"agy-{conv_id}",
                                snapshot_sha=latest_snap,
                                repo_root=ws_path,
                                profile=profile,
                                owner_pid=owner_pid,
                                base=state_base,
                            )
                        return {}

                    # Case B: Already injected, not compacted, snapshot advanced -> self-author skip OR compact Delta!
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
                                session_id=f"agy-{conv_id}",
                                snapshot_sha=latest_snap,
                                repo_root=ws_path,
                                profile=profile,
                                owner_pid=owner_pid,
                                base=state_base,
                            )
                            cstate["snapshot_sha"] = latest_snap
                            cstate["snapshot_ts"] = time.time()
                            cstate["workspace"] = eff_workspace
                            _save_conv_state(conv_id, cstate, state_base)
                            return {}

                        delta_inj_id = hashlib.sha256(
                            f"{conv_id}\0{profile}\0delta\0{prev_snap}\0{latest_snap}\0{checkpoints}".encode("utf-8")
                        ).hexdigest()[:12]
                        gen_id = str(cstate.get("generation_id") or "") or hashlib.sha256(
                            f"{conv_id}\0{latest_snap}\0{profile}".encode("utf-8")
                        ).hexdigest()[:12]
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
                            # Old snapshot was GC'd -> fall through to full re-injection of `latest_snap`
                            delta_res = None

                        if delta_res is not None:
                            pin_session_snapshot(
                                session_id=f"agy-{conv_id}",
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
                                # Zero visible diff (entries & write_confirmation identical) -> advance silently!
                                _save_conv_state(conv_id, cstate, state_base)
                                return {}
                            cstate["injection_id"] = delta_inj_id
                            cstate["active_injections"] = [*active_injs, delta_inj_id]
                            cstate["checkpoints"] = checkpoints
                            _save_conv_state(conv_id, cstate, state_base)
                            return {"injectSteps": [{"systemMessage": {"systemMessage": delta_res["markdown"]}}]}

                    # Case C: Fresh session, compacted (consolidates onto latest snapshot!), profile switch,
                    # or old snapshot GC'd -> Full injection of `latest_snap`!
                    inj_id = hashlib.sha256(
                        f"{conv_id}\0{profile}\0{latest_snap}\0{checkpoints}".encode("utf-8")
                    ).hexdigest()[:12]
                    existing_gen = str(cstate.get("generation_id") or "")
                    gen_id = existing_gen or hashlib.sha256(
                        f"{conv_id}\0{latest_snap}\0{profile}".encode("utf-8")
                    ).hexdigest()[:12]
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
                        session_id=f"agy-{conv_id}",
                        snapshot_sha=eff_snap,
                        repo_root=ws_path,
                        profile=profile,
                        owner_pid=owner_pid,
                        base=state_base,
                    )
            else:
                # 2. Frozen mode (Arena / replay): strictly verify saved snapshot & manifest match frozen bundle (P1!)
                frozen_matches = (
                    frozen is not None
                    and cstate.get("snapshot_sha") == frozen.snapshot_sha
                    and cstate.get("frozen_sha256") == frozen.outer_file_sha256
                )
                if already_injected and (frozen is None or frozen_matches):
                    return {}
                probe_snap = (frozen.snapshot_sha if frozen is not None else None) or str(cstate.get("snapshot_sha") or "frozen")
                inj_id = hashlib.sha256(
                    f"{conv_id}\0{profile}\0{probe_snap}\0{checkpoints}".encode("utf-8")
                ).hexdigest()[:12]
                existing_gen = str(cstate.get("generation_id") or "")
                gen_id = existing_gen or hashlib.sha256(
                    f"{conv_id}\0{probe_snap}\0{profile}".encode("utf-8")
                ).hexdigest()[:12]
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
                    "workspace": eff_workspace,
                    "profile": profile,
                    "snapshot_sha": eff_snap,
                    "snapshot_ts": time.time(),
                    "frozen_sha256": frozen.outer_file_sha256 if frozen is not None else None,
                    "generation_id": gen_id,
                    "injection_id": inj_id,
                    "active_injections": [inj_id],
                    "checkpoints": checkpoints,
                }
            )
            _save_conv_state(conv_id, cstate, state_base)

        full_text = rendered["markdown"] + reloaded
        if not full_text.strip():
            return {}
        # Exact native agy 1.5.22 injection envelope (no `metadata` field!)
        return {"injectSteps": [{"systemMessage": {"systemMessage": full_text}}]}

    return {}
