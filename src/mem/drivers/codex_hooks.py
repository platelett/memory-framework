"""Native Codex (`codex 0.172+`) hook driver (`UserPromptSubmit`, `SessionStart`, `PostCompact`, `PreToolUse`, `SubagentStart`) and installer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, MemError
from mem.store.io import atomic_write_json, atomic_write_text
from mem.store.loader import active_frozen_manifest
from mem.store.runtime import codex_home_lock, load_conv_state, save_conv_state, state_lock, state_root

from .session_engine import (
    MEM_HEADER_RE,
    evaluate_prompt_injection,
    mark_compacted_pending,
)
from .subagents import (
    RESERVED_CHOICES,
    available_profiles,
    bind_child,
    load_parent_state,
    own_profile,
    resolve_choice,
)


@dataclass(frozen=True)
class CodexHookSpec:
    event_key: str  # hooks.json key (PascalCase)
    rpc_event_name: str  # hooks/list eventName (camelCase)
    matcher: str | None = None
    additional_context_limit: int | None = None


CODEX_HOOK_SPECS: tuple[CodexHookSpec, ...] = (
    CodexHookSpec(
        event_key="UserPromptSubmit",
        rpc_event_name="userPromptSubmit",
        matcher=None,
        additional_context_limit=0,
    ),
    CodexHookSpec(
        event_key="SessionStart",
        rpc_event_name="sessionStart",
        matcher="compact",
        additional_context_limit=0,
    ),
    CodexHookSpec(
        event_key="PostCompact",
        rpc_event_name="postCompact",
        matcher=None,
        additional_context_limit=None,
    ),
    CodexHookSpec(
        event_key="PreToolUse",
        rpc_event_name="preToolUse",
        matcher=".*spawn_agent",
        additional_context_limit=None,
    ),
    CodexHookSpec(
        event_key="SubagentStart",
        rpc_event_name="subagentStart",
        matcher=None,
        additional_context_limit=0,
    ),
)

_PINNED_CMD_RE = re.compile(
    r"""^/bin/sh -c 'if \[ "\$\{MEM_CODEX_HOOKS:-\}" = "1" \]; then exec "[^']+" hook codex (UserPromptSubmit|SessionStart|PostCompact|PreToolUse|SubagentStart); else PATH=/usr/bin:/bin cat >/dev/null; printf "%s\\n" "\{\}"; fi'$"""
)

# `spawn_agent`'s `message` reaches hooks encrypted, so the parent names the child's memory in `task_name`.
TASK_PROFILE_MARK = "__mem_"
_TASK_SUFFIX_RE = re.compile(r"^[a-z0-9_]+$")
CODEX_PENDING_TTL_SECONDS = 600.0


class CodexHooksUnsupportedError(MemError):
    """Raised when the configured `codex` binary cannot run `app-server` `hooks/list`."""


class CodexHooksDisabledError(MemError):
    """Raised when the user explicitly disabled our installed Codex hooks in `config.toml`."""


def resolve_mem_executable(mem_bin: str | None = None) -> str:
    """Return a stable absolute path to the `mem` CLI without collapsing uv tool bin symlinks (audit P1-6)."""
    if mem_bin:
        return os.path.abspath(os.path.expanduser(mem_bin))
    if sys.argv and sys.argv[0]:
        cand = Path(os.path.abspath(sys.argv[0]))
        if cand.name == "mem" and cand.is_file():
            return str(cand)
        sib = cand.parent / "mem"
        if sib.is_file():
            return str(sib)
    found = shutil.which("mem")
    if found:
        return os.path.abspath(found)
    return "mem"


def build_codex_hook_command(event: str, *, mem_bin: str | None = None) -> str:
    """Build a shell-agnostic, executable-pinned hook command covered end-to-end by Codex's `trusted_hash`."""
    exe = resolve_mem_executable(mem_bin)
    if "'" in exe or "\n" in exe or "\r" in exe:
        raise MemError(f"Unsupported character in mem executable path: {exe!r}")
    safe_exe = exe.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return (
        f'/bin/sh -c \'if [ "${{MEM_CODEX_HOOKS:-}}" = "1" ]; then exec "{safe_exe}" hook codex {event}; '
        'else PATH=/usr/bin:/bin cat >/dev/null; printf "%s\\n" "{}"; fi\''
    )


def codex_hook_commands(*, mem_bin: str | None = None) -> dict[str, str]:
    return {spec.event_key: build_codex_hook_command(spec.event_key, mem_bin=mem_bin) for spec in CODEX_HOOK_SPECS}


def _is_owned_hook_command(event: str, cmd: str, *, expected_cmd: str) -> bool:
    """Recognize ONLY exact owned command definitions or known migrations — never user wrappers (audit P1-5)."""
    if cmd == expected_cmd:
        return True
    if cmd == f"mem hook codex {event}":
        return True
    legacy_guard = (
        f'if [ "${{MEM_CODEX_HOOKS:-}}" = "1" ]; then exec mem hook codex {event}; '
        "else cat >/dev/null; printf '{}\\n'; fi"
    )
    if cmd == legacy_guard:
        return True
    m = _PINNED_CMD_RE.match(cmd)
    return bool(m and m.group(1) == event)


