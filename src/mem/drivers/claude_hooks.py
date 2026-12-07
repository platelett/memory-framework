"""Native Claude Code hook driver: the `magy`/`mcodex` session engine for `mclaude`.

`mclaude` starts Claude Code with a session-only plugin (`--plugin-dir`, hooks inert unless `MEM_CLAUDE_HOOKS=1`) and
one session-only subagent type per memory choice (`--agents`: `mem-inherit`, `mem-none`, `mem-<profile>`).
- `UserPromptSubmit`: Full on turn 1 / after compaction / explicit switch, compact Delta on external `mem publish`,
  nothing otherwise, delivered as `additionalContext`.
- `SessionStart` (`compact`): immediate Full re-injection after `/compact` or auto-compaction.
- `PreToolUse` (`Agent`): a call with no `subagent_type` or `general-purpose` is denied with the `mem-*` choices;
  specialized types (`Explore`, `Plan`, the user's own agents) pass and start without memory.
- `SubagentStart`: Claude Code names the started type (`agent_type`), so the child is bound exactly to that profile
  and gets it as `additionalContext`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, MemError
from mem.store.io import atomic_write_text
from mem.store.loader import active_frozen_manifest
from mem.store.runtime import load_conv_state, state_root

from .codex_hooks import resolve_mem_executable
from .session_engine import MEM_HEADER_RE, evaluate_prompt_injection
from .subagents import (
    available_profiles,
    bind_child,
    choice_from_role,
    generic_spawn_problem,
    memory_role_catalog,
    memory_roles_text,
    own_profile,
    resolve_choice,
)

CLAUDE_HOOK_EVENTS = ("UserPromptSubmit", "SessionStart", "PreToolUse", "SubagentStart")
AGENT_TOOL_NAMES = ("Agent", "Task")
AGENT_TOOL_MATCHER = "Agent|Task"
GENERIC_AGENT_TYPES = ("general-purpose",)
MEMORY_AGENT_PROMPT = (
    "You are a subagent: another agent delegated a task to you. Use your tools to complete it fully rather than "
    "describing a plan, and stay within the task. Your final message is all the delegating agent receives, so end "
    "with a concise report of what you did and found, including anything left undone."
)
_INJECTING_EVENTS = ("UserPromptSubmit", "SessionStart", "SubagentStart")


def child_conversation_id(session_id: str, agent_id: str) -> str:
    return f"{session_id}:{agent_id}"


def build_claude_hook_command(event: str, *, mem_bin: str | None = None) -> str:
    """Executable-pinned hook command that is a no-op (`{}`) unless `MEM_CLAUDE_HOOKS=1`."""
    exe = resolve_mem_executable(mem_bin)
    if "'" in exe or "\n" in exe or "\r" in exe:
        raise MemError(f"Unsupported character in mem executable path: {exe!r}")
    safe_exe = exe.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return (
        f'/bin/sh -c \'if [ "${{MEM_CLAUDE_HOOKS:-}}" = "1" ]; then exec "{safe_exe}" hook claude {event}; '
        'else PATH=/usr/bin:/bin cat >/dev/null; printf "%s\\n" "{}"; fi\''
    )


def claude_plugin_files(*, mem_bin: str | None = None) -> dict[str, str]:
    """Files of the session-only Claude Code plugin `mclaude` loads with `--plugin-dir`."""

    def group(event: str, matcher: str | None = None, timeout: int = 120) -> list[dict[str, Any]]:
        g: dict[str, Any] = {"hooks": [{"type": "command", "command": build_claude_hook_command(event, mem_bin=mem_bin), "timeout": timeout}]}
        if matcher is not None:
            g = {"matcher": matcher, **g}
        return [g]

    hooks = {
        "hooks": {
            "UserPromptSubmit": group("UserPromptSubmit"),
            "SessionStart": group("SessionStart", "compact"),
            "PreToolUse": group("PreToolUse", AGENT_TOOL_MATCHER, 60),
            "SubagentStart": group("SubagentStart"),
        }
    }
    manifest = {
        "name": "mem-v4",
        "version": "4.0.0",
        "description": "Memory Framework v4 hooks for mclaude (inert unless MEM_CLAUDE_HOOKS=1).",
    }
    return {
        ".claude-plugin/plugin.json": json.dumps(manifest, indent=2) + "\n",
        "hooks/hooks.json": json.dumps(hooks, indent=2) + "\n",
    }


def prepare_claude_plugin_dir(*, mem_bin: str | None = None, base: Path | None = None) -> Path:
    """Write the plugin into a content-addressed directory under the state root and return it."""
    files = claude_plugin_files(mem_bin=mem_bin)
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    root = (base or state_root()) / "claude_plugin" / digest
    for rel, text in files.items():
        p = root / rel
        if p.is_file() and p.read_text(encoding="utf-8") == text:
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, text, mode=0o644)
    return root


def claude_memory_agents(summaries: list[tuple[str, str]]) -> dict[str, dict[str, str]]:
    """Session-only subagent types (`--agents`), one per memory choice; the memory itself arrives at `SubagentStart`."""
    return {
        role: {"description": desc, "prompt": MEMORY_AGENT_PROMPT, "model": "inherit"}
        for role, desc in memory_role_catalog(summaries)
    }


def _read_claude_transcript_state(payload: dict[str, Any]) -> tuple[str | None, str | None, set[str], int, bool]:
    """Read our injections on the active branch of a Claude Code transcript.

    Walks `parentUuid` links back from the newest main-chain entry, so injections lost to compaction (the
    `compact_boundary` entry starts a new chain) or left on an abandoned branch are not counted. Only
    `hook_additional_context` attachments are scanned, so prompts and tool output cannot forge a header.
    Returns `(last_prof, last_inj, seen_injs, checkpoints, has_prior_turns)`; `checkpoints` is always 0 because
    compaction already shows up as a missing injection.
    """
    tpath_raw = payload.get("transcript_path") or payload.get("transcriptPath")
    seen_injs: set[str] = set()
    last_prof: str | None = None
    last_inj: str | None = None
    has_prior_turns = False
    if not (isinstance(tpath_raw, str) and tpath_raw.strip() and Path(tpath_raw).is_file()):
        txt = str(payload.get("transcript_text") or "")
        if txt.strip():
            has_prior_turns = True
        for m in MEM_HEADER_RE.finditer(txt):
            last_prof, last_inj = m.group(1), m.group(2)
            if last_inj:
                seen_injs.add(last_inj)
        return last_prof, last_inj, seen_injs, 0, has_prior_turns

    parents: dict[str, str | None] = {}
    headers: dict[str, list[tuple[str, str | None]]] = {}
    leaf: str | None = None
    try:
        with open(tpath_raw, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if '"uuid"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                uid = obj.get("uuid")
                if not isinstance(uid, str) or not uid:
                    continue
                if obj.get("type") in ("user", "assistant"):
                    has_prior_turns = True
                parent = obj.get("parentUuid")
                parents[uid] = parent if isinstance(parent, str) and parent else None
                if not obj.get("isSidechain"):
                    leaf = uid
                att = obj.get("attachment")
                if (
                    obj.get("type") == "attachment"
                    and isinstance(att, dict)
                    and att.get("type") == "hook_additional_context"
                    and att.get("hookEvent") in _INJECTING_EVENTS
                ):
                    found: list[tuple[str, str | None]] = []
                    content = att.get("content")
                    items = content if isinstance(content, list) else [content]
                    for item in items:
                        if isinstance(item, str):
                            m = MEM_HEADER_RE.match(item.lstrip())
                            if m:
                                found.append((m.group(1), m.group(2)))
                    if found:
                        headers[uid] = found
    except OSError:
        return None, None, set(), 0, has_prior_turns

    chain: list[str] = []
    visited: set[str] = set()
    cur = leaf
    while cur and cur not in visited:
        visited.add(cur)
        chain.append(cur)
        cur = parents.get(cur)
    for uid in reversed(chain):
        for prof, inj in headers.get(uid, ()):
            last_prof, last_inj = prof, inj
            if inj:
                seen_injs.add(inj)
    return last_prof, last_inj, seen_injs, 0, has_prior_turns


def _context(event: str, text: str | None) -> dict[str, Any]:
    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"Memory Framework v4: {reason}",
        }
    }


def handle_claude_hook(
    event: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_base: Path | None = None,
    frozen_override: Any | None = None,
) -> dict[str, Any]:
    """Handle one Claude Code hook event when `MEM_CLAUDE_HOOKS=1` (`{}` otherwise)."""
    e = env if env is not None else dict(os.environ)
    if e.get("MEM_CLAUDE_HOOKS") != "1":
        return {}
    if e.get("MEM_CODEX_HOOKS") == "1" or e.get("MEM_AGY_HOOKS") == "1" or e.get("MEMORY_AGY_HOOKS") == "1":
        raise FrozenPolicyError(
            "Conflicting hook env: MEM_CLAUDE_HOOKS=1 cannot run alongside MEM_CODEX_HOOKS / MEM_AGY_HOOKS / MEMORY_AGY_HOOKS"
        )

    session_id = str(payload.get("session_id") or e.get("CLAUDE_CODE_SESSION_ID") or "default")
    agent_id = str(payload.get("agent_id") or "").strip()

    def frozen() -> Any | None:
        if frozen_override is not None:
            return frozen_override
        return active_frozen_manifest(
            e.get("MEM_FROZEN_MANIFEST") or None,
            expected_outer_sha256=e.get("MEM_FROZEN_SHA256") or None,
        )

    workspace = (e.get("MEM_WORKSPACE") or "").strip() or None

    if event == "PreToolUse":
        if str(payload.get("tool_name") or "") not in AGENT_TOOL_NAMES:
            return {}
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        fz = frozen()
        spawner = child_conversation_id(session_id, agent_id) if agent_id else session_id
        spawner_state = load_conv_state("claude", spawner, state_base)
        known = available_profiles(spawner_state, workspace=workspace, frozen=fz, state_base=state_base)
        subagent_type = str(tool_input.get("subagent_type") or "").strip()
        choice = choice_from_role(subagent_type)
        if choice is None:
            problem = generic_spawn_problem(subagent_type, GENERIC_AGENT_TYPES, field="subagent_type")
            if problem is None:
                return {}  # a specialized type (Explore, Plan, the user's own agents): starts without memory
            return _deny(
                f"{problem} Set `subagent_type` to the memory this subagent gets: {memory_roles_text(known)}. "
                "Specialized types (e.g. `Explore`, `Plan`) stay available and start without workspace memory."
            )
        default_profile = (e.get("MEM_PROFILE") or "").strip() or (fz.profile if fz else "all-lazy")
        _, reason = resolve_choice(
            choice,
            own=own_profile(spawner_state, is_root=not agent_id, default_profile=default_profile),
            known=known,
            frozen=fz,
        )
        return _deny(f"{reason} Choose one of: {memory_roles_text(known)}.") if reason else {}

    if event == "SubagentStart":
        choice = choice_from_role(str(payload.get("agent_type") or "").strip())
        if not agent_id or choice is None:
            return {}
        fz = frozen()
        root_state = load_conv_state("claude", session_id, state_base)
        default_profile = (e.get("MEM_PROFILE") or "").strip() or (fz.profile if fz else "all-lazy")
        profile, reason = resolve_choice(
            choice,
            own=own_profile(root_state, is_root=True, default_profile=default_profile),
            known=[],
            frozen=fz,
        )
        if profile is None:
            raise FrozenPolicyError(f"Memory Framework v4: {reason}")
        child = child_conversation_id(session_id, agent_id)
        bind_child(
            "claude",
            child,
            profile=profile,
            workspace=str(root_state.get("workspace") or workspace or "") or None,
            parent_conv=session_id,
            parent_state=None,
            child_seen_injs=set(),
            child_checkpoints=0,
            frozen=fz,
            state_base=state_base,
        )
        injected = evaluate_prompt_injection(
            client="claude",
            conv_id=child,
            root_conv_id=session_id,
            seen_prof=None,
            seen_inj=None,
            seen_injs=set(),
            checkpoints=0,
            env=e,
            frozen=fz,
            state_base=state_base,
        )
        return _context("SubagentStart", injected)

    if event in ("UserPromptSubmit", "SessionStart"):
        if agent_id:
            return {}
        if event == "SessionStart" and str(payload.get("source") or "").strip() != "compact":
            return {}
        seen_prof, seen_inj, seen_injs, checkpoints, has_prior_turns = _read_claude_transcript_state(payload)
        injected = evaluate_prompt_injection(
            client="claude",
            conv_id=session_id,
            root_conv_id=session_id,
            seen_prof=seen_prof,
            seen_inj=seen_inj,
            seen_injs=seen_injs,
            checkpoints=checkpoints,
            env=e,
            frozen=frozen(),
            state_base=state_base,
            force_compacted=(event == "SessionStart"),
            has_prior_turns=has_prior_turns,
        )
        return _context(event, injected)

    return {}
