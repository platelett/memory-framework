"""Native `agy` hook driver matching real agy camelCase protocol, mutual exclusion, and verified receipts (P0-6, P1-4)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError
from mem.store.loader import active_frozen_manifest
from mem.store.runtime import pin_session_snapshot, record_get_receipt, refresh_session_pin, state_lock, state_root

from .shared import (
    build_reloaded_entries_section,
    extract_receipt_from_tool_output,
    render_profile_payload,
)

_MEM_HEADER_RE = re.compile(r"# Workspace memory - profile `([^`]+)`(?: \(injection ([0-9a-f]+)\))?")
_SUBAGENT_PROFILE_RE = re.compile(r"^Memory-(?:Profile|Task):\s*([a-z0-9][a-z0-9_:-]*)\s*$")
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


def _read_transcript_state(payload: dict[str, Any]) -> tuple[str | None, str | None, int]:
    """Read native `transcriptPath` (JSONL) or fallback `transcript_text`, returning `(profile, inj_id, checkpoint_count)`."""
    tpath_raw = payload.get("transcriptPath") or payload.get("transcript_path")
    checkpoints = 0
    last_prof: str | None = None
    last_inj: str | None = None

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
                        m = _MEM_HEADER_RE.search(sys_msg)
                        if m:
                            last_prof, last_inj = m.group(1), m.group(2)
                return last_prof, last_inj, checkpoints
            except OSError:
                pass

    # Fallback for unit tests passing synthetic `transcript_text`
    txt = str(payload.get("transcript_text") or "")
    matches = list(_MEM_HEADER_RE.finditer(txt))
    if matches:
        last = matches[-1]
        last_prof, last_inj = last.group(1), last.group(2)
    return last_prof, last_inj, checkpoints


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
                                f"`Memory-Profile: <profile>` (or `Memory-Task: <profile>`)."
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
                    for child_id, prof_choice in zip(children, assigned_list):
                        with state_lock(f"agy_conv:{child_id}", base=state_base):
                            ch = _load_conv_state(child_id, state_base)
                            ch["profile"] = prof_choice
                            _save_conv_state(child_id, ch, state_base)
            return {}

        # Strict receipt verification: require run_command invoking `mem `, exact snapshot, exact generation, AND exact conversation_id (P1-4!)
        if tool_name != "run_command":
            return {}
        cmd_line = str(tool_args.get("CommandLine") or "")
        if "mem " not in cmd_line and not cmd_line.strip().startswith("mem"):
            return {}

        receipt = extract_receipt_from_tool_output(result_text)
        if receipt and receipt.get("keys"):
            with state_lock(f"agy_conv:{conv_id}", base=state_base):
                cstate = _load_conv_state(conv_id, state_base)
            expected_snap = str(cstate.get("snapshot_sha") or "")[:12]
            expected_gen = str(cstate.get("generation_id") or "")
            rec_snap = str(receipt.get("snapshot") or "")
            rec_gen = str(receipt.get("generation_id") or "")
            rec_cid = receipt.get("conversation_id")
            if not expected_snap or rec_snap != expected_snap:
                return {}
            if not expected_gen or rec_gen != expected_gen:
                return {}
            if rec_cid != conv_id:
                return {}
            items = [{"short_key": str(k)} for k in receipt["keys"]]
            record_get_receipt(
                conversation_id=conv_id,
                generation_id=expected_gen,
                entries=items,
                base=state_base,
            )
        return {}

    if event == "PreInvocation":
        with state_lock(f"agy_conv:{conv_id}", base=state_base):
            cstate = _load_conv_state(conv_id, state_base)
            profile = str(cstate.get("profile") or (default_profile if conv_id == root_conv_id else "none"))
            if profile == "none":
                return {}

            seen_prof, seen_inj, checkpoints = _read_transcript_state(payload)
            expected_inj = cstate.get("injection_id")
            prev_checkpoints = int(cstate.get("checkpoints") or 0)
            compacted = bool(expected_inj and (seen_inj != expected_inj or checkpoints > prev_checkpoints))

            if expected_inj and not compacted and seen_prof == profile:
                # Renew live session heartbeat on every turn so remote NFS pins never silently expire (P1-1!)
                if frozen is None and workspace:
                    refresh_session_pin(f"agy-{conv_id}", base=state_base)
                return {}

            snap_sha = cstate.get("snapshot_sha") or (e.get("MEM_SNAPSHOT") or None)
            inj_id = hashlib.sha256(
                f"{conv_id}\0{profile}\0{snap_sha or 'new'}\0{checkpoints}".encode("utf-8")
            ).hexdigest()[:12]
            existing_gen = str(cstate.get("generation_id") or "")
            if frozen is None and workspace:
                with state_lock("gc_snapshots", base=state_base):
                    probe_snap = snap_sha or render_profile_payload(
                        repo_root=workspace, profile=profile, shared_only=False, state_base=state_base, require_fresh=True
                    )["snapshot_sha"]
                    gen_id = existing_gen or hashlib.sha256(f"{conv_id}\0{probe_snap}\0{profile}".encode("utf-8")).hexdigest()[:12]
                    rendered = render_profile_payload(
                        repo_root=workspace,
                        profile=profile,
                        snapshot_sha=probe_snap,
                        shared_only=False,
                        state_base=state_base,
                        frozen=None,
                        require_fresh=True,
                        injection_id=inj_id,
                        conversation_id=conv_id,
                        generation_id=gen_id,
                    )
                    eff_snap = rendered["snapshot_sha"]
                    owner_pid = int(e.get("MEM_OWNER_PID") or os.getppid())
                    pin_session_snapshot(
                        session_id=f"agy-{conv_id}",
                        snapshot_sha=eff_snap,
                        repo_root=Path(workspace),
                        profile=profile,
                        owner_pid=owner_pid,
                        base=state_base,
                    )
            else:
                probe_snap = snap_sha or (frozen.snapshot_sha if frozen is not None else "frozen")
                gen_id = existing_gen or hashlib.sha256(f"{conv_id}\0{probe_snap}\0{profile}".encode("utf-8")).hexdigest()[:12]
                rendered = render_profile_payload(
                    repo_root=workspace,
                    profile=profile,
                    snapshot_sha=snap_sha,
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
                    repo_root=workspace,
                    state_base=state_base,
                    frozen=frozen,
                )

            cstate.update(
                {
                    "conversation_id": conv_id,
                    "profile": profile,
                    "snapshot_sha": eff_snap,
                    "generation_id": gen_id,
                    "injection_id": inj_id,
                    "checkpoints": checkpoints,
                }
            )
            _save_conv_state(conv_id, cstate, state_base)

        full_text = rendered["markdown"] + reloaded
        # Exact native agy 1.5.22 injection envelope (no `metadata` field!)
        return {"injectSteps": [{"systemMessage": {"systemMessage": full_text}}]}

    return {}