def _scan_developer_message(
    msg: dict[str, Any],
    seen_injs: set[str],
    last_prof: str | None,
    last_inj: str | None,
) -> tuple[str | None, str | None]:
    if msg.get("role") != "developer":
        return last_prof, last_inj
    content = msg.get("content") or []
    if not isinstance(content, list):
        return last_prof, last_inj
    # Join all text parts so a header is matched ONLY at the canonical start of the developer message (audit P2-3)
    parts: list[str] = [
        part["text"]
        for part in content
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    if not parts:
        return last_prof, last_inj
    joined = "".join(parts).lstrip()
    m = MEM_HEADER_RE.match(joined)
    if m:
        last_prof, last_inj = m.group(1), m.group(2)
        if last_inj:
            seen_injs.add(last_inj)
    return last_prof, last_inj


def _read_codex_transcript_state(payload: dict[str, Any]) -> tuple[str | None, str | None, set[str], int, bool]:
    """Stream Codex rollout JSONL (`transcript_path`) for trusted `role=="developer"` injections & boundaries.

    Returns `(last_prof, last_inj, seen_injs, checkpoints, has_prior_turns)`:
    - Resets `seen_injs`/`last_prof`/`last_inj` across `compacted` and `thread_rolled_back` (audit P1-10).
    - Avoids double-counting a `context_compacted` notification immediately adjacent to `compacted` (audit P2-2).
    - Streams line-by-line without materializing the full rollout file in memory (audit P2-6).
    """
    tpath_raw = payload.get("transcript_path") or payload.get("transcriptPath")
    checkpoints = 0
    last_prof: str | None = None
    last_inj: str | None = None
    seen_injs: set[str] = set()
    has_prior_turns = False
    just_compacted = False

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
                        ev_type = str(obj.get("type") or "")
                        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                        pl_type = str(pl.get("type") or "")

                        if ev_type == "compacted":
                            checkpoints += 1
                            has_prior_turns = True
                            just_compacted = True
                            last_prof = None
                            last_inj = None
                            seen_injs.clear()
                            rh = pl.get("replacement_history")
                            if isinstance(rh, list):
                                for item in rh:
                                    if isinstance(item, dict) and item.get("type") == "message":
                                        last_prof, last_inj = _scan_developer_message(
                                            item, seen_injs, last_prof, last_inj
                                        )
                            continue

                        if pl_type in ("context_compacted", "ContextCompacted"):
                            has_prior_turns = True
                            if not just_compacted:
                                checkpoints += 1
                                last_prof = None
                                last_inj = None
                                seen_injs.clear()
                                just_compacted = True
                            continue

                        if ev_type == "thread_rolled_back" or pl_type in ("thread_rolled_back", "ThreadRolledBack"):
                            # Rollback drops prior turns from effective Codex history -> invalidate injection chain (P1-10)
                            checkpoints += 1
                            has_prior_turns = True
                            just_compacted = False
                            last_prof = None
                            last_inj = None
                            seen_injs.clear()
                            continue

                        if ev_type == "response_item" and pl_type == "message":
                            role = pl.get("role")
                            if role in ("user", "assistant"):
                                has_prior_turns = True
                                just_compacted = False
                            elif role == "developer":
                                prev_len = len(seen_injs)
                                prev_last = last_inj
                                last_prof, last_inj = _scan_developer_message(pl, seen_injs, last_prof, last_inj)
                                if len(seen_injs) != prev_len or last_inj != prev_last:
                                    just_compacted = False
                return last_prof, last_inj, seen_injs, checkpoints, has_prior_turns
            except OSError:
                pass

    # Fallback for unit tests passing synthetic `transcript_text`
    txt = str(payload.get("transcript_text") or "")
    if txt.strip():
        has_prior_turns = True
    for m in MEM_HEADER_RE.finditer(txt):
        last_prof, last_inj = m.group(1), m.group(2)
        if last_inj:
            seen_injs.add(last_inj)
    return last_prof, last_inj, seen_injs, checkpoints, has_prior_turns


def handle_codex_hook(
    event: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_base: Path | None = None,
    frozen_override: Any | None = None,
) -> dict[str, Any]:
    """Handle one native Codex hook event when `MEM_CODEX_HOOKS=1` (100% inert `{}` otherwise)."""
    e = env if env is not None else dict(os.environ)
    if e.get("MEM_CODEX_HOOKS") != "1":
        return {}
    if e.get("MEMORY_AGY_HOOKS") == "1" or e.get("MEM_AGY_HOOKS") == "1":
        raise FrozenPolicyError(
            "Conflicting hook env: MEM_CODEX_HOOKS=1 cannot run alongside MEM_AGY_HOOKS=1 / MEMORY_AGY_HOOKS=1"
        )

    session_id = str(
        payload.get("session_id")
        or payload.get("thread_id")
        or e.get("CODEX_SESSION_ID")
        or e.get("CODEX_THREAD_ID")
        or "default"
    )
    root_session_id = session_id

    # P1-8: Native Codex subagents pass a non-empty `agent_id` (their own thread ID) alongside the root `session_id`.
    # A child is keyed by its own thread ID, so it never touches the parent's injection chain, pins or compaction
    # state; it stays inert unless its parent chose a profile for it (bound at `SubagentStart`).
    agent_id = str(payload.get("agent_id") or "").strip()
    if event == "PreToolUse":
        return _handle_spawn(payload, spawner=agent_id or session_id, is_root=not agent_id, env=e,
                             state_base=state_base, frozen_override=frozen_override)
    if event == "SubagentStart":
        return _handle_subagent_start(payload, agent_id=agent_id, root_session_id=session_id, env=e,
                                      state_base=state_base, frozen_override=frozen_override)
    if agent_id:
        child_state = load_conv_state("codex", agent_id, state_base)
        if not child_state.get("profile") or child_state.get("profile") == "none":
            return {}
        payload = _child_view(payload, agent_id)
        session_id = agent_id

    if event == "PostCompact":
        _, _, seen_injs, checkpoints, _ = _read_codex_transcript_state(payload)
        has_tpath = bool(str(payload.get("transcript_path") or payload.get("transcriptPath") or "").strip())
        mark_compacted_pending(
            "codex",
            session_id,
            state_base=state_base,
            seen_checkpoints=checkpoints if has_tpath else None,
            seen_injs_after_compact=seen_injs if has_tpath else None,
        )
        return {}

    if event == "SessionStart":
        # Only handle post-compaction mid-turn recovery (`source == "compact"`); normal startup/resume stay inert
        # and are handled by `UserPromptSubmit`! (audit P1-7)
        if str(payload.get("source") or "").strip() != "compact":
            return {}
        frozen = (
            frozen_override
            if frozen_override is not None
            else active_frozen_manifest(
                e.get("MEM_FROZEN_MANIFEST") or None,
                expected_outer_sha256=e.get("MEM_FROZEN_SHA256") or None,
            )
        )
        seen_prof, seen_inj, seen_injs, checkpoints, has_prior_turns = _read_codex_transcript_state(payload)
        injected = evaluate_prompt_injection(
            client="codex",
            conv_id=session_id,
            root_conv_id=root_session_id,
            seen_prof=seen_prof,
            seen_inj=seen_inj,
            seen_injs=seen_injs,
            checkpoints=checkpoints,
            env=e,
            frozen=frozen,
            state_base=state_base,
            force_compacted=True,
            has_prior_turns=has_prior_turns,
        )
        if not injected:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": injected,
            }
        }

    if event == "UserPromptSubmit":
        frozen = (
            frozen_override
            if frozen_override is not None
            else active_frozen_manifest(
                e.get("MEM_FROZEN_MANIFEST") or None,
                expected_outer_sha256=e.get("MEM_FROZEN_SHA256") or None,
            )
        )
        seen_prof, seen_inj, seen_injs, checkpoints, has_prior_turns = _read_codex_transcript_state(payload)
        injected = evaluate_prompt_injection(
            client="codex",
            conv_id=session_id,
            root_conv_id=root_session_id,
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
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": injected,
            }
        }

    return {}


