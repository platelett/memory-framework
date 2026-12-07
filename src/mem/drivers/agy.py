"""Native `agy` hook driver matching real agy camelCase protocol, mutual exclusion, and verified receipts (P0-6, P1-4)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError
from mem.store.loader import active_frozen_manifest
from mem.store.runtime import (
    conv_state_path,
    load_conv_state,
    save_conv_state,
    state_lock,
)

from .session_engine import MEM_HEADER_RE, evaluate_prompt_injection
from .subagents import bind_child

_MEM_HEADER_RE = MEM_HEADER_RE
_SUBAGENT_PROFILE_RE = re.compile(r"^Memory-Profile:\s*([a-z0-9][a-z0-9_:-]*)\s*$")
_CHILD_CONV_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.IGNORECASE)


def _conversation_state_path(conversation_id: str, base: Path | None = None) -> Path:
    return conv_state_path("agy", conversation_id, base)


def _load_conv_state(conversation_id: str, base: Path | None = None) -> dict[str, Any]:
    return load_conv_state("agy", conversation_id, base)


def _save_conv_state(conversation_id: str, data: dict[str, Any], base: Path | None = None) -> None:
    save_conv_state("agy", conversation_id, data, base)


def _match_agy_injection_header(sys_msg: str) -> tuple[str, str | None] | None:
    """Match our memory header ONLY at the start of a genuine PreInvocation hook systemMessage.

    Rejects background task notifications (`[Message] timestamp=...`) even if their stdout quotes memory headers.
    """
    text = sys_msg.strip()
    if text.startswith("The following is a <SYSTEM_MESSAGE>") and "\n\n<SYSTEM_MESSAGE>\n" in text:
        text = text.split("\n\n<SYSTEM_MESSAGE>\n", 1)[1].lstrip()
    elif text.startswith("<SYSTEM_MESSAGE>\n"):
        text = text[len("<SYSTEM_MESSAGE>\n") :].lstrip()
    hook_prefix = "The following system message was injected by a PreInvocation hook:"
    if text.startswith(hook_prefix):
        text = text[len(hook_prefix) :].lstrip()
    m = _MEM_HEADER_RE.match(text)
    if m:
        return m.group(1), m.group(2)
    return None


def _read_transcript_state(payload: dict[str, Any]) -> tuple[str | None, str | None, set[str], int, bool]:
    """Stream native `transcriptPath` (JSONL) or fallback `transcript_text`.

    Returns `(last_prof, last_inj, all_seen_inj_ids, checkpoint_count, has_prior_turns)` so loss of either
    the base Full injection OR any intermediate Delta is detected as compaction, and untracked prior turns
    fail closed under `--frozen-manifest` (audit P0-2, P2-6).
    """
    tpath_raw = payload.get("transcriptPath") or payload.get("transcript_path")
    checkpoints = 0
    last_prof: str | None = None
    last_inj: str | None = None
    seen_injs: set[str] = set()
    has_prior_turns = False

    if isinstance(tpath_raw, str) and tpath_raw.strip():
        tp = Path(tpath_raw)
        if tp.is_file():
            try:
                with open(tp, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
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
                            has_prior_turns = True
                            last_prof = None
                            last_inj = None
                            seen_injs.clear()
                            continue
                        if obj.get("type") in ("USER_INPUT", "PLANNER_RESPONSE") or obj.get("role") in ("user", "assistant"):
                            has_prior_turns = True
                        # Scan ONLY systemMessage steps for our own injection header (prevents prose/task-log forgery!)
                        sys_msg = ""
                        if isinstance(obj.get("systemMessage"), dict):
                            sys_msg = str(obj["systemMessage"].get("systemMessage") or "")
                        elif obj.get("role") == "system" and isinstance(obj.get("text"), str):
                            sys_msg = obj["text"]
                        elif isinstance(obj.get("content"), str) and obj.get("type") == "SYSTEM_MESSAGE":
                            sys_msg = obj["content"]
                        if sys_msg:
                            matched = _match_agy_injection_header(sys_msg)
                            if matched is not None:
                                last_prof, last_inj = matched
                                if last_inj:
                                    seen_injs.add(last_inj)
                return last_prof, last_inj, seen_injs, checkpoints, has_prior_turns
            except OSError:
                pass

    # Fallback for unit tests passing synthetic `transcript_text`
    txt = str(payload.get("transcript_text") or "")
    if txt.strip():
        has_prior_turns = True
    for m in _MEM_HEADER_RE.finditer(txt):
        last_prof, last_inj = m.group(1), m.group(2)
        if last_inj:
            seen_injs.add(last_inj)
    return last_prof, last_inj, seen_injs, checkpoints, has_prior_turns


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

    frozen = (
        frozen_override
        if frozen_override is not None
        else active_frozen_manifest(
            e.get("MEM_FROZEN_MANIFEST") or None,
            expected_outer_sha256=e.get("MEM_FROZEN_SHA256") or None,
        )
    )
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
                        # Shared with mcodex/mclaude; also records the frozen binding a frozen child needs.
                        bind_child(
                            "agy",
                            child_id,
                            profile=prof_choice,
                            workspace=parent_ws,
                            parent_conv=conv_id,
                            parent_state=None,
                            child_seen_injs=set(),
                            child_checkpoints=0,
                            frozen=frozen,
                            state_base=state_base,
                        )
            return {}

        # P1-4: Never trust command stdout markers for receipt recording — `mem get` records receipts directly
        # via its trusted CLI channel into `$MEM_STATE_DIR/receipts/`, immune to stdout forgery!
        return {}

    if event == "PreInvocation":
        seen_prof, seen_inj, seen_injs, checkpoints, has_prior_turns = _read_transcript_state(payload)
        injected = evaluate_prompt_injection(
            client="agy",
            conv_id=conv_id,
            root_conv_id=root_conv_id,
            seen_prof=seen_prof,
            seen_inj=seen_inj,
            seen_injs=seen_injs,
            checkpoints=checkpoints,
            env=e,
            frozen=frozen,
            state_base=state_base,
            has_prior_turns=has_prior_turns,
        )
        if not injected:
            return {}
        # Exact native agy 1.5.22 injection envelope (no `metadata` field!)
        return {"injectSteps": [{"systemMessage": {"systemMessage": injected}}]}

    return {}