def task_suffix(profile: str) -> str:
    """How a profile ID is written at the end of a `spawn_agent` `task_name` (`all-lazy` -> `all_lazy`)."""
    return re.sub(r"[^a-z0-9]", "_", profile)


def _task_choice(task_name: str, known: list[str]) -> tuple[str | None, str | None]:
    """Read the profile named by a `task_name` ending in `__mem_<profile>`: `(choice, None)`, `(None, reason)`,
    or `(None, None)` when no choice was made."""
    head, sep, suffix = task_name.rpartition(TASK_PROFILE_MARK)
    if not sep or not head or not _TASK_SUFFIX_RE.match(suffix):
        return None, None
    candidates = [*RESERVED_CHOICES, *[k for k in known if k not in RESERVED_CHOICES]]
    if suffix in candidates:
        return suffix, None
    matches = sorted({p for p in candidates if task_suffix(p) == suffix})
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, f"`{TASK_PROFILE_MARK}{suffix}` matches several profiles ({', '.join(matches)}); rename one of them."
    if not known:
        return suffix, None
    return None, f"Unknown profile `{suffix}`."


def _spawn_deny(reason: str, known: list[str]) -> dict[str, Any]:
    options = ", ".join(
        f"`{TASK_PROFILE_MARK}{task_suffix(p)}`" + (f" (`{p}`)" if task_suffix(p) != p else "")
        for p in (*RESERVED_CHOICES, *[k for k in known if k not in RESERVED_CHOICES])
    )
    text = (
        f"Memory Framework v4: {reason} Name the memory this subagent gets by ending `task_name` with one of: "
        f"{options}; e.g. `review_api{TASK_PROFILE_MARK}inherit`. With the default fork_turns=\"all\" the child "
        "also sees your conversation, including your own memory; pass fork_turns=\"none\" for a child that "
        "sees only the chosen profile."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": text,
        }
    }


def _frozen_for(env: dict[str, str], frozen_override: Any | None) -> Any | None:
    if frozen_override is not None:
        return frozen_override
    return active_frozen_manifest(
        env.get("MEM_FROZEN_MANIFEST") or None,
        expected_outer_sha256=env.get("MEM_FROZEN_SHA256") or None,
    )


def _handle_spawn(
    payload: dict[str, Any],
    *,
    spawner: str,
    is_root: bool,
    env: dict[str, str],
    state_base: Path | None,
    frozen_override: Any | None,
) -> dict[str, Any]:
    """`PreToolUse` on `spawn_agent`: require and record the parent's memory choice for the new child."""
    if not str(payload.get("tool_name") or "").endswith("spawn_agent"):
        return {}
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    task_name = str(tool_input.get("task_name") or "").strip()
    fz = _frozen_for(env, frozen_override)
    workspace = (env.get("MEM_WORKSPACE") or "").strip() or None
    default_profile = (env.get("MEM_PROFILE") or "").strip() or (fz.profile if fz else "all-lazy")
    spawner_state = load_conv_state("codex", spawner, state_base)
    known = available_profiles(spawner_state, workspace=workspace, frozen=fz, state_base=state_base)
    chosen, reason = _task_choice(task_name, known)
    if chosen is None:
        return _spawn_deny(reason or f"`task_name` `{task_name}` names no memory profile.", known)
    profile, reason = resolve_choice(
        chosen,
        own=own_profile(spawner_state, is_root=is_root, default_profile=default_profile),
        known=known,
        frozen=fz,
    )
    if profile is None:
        return _spawn_deny(str(reason), known)
    now = time.time()
    with state_lock(f"codex_conv:{spawner}", base=state_base):
        st = load_conv_state("codex", spawner, state_base)
        pending = st.get("pending_spawns") if isinstance(st.get("pending_spawns"), dict) else {}
        pending = {
            k: v for k, v in pending.items()
            if isinstance(v, dict) and now - float(v.get("ts") or 0) <= CODEX_PENDING_TTL_SECONDS
        }
        pending.pop(task_name, None)
        pending[task_name] = {
            "profile": profile,
            "workspace": str(st.get("workspace") or workspace or "") or None,
            "ts": now,
        }
        st["pending_spawns"] = dict(list(pending.items())[-32:])
        save_conv_state("codex", spawner, st, state_base)
    return {}


def _thread_meta(transcript_path: Any, thread_id: str) -> dict[str, Any]:
    """Return the `session_meta` payload of `thread_id` from the head of its rollout file (`{}` if absent)."""
    if not (isinstance(transcript_path, str) and transcript_path.strip()):
        return {}
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as fh:
            for _, line in zip(range(16), fh):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "session_meta":
                    break
                pl = obj.get("payload")
                if isinstance(pl, dict) and pl.get("id") == thread_id:
                    return pl
    except OSError:
        pass
    return {}


def _child_view(payload: dict[str, Any], agent_id: str) -> dict[str, Any]:
    """Point a child's hook payload at the child's own rollout (never the parent's)."""
    for key in ("transcript_path", "agent_transcript_path"):
        if _thread_meta(payload.get(key), agent_id):
            return {**payload, "transcript_path": payload[key]}
    return {k: v for k, v in payload.items() if k not in ("transcript_path", "transcriptPath")}


def _handle_subagent_start(
    payload: dict[str, Any],
    *,
    agent_id: str,
    root_session_id: str,
    env: dict[str, str],
    state_base: Path | None,
    frozen_override: Any | None,
) -> dict[str, Any]:
    """`SubagentStart`: bind the child to the profile its parent chose and inject it."""
    if not agent_id:
        return {}
    view = _child_view(payload, agent_id)
    meta = _thread_meta(view.get("transcript_path"), agent_id)
    spawn = ((meta.get("source") or {}).get("subagent") or {}).get("thread_spawn") if isinstance(meta.get("source"), dict) else None
    spawn = spawn if isinstance(spawn, dict) else {}
    parent = str(meta.get("parent_thread_id") or spawn.get("parent_thread_id") or "").strip()
    agent_path = str(meta.get("agent_path") or spawn.get("agent_path") or "").strip()
    task_name = agent_path.rstrip("/").rsplit("/", 1)[-1]
    if not parent or not task_name:
        return {}
    now = time.time()
    with state_lock(f"codex_conv:{parent}", base=state_base):
        pst = load_conv_state("codex", parent, state_base)
        pending = pst.get("pending_spawns")
        choice = pending.pop(task_name, None) if isinstance(pending, dict) else None
        if choice is not None:
            save_conv_state("codex", parent, pst, state_base)
    if not isinstance(choice, dict) or now - float(choice.get("ts") or 0) > CODEX_PENDING_TTL_SECONDS:
        return {}
    fz = _frozen_for(env, frozen_override)
    seen_prof, seen_inj, seen_injs, checkpoints, has_prior_turns = _read_codex_transcript_state(view)
    bind_child(
        "codex",
        agent_id,
        profile=str(choice["profile"]),
        workspace=choice.get("workspace"),
        parent_conv=parent,
        parent_state=load_parent_state("codex", parent, state_base),
        child_seen_injs=seen_injs,
        child_checkpoints=checkpoints,
        frozen=fz,
        state_base=state_base,
    )
    injected = evaluate_prompt_injection(
        client="codex",
        conv_id=agent_id,
        root_conv_id=root_session_id,
        seen_prof=seen_prof,
        seen_inj=seen_inj,
        seen_injs=seen_injs,
        checkpoints=checkpoints,
        env=env,
        frozen=fz,
        state_base=state_base,
        has_prior_turns=has_prior_turns,
    )
    if not injected:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": injected}}


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _bin_fingerprint(codex_bin: str) -> dict[str, Any] | None:
    resolved = shutil.which(codex_bin) or codex_bin
    p = Path(resolved)
    if not p.is_file():
        return None
    try:
        st = p.stat()
        return {"path": str(p.resolve()), "mtime_ns": st.st_mtime_ns, "size": st.st_size}
    except OSError:
        return None


def _trust_inputs_fingerprint(
    codex_home: Path,
    codex_bin: str,
    *,
    mem_bin: str | None = None,
) -> dict[str, Any] | None:
    ch = codex_home.expanduser().resolve()
    h_sha = _file_sha256(ch / "hooks.json")
    c_sha = _file_sha256(ch / "config.toml")
    bfp = _bin_fingerprint(codex_bin)
    if not h_sha or not c_sha or not bfp:
        return None
    return {
        "hooks_json_sha256": h_sha,
        "config_toml_sha256": c_sha,
        "bin": bfp,
        "commands": codex_hook_commands(mem_bin=mem_bin),
    }


def _trust_cache_path(base: Path | None = None) -> Path:
    return (base or state_root()) / "codex_hooks_trust_cache.json"


def _check_trust_cache(
    codex_home: Path,
    codex_bin: str,
    *,
    mem_bin: str | None = None,
    base: Path | None = None,
) -> bool:
    ch = codex_home.expanduser().resolve()
    fp = _trust_inputs_fingerprint(ch, codex_bin, mem_bin=mem_bin)
    if not fp:
        return False
    cpath = _trust_cache_path(base)
    if not cpath.is_file():
        return False
    try:
        cache = json.loads(cpath.read_text(encoding="utf-8"))
        entry = cache.get(str(ch)) if isinstance(cache, dict) else None
        return isinstance(entry, dict) and entry == fp
    except Exception:
        return False


def _write_trust_cache(
    codex_home: Path,
    fp: dict[str, Any] | None,
    *,
    base: Path | None = None,
) -> None:
    if not fp:
        return
    ch = codex_home.expanduser().resolve()
    cpath = _trust_cache_path(base)
    with state_lock("codex_hooks_trust_cache", base=base):
        cache: dict[str, Any] = {}
        if cpath.is_file():
            try:
                loaded = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cache = loaded
            except Exception:
                cache = {}
        cache[str(ch)] = fp
        try:
            atomic_write_json(cpath, cache, mode=0o600)
        except OSError:
            pass


def _query_codex_hooks_list(
    codex_home: Path,
    codex_bin: str = "codex",
    *,
    cwd: Path | None = None,
    timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    """Ask `codex app-server` `hooks/list` (`cwds`) with bounded timeout & concurrent stderr drain (audit P1-2, P1-4)."""
    ch = codex_home.expanduser().resolve()
    eff_cwd = (cwd or ch).expanduser().resolve()
    bin_path = shutil.which(codex_bin) or codex_bin
    env = dict(os.environ, CODEX_HOME=str(ch))
    env.pop("MEM_CODEX_HOOKS", None)
    try:
        p = subprocess.Popen(
            [bin_path, "app-server", "--listen", "stdio://"],
            cwd=str(eff_cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise CodexHooksUnsupportedError(f"Cannot launch {bin_path} app-server: {exc}") from exc

    assert p.stdin is not None and p.stdout is not None and p.stderr is not None
    out_fd = p.stdout.fileno()
    err_fd = p.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)

    out_buf = bytearray()
    err_buf = bytearray()
    max_line_bytes = 4 * 1024 * 1024
    max_err_bytes = 4096
    deadline = time.monotonic() + timeout_sec

    def _err_snippet() -> str:
        raw = bytes(err_buf[-512:]).decode("utf-8", errors="replace").strip()
        return f" (stderr: {raw})" if raw else ""

    def _recv_id(target_id: int) -> dict[str, Any]:
        nonlocal out_buf
        while True:
            # First process any complete lines already buffered
            while b"\n" in out_buf:
                nl = out_buf.index(b"\n")
                raw_line = bytes(out_buf[:nl])
                del out_buf[: nl + 1]
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("id") == target_id:
                    return obj

            if len(out_buf) > max_line_bytes:
                raise CodexHooksUnsupportedError(f"{bin_path} app-server exceeded max response line size")

            rem = deadline - time.monotonic()
            if rem <= 0:
                raise CodexHooksUnsupportedError(
                    f"{bin_path} app-server timed out after {timeout_sec:.1f}s waiting for id={target_id}{_err_snippet()}"
                )

            rlist, _, _ = select.select([out_fd, err_fd], [], [], min(0.25, rem))
            got_eof = False
            if err_fd in rlist:
                try:
                    chunk = os.read(err_fd, 4096)
                    if chunk:
                        err_buf.extend(chunk)
                        if len(err_buf) > max_err_bytes:
                            del err_buf[:-max_err_bytes]
                except BlockingIOError:
                    pass
                except OSError:
                    pass
            if out_fd in rlist:
                try:
                    chunk = os.read(out_fd, 65536)
                    if not chunk:
                        got_eof = True
                    else:
                        out_buf.extend(chunk)
                except BlockingIOError:
                    pass
                except OSError:
                    got_eof = True
            if got_eof:
                raise CodexHooksUnsupportedError(
                    f"{bin_path} app-server closed stdout before answering id={target_id}{_err_snippet()}"
                )

    try:
        try:
            p.stdin.write(
                (json.dumps({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "mem", "version": "4.0"}}}) + "\n").encode("utf-8")
            )
            p.stdin.flush()
        except OSError as exc:
            raise CodexHooksUnsupportedError(f"{bin_path} app-server failed before initialize: {exc}{_err_snippet()}") from exc

        init_resp = _recv_id(1)
        if "error" in init_resp:
            raise CodexHooksUnsupportedError(f"codex app-server initialize error: {init_resp['error']}{_err_snippet()}")

        try:
            p.stdin.write(
                (json.dumps({"id": 2, "method": "hooks/list", "params": {"cwds": [str(eff_cwd)]}}) + "\n").encode("utf-8")
            )
            p.stdin.flush()
        except OSError as exc:
            raise CodexHooksUnsupportedError(f"{bin_path} app-server failed before hooks/list: {exc}{_err_snippet()}") from exc

        list_resp = _recv_id(2)
        if "error" in list_resp:
            raise CodexHooksUnsupportedError(f"codex app-server hooks/list error: {list_resp['error']}{_err_snippet()}")
        result = list_resp.get("result")
        if not isinstance(result, dict):
            return []
        data = result.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return []
        hooks = data[0].get("hooks")
        return [h for h in hooks if isinstance(h, dict)] if isinstance(hooks, list) else []
    finally:
        try:
            p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
            p.wait(timeout=2)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=3)
            except Exception:
                pass


def _matches_spec_metadata(
    entry: dict[str, Any],
    spec: CodexHookSpec,
    *,
    expected_cmd: str,
    hooks_json_path: Path,
) -> bool:
    """Verify full HookMetadata match: eventName, handlerType, sync, sourcePath, matcher, limit, command (P1-2)."""
    if str(entry.get("eventName") or "") != spec.rpc_event_name:
        return False
    if str(entry.get("command") or "") != expected_cmd:
        return False
    if entry.get("handlerType") not in (None, "command"):
        return False
    if entry.get("async") is True:
        return False
    src_path = entry.get("sourcePath")
    if isinstance(src_path, str) and src_path.strip():
        try:
            if Path(src_path).expanduser().resolve() != hooks_json_path.resolve():
                return False
        except OSError:
            return False
    if spec.matcher is not None and entry.get("matcher") != spec.matcher:
        return False
    if spec.additional_context_limit is not None and entry.get("additionalContextLimit") != spec.additional_context_limit:
        return False
    return True


def _entries_satisfy_trusted_specs(
    entries: list[dict[str, Any]],
    *,
    hooks_json_path: Path,
    mem_bin: str | None = None,
    strict_no_extra_hooks: bool = False,
) -> bool:
    cmds = codex_hook_commands(mem_bin=mem_bin)
    matched_keys: set[str] = set()
    for spec in CODEX_HOOK_SPECS:
        expected_cmd = cmds[spec.event_key]
        found = False
        for e in entries:
            if (
                _matches_spec_metadata(e, spec, expected_cmd=expected_cmd, hooks_json_path=hooks_json_path)
                and e.get("enabled") is True
                and e.get("trustStatus") == "trusted"
            ):
                found = True
                if e.get("key"):
                    matched_keys.add(str(e["key"]))
                break
        if not found:
            return False
    if strict_no_extra_hooks:
        for e in entries:
            if e.get("enabled") is True and str(e.get("key") or "") not in matched_keys:
                return False
    return True


def are_codex_hooks_trusted(
    codex_home: Path,
    *,
    codex_bin: str = "codex",
    mem_bin: str | None = None,
    cwd: Path | None = None,
    use_cache: bool = True,
    strict_no_extra_hooks: bool = False,
    state_base: Path | None = None,
) -> bool:
    """Return True iff all owned `mem hook codex` hooks match exact metadata & are `trusted` (0 writes to CODEX_HOME)."""
    ch = codex_home.expanduser().resolve()
    hpath = ch / "hooks.json"
    if not hpath.is_file() or hpath.is_symlink():
        return False
    if use_cache and not strict_no_extra_hooks and _check_trust_cache(ch, codex_bin, mem_bin=mem_bin, base=state_base):
        return True

    fp_before = _trust_inputs_fingerprint(ch, codex_bin, mem_bin=mem_bin) if use_cache else None
    try:
        entries = _query_codex_hooks_list(ch, codex_bin=codex_bin, cwd=cwd)
    except Exception:
        return False
    ok = _entries_satisfy_trusted_specs(
        entries,
        hooks_json_path=hpath,
        mem_bin=mem_bin,
        strict_no_extra_hooks=strict_no_extra_hooks,
    )
    if ok and use_cache and not strict_no_extra_hooks:
        # P1-3: Only populate trust cache if inputs remained byte-identical across the RPC!
        fp_after = _trust_inputs_fingerprint(ch, codex_bin, mem_bin=mem_bin)
        if fp_before and fp_before == fp_after:
            _write_trust_cache(ch, fp_after, base=state_base)
    return ok


def _parse_hooks_state_section_key(header_line: str) -> str | None:
    """If `header_line` is a TOML `[hooks.state.<key>]` table header, return `<key>`, else None."""
    stripped = header_line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    try:
        parsed = tomllib.loads(f"{stripped}\n_probe = 1\n")
    except Exception:
        return None
    hooks_tbl = parsed.get("hooks")
    if not isinstance(hooks_tbl, dict):
        return None
    state_tbl = hooks_tbl.get("state")
    if not isinstance(state_tbl, dict) or len(state_tbl) != 1:
        return None
    key = next(iter(state_tbl))
    if isinstance(state_tbl[key], dict) and state_tbl[key].get("_probe") == 1:
        return str(key)
    return None


def _strip_hooks_state_sections(cfg_text: str, target_keys: set[str]) -> str:
    """Remove `[hooks.state.<key>]` sections for `target_keys`, tracking multiline TOML strings cleanly (P2-1)."""
    lines = cfg_text.splitlines()
    kept: list[str] = []
    skip = False
    in_ml: str | None = None  # '"""' or "'''"

    for ln in lines:
        if in_ml is None:
            stripped = ln.strip()
            if stripped.startswith("["):
                sec_key = _parse_hooks_state_section_key(stripped)
                skip = sec_key in target_keys if sec_key is not None else False
        if not skip:
            kept.append(ln)

        # Advance multiline string state across this line (ignoring `#` comments outside strings)
        i = 0
        n = len(ln)
        while i < n:
            if in_ml is not None:
                if in_ml == '"""' and ln[i] == "\\":
                    i += 2
                    continue
                if ln.startswith(in_ml, i):
                    in_ml = None
                    i += 3
                    continue
                i += 1
            else:
                ch = ln[i]
                if ch == "#":
                    break
                if ln.startswith('"""', i):
                    in_ml = '"""'
                    i += 3
                    continue
                if ln.startswith("'''", i):
                    in_ml = "'''"
                    i += 3
                    continue
                if ch == '"':
                    i += 1
                    while i < n:
                        if ln[i] == "\\":
                            i += 2
                            continue
                        if ln[i] == '"':
                            i += 1
                            break
                        i += 1
                    continue
                if ch == "'":
                    i += 1
                    while i < n and ln[i] != "'":
                        i += 1
                    i += 1
                    continue
                i += 1
    return "\n".join(kept).rstrip()


def install_codex_hooks(
    codex_home: Path,
    *,
    codex_bin: str = "codex",
    mem_bin: str | None = None,
    cwd: Path | None = None,
    respect_disabled: bool = False,
    state_base: Path | None = None,
) -> dict[str, Any]:
    """Idempotently install & trust ONLY `mem hook codex` entries in `$CODEX_HOME/hooks.json` + `config.toml`."""
    ch = codex_home.expanduser().resolve()
    with codex_home_lock(ch):
        ch.mkdir(parents=True, exist_ok=True)
        hpath = ch / "hooks.json"
        cfg_path = ch / "config.toml"

        # P2-1: Reject leaf symlinks for hooks.json & config.toml before touching anything
        if hpath.is_symlink():
            raise MemError(f"Refusing to overwrite symlinked hooks file: {hpath}")
        if cfg_path.is_symlink():
            raise MemError(f"Refusing to overwrite symlinked Codex config: {cfg_path}")

        # Validate existing config.toml BEFORE mutating hooks.json (P2-1)
        cfg_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        parsed_cfg: dict[str, Any] = {}
        if cfg_text.strip():
            try:
                parsed_cfg = tomllib.loads(cfg_text)
            except Exception as exc:
                raise MemError(f"Cannot parse {cfg_path}: {exc}") from exc
        features_tbl = parsed_cfg.get("features")
        if isinstance(features_tbl, dict) and features_tbl.get("hooks") is False:
            raise CodexHooksDisabledError(
                f"Codex hooks are explicitly disabled (`features.hooks = false`) in {cfg_path}; "
                "enable hooks or run with MEM_CODEX_NO_HOOKS=1."
            )

        # Validate existing hooks.json shape BEFORE writing (P2-1: never clobber unexpected JSON shapes!)
        had_hooks_json = hpath.is_file()
        prev_hooks_bytes = hpath.read_bytes() if had_hooks_json else None
        existing: dict[str, Any] = {}
        if had_hooks_json:
            try:
                loaded = json.loads(prev_hooks_bytes.decode("utf-8"))  # type: ignore[union-attr]
            except Exception as exc:
                raise MemError(f"Cannot parse existing {hpath}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise MemError(f"Unexpected root JSON type in {hpath} (expected object)")
            existing = loaded

        if "hooks" in existing and not isinstance(existing["hooks"], dict):
            raise MemError(f"Unexpected `hooks` field in {hpath} (expected object)")
        hooks_tbl = existing.setdefault("hooks", {})

        cmds = codex_hook_commands(mem_bin=mem_bin)
        changed_json = False
        for spec in CODEX_HOOK_SPECS:
            ev_key = spec.event_key
            cmd_str = cmds[ev_key]
            if ev_key in hooks_tbl and not isinstance(hooks_tbl[ev_key], list):
                raise MemError(f"Unexpected `hooks.{ev_key}` field in {hpath} (expected list)")
            groups: list[Any] = hooks_tbl.setdefault(ev_key, [])

            desired_hook: dict[str, Any] = {"type": "command", "command": cmd_str}
            if spec.additional_context_limit is not None:
                desired_hook["additionalContextLimit"] = spec.additional_context_limit

            found = False
            for g in groups:
                if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                    continue
                for h in g["hooks"]:
                    if isinstance(h, dict) and isinstance(h.get("command"), str) and _is_owned_hook_command(
                        ev_key, h["command"], expected_cmd=cmd_str
                    ):
                        # Update owned entry in place (migrating legacy command / setting additionalContextLimit & matcher)
                        if spec.matcher is not None and g.get("matcher") != spec.matcher:
                            g["matcher"] = spec.matcher
                            changed_json = True
                        if h != desired_hook:
                            h.clear()
                            h.update(desired_hook)
                            changed_json = True
                        found = True
            if not found:
                new_group: dict[str, Any] = {"hooks": [desired_hook]}
                if spec.matcher is not None:
                    new_group["matcher"] = spec.matcher
                groups.append(new_group)
                changed_json = True

        def _rollback_hooks_json() -> None:
            try:
                if had_hooks_json and prev_hooks_bytes is not None:
                    atomic_write_text(hpath, prev_hooks_bytes.decode("utf-8"), mode=0o600)
                elif not had_hooks_json:
                    hpath.unlink(missing_ok=True)
            except OSError:
                pass

        if changed_json or not had_hooks_json:
            atomic_write_json(hpath, existing, mode=0o600)

        try:
            entries = _query_codex_hooks_list(ch, codex_bin=codex_bin, cwd=cwd)
            own_entries: list[dict[str, Any]] = []
            for spec in CODEX_HOOK_SPECS:
                cmd_str = cmds[spec.event_key]
                matched = [
                    e
                    for e in entries
                    if _matches_spec_metadata(e, spec, expected_cmd=cmd_str, hooks_json_path=hpath)
                ]
                if not matched:
                    raise CodexHooksUnsupportedError(
                        f"Codex did not discover installed mem {spec.event_key} hook in {hpath}"
                    )
                own_entries.append(matched[0])

            # Re-read config.toml right before editing so any mid-RPC external edits aren't clobbered (audit P1-5)
            cfg_text_now = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            parsed_now = tomllib.loads(cfg_text_now) if cfg_text_now.strip() else {}
            hooks_state = (parsed_now.get("hooks") or {}).get("state") or {}

            to_update: list[tuple[str, str]] = []
            for entry in own_entries:
                key = str(entry["key"])
                cur_hash = str(entry["currentHash"])
                cur_state = hooks_state.get(key) if isinstance(hooks_state, dict) else None
                # P1-5: On ordinary auto-launch (`respect_disabled=True`), NEVER undo an explicit `enabled = false`!
                if (
                    respect_disabled
                    and isinstance(cur_state, dict)
                    and cur_state.get("enabled") is False
                    and cur_state.get("trusted_hash") == cur_hash
                ):
                    raise CodexHooksDisabledError(
                        f"Codex hook {key!r} is explicitly disabled in {cfg_path}; "
                        "run `mem install-hooks codex` to re-enable."
                    )
                if not (
                    isinstance(cur_state, dict)
                    and cur_state.get("enabled") is True
                    and cur_state.get("trusted_hash") == cur_hash
                ):
                    to_update.append((key, cur_hash))

            if to_update:
                target_keys = {k for k, _ in to_update}
                base_out = _strip_hooks_state_sections(cfg_text_now, target_keys)
                additions = [
                    f"\n[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(cur_hash)}"
                    for key, cur_hash in to_update
                ]
                new_cfg = (base_out + "\n\n" if base_out else "") + "\n".join(additions).lstrip("\n") + "\n"
                try:
                    re_parsed = tomllib.loads(new_cfg)
                except Exception as exc:
                    raise MemError(
                        f"Refusing to write invalid TOML to {cfg_path} (possibly conflicting inline [hooks.state]): {exc}"
                    ) from exc
                re_state = (re_parsed.get("hooks") or {}).get("state") or {}
                for key, cur_hash in to_update:
                    st = re_state.get(key)
                    if not (isinstance(st, dict) and st.get("enabled") is True and st.get("trusted_hash") == cur_hash):
                        raise MemError(f"Failed to verify trusted_hash for {key!r} in {cfg_path}")
                atomic_write_text(cfg_path, new_cfg, mode=0o600)

            # P1-3: ALWAYS verify final trust status via RPC (even on no-change runs!) and bind cache to unchanged inputs
            fp_before = _trust_inputs_fingerprint(ch, codex_bin, mem_bin=mem_bin)
            verify_entries = _query_codex_hooks_list(ch, codex_bin=codex_bin, cwd=cwd) if (changed_json or to_update) else entries
            if not _entries_satisfy_trusted_specs(verify_entries, hooks_json_path=hpath, mem_bin=mem_bin):
                raise MemError(f"Codex hooks in {ch} are still untrusted or disabled after updating {cfg_path}")
            fp_after = _trust_inputs_fingerprint(ch, codex_bin, mem_bin=mem_bin)
            if fp_before and fp_before == fp_after:
                _write_trust_cache(ch, fp_after, base=state_base)
        except Exception:
            if changed_json or not had_hooks_json:
                _rollback_hooks_json()
            raise

        return {
            "ok": True,
            "codex_home": str(ch),
            "hooks_json": str(hpath),
            "trusted": [
                {"key": str(e["key"]), "event": str(e["eventName"]), "hash": str(e["currentHash"])}
                for e in own_entries
            ],
        }
