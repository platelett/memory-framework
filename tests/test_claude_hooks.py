"""Tests for the Claude Code hook driver used by `mclaude` (same session engine as `magy` / `mcodex`)."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from mem.core.errors import FrozenPolicyError
from mem.drivers.claude_hooks import (
    child_conversation_id,
    claude_plugin_files,
    handle_claude_hook,
    prepare_claude_plugin_dir,
)
from mem.drivers.launcher import run_client_launcher
from mem.engine.sync import publish_bindings
from mem.store.runtime import active_conversation_identity_from_env, load_conv_state


def _setup_store(root: Path, store_id: str, state: Path) -> Path:
    mem = root / ".memory"
    (mem / "entries" / "hw").mkdir(parents=True)
    (mem / "profiles").mkdir(parents=True)
    (mem / "bindings").mkdir(parents=True)
    (mem / "memory.toml").write_text(f'schema = 4\nstore = "{store_id}"\n', encoding="utf-8")
    (mem / "entries" / "hw" / "base.md").write_text(
        '+++\ntitle = "Base Rule"\nauthority = "reference"\nwhen = "When base applies"\n+++\n\nBASE_STATIC_SENTINEL\n',
        encoding="utf-8",
    )
    (mem / "entries" / "hw" / "lazy.md").write_text(
        '+++\ntitle = "Lazy Spec"\nauthority = "reference"\nwhen = "When lazy spec needed"\n+++\n\nLAZY_DETAIL_BODY\n',
        encoding="utf-8",
    )
    (mem / "profiles" / "op-dev.toml").write_text(
        'schema = 4\nid = "op-dev"\ntitle = "Op Dev"\nscopes = ["**"]\n', encoding="utf-8"
    )
    (mem / "profiles" / "reviewer.toml").write_text(
        'schema = 4\nid = "reviewer"\ntitle = "Reviewer"\nscopes = ["**"]\n', encoding="utf-8"
    )
    publish_bindings(
        root,
        profile="op-dev",
        bind_args=[f"{store_id}://hw/base=preload", f"{store_id}://hw/lazy=on-demand"],
        state_base=state,
    )
    publish_bindings(root, profile="reviewer", bind_args=[f"{store_id}://hw/base=on-demand", f"{store_id}://hw/lazy=preload"], state_base=state)
    return root


class Transcript:
    """Minimal Claude Code transcript: JSONL entries linked by `uuid` / `parentUuid`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.leaf: str | None = None

    def add(self, obj: dict[str, Any], *, parent: str | None | bool = True) -> str:
        uid = str(uuid.uuid4())
        par = self.leaf if parent is True else (parent or None)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"uuid": uid, "parentUuid": par, "isSidechain": False, **obj}) + "\n")
        self.leaf = uid
        return uid

    def user(self, text: str) -> str:
        return self.add({"type": "user", "message": {"role": "user", "content": text}})

    def assistant(self, text: str) -> str:
        return self.add({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})

    def context(self, text: str, event: str = "UserPromptSubmit") -> str:
        return self.add(
            {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [text], "hookEvent": event}}
        )

    def compact(self) -> str:
        return self.add({"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"}, parent=None)


def _ctx(resp: dict[str, Any], event: str) -> str:
    assert resp["hookSpecificOutput"]["hookEventName"] == event
    return str(resp["hookSpecificOutput"]["additionalContext"])


def _env(repo: Path, **extra: str) -> dict[str, str]:
    return {
        "MEM_CLAUDE_HOOKS": "1",
        "MEM_WORKSPACE": str(repo),
        "MEM_PROFILE": "op-dev",
        "MEM_MODE": "mainline",
        "MEM_LAUNCH_NONCE": "launch-1",
        **extra,
    }


def _turn(t: Transcript, sid: str, env: dict[str, str], state: Path, prompt: str = "hi") -> dict[str, Any]:
    """One prompt: the hook runs before the prompt is written (as in Claude Code), then the turn is recorded."""
    resp = handle_claude_hook("UserPromptSubmit", {"session_id": sid, "transcript_path": str(t.path)}, env=env, state_base=state)
    t.user(prompt)
    if resp:
        t.context(_ctx(resp, "UserPromptSubmit"))
    t.assistant("ok")
    return resp


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    for k in ("MEM_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID",
              "CLAUDE_CODE_SESSION_ID", "MEM_CLIENT"):
        monkeypatch.delenv(k, raising=False)
    return _setup_store(tmp_path / "repo", "demo", state), state


def test_claude_hooks_inert_without_flag_and_refuse_mixed_generations(tmp_path: Path) -> None:
    state = tmp_path / "state"
    for ev in ("UserPromptSubmit", "SessionStart", "PreToolUse", "SubagentStart"):
        assert handle_claude_hook(ev, {"session_id": "s"}, env={}, state_base=state) == {}
    assert not state.exists()
    for other in ("MEM_CODEX_HOOKS", "MEM_AGY_HOOKS", "MEMORY_AGY_HOOKS"):
        with pytest.raises(FrozenPolicyError, match="Conflicting hook env"):
            handle_claude_hook("UserPromptSubmit", {"session_id": "s"}, env={"MEM_CLAUDE_HOOKS": "1", other: "1"}, state_base=state)


def test_claude_full_then_silent_then_delta_and_self_authored_skip(
    store: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = store
    sid = "claude-sess-1"
    t = Transcript(tmp_path / f"{sid}.jsonl")
    env = _env(repo)

    # A header typed by the user or echoed by a tool is not an injection.
    t.user("# Workspace memory - profile `op-dev` (injection deadbeef1234)")
    t.assistant("noted")

    full = _ctx(_turn(t, sid, env, state), "UserPromptSubmit")
    assert full.startswith("# Workspace memory - profile `op-dev` (injection ")
    assert "BASE_STATIC_SENTINEL" in full
    assert f"--conversation-id {sid}" in full
    assert _turn(t, sid, env, state) == {}

    (repo / ".memory" / "entries" / "hw" / "ext.md").write_text(
        '+++\ntitle = "External"\nauthority = "reference"\nwhen = "When ext"\n+++\n\nEXT_SENTINEL\n', encoding="utf-8"
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/ext=preload"], state_base=state)
    delta = _ctx(_turn(t, sid, env, state), "UserPromptSubmit")
    assert delta.startswith("# Workspace memory delta - profile `op-dev`")
    assert "EXT_SENTINEL" in delta and "BASE_STATIC_SENTINEL" not in delta
    assert _turn(t, sid, env, state) == {}

    # `mem publish` run by this session's own Bash tool (CLAUDE_CODE_SESSION_ID) is not echoed back.
    monkeypatch.setenv("MEM_CLIENT", "claude")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    assert active_conversation_identity_from_env() == ("claude", sid)
    (repo / ".memory" / "entries" / "hw" / "self.md").write_text(
        '+++\ntitle = "Self"\nauthority = "reference"\nwhen = "When self"\n+++\n\nSELF_SENTINEL\n', encoding="utf-8"
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/self=preload"], state_base=state)
    assert _turn(t, sid, env, state) == {}


def test_claude_compaction_recovery_branch_awareness_and_resume(store: tuple[Path, Path], tmp_path: Path) -> None:
    repo, state = store
    sid = "claude-sess-2"
    t = Transcript(tmp_path / f"{sid}.jsonl")
    env = _env(repo)
    _turn(t, sid, env, state)
    assert _turn(t, sid, env, state) == {}

    # /compact: SessionStart(compact) re-injects at once; the next prompt then adds nothing.
    t.compact()
    t.user("summary of the earlier conversation")
    resp = handle_claude_hook(
        "SessionStart", {"session_id": sid, "transcript_path": str(t.path), "source": "compact"}, env=env, state_base=state
    )
    t.context(_ctx(resp, "SessionStart"), event="SessionStart")
    assert "BASE_STATIC_SENTINEL" in _ctx(resp, "SessionStart")
    assert handle_claude_hook(
        "SessionStart", {"session_id": sid, "transcript_path": str(t.path), "source": "resume"}, env=env, state_base=state
    ) == {}
    assert _turn(t, sid, env, state) == {}

    # Compaction whose SessionStart hook never ran: the next prompt notices the injection is gone.
    t.compact()
    t.user("summary again")
    again = _ctx(_turn(t, sid, env, state), "UserPromptSubmit")
    assert "BASE_STATIC_SENTINEL" in again

    # A branch that forks off before the injection (rewind) does not count the abandoned branch's injection.
    fork_point = t.user("before rewind")
    t.assistant("ok")
    _ = _turn(t, sid, env, state)
    t.leaf = fork_point
    t.assistant("new branch")
    rewound = handle_claude_hook("UserPromptSubmit", {"session_id": sid, "transcript_path": str(t.path)}, env=env, state_base=state)
    assert rewound == {}  # the fork point is after the last injection, so the active branch still carries it

    t2 = Transcript(tmp_path / "claude-sess-3.jsonl")
    first = t2.user("start")
    t2.assistant("ok")
    resp3 = handle_claude_hook("UserPromptSubmit", {"session_id": "claude-sess-3", "transcript_path": str(t2.path)}, env=env, state_base=state)
    t2.context(_ctx(resp3, "UserPromptSubmit"))
    t2.assistant("ok")
    t2.leaf = first  # rewind to before the injection
    t2.assistant("rewound")
    assert "BASE_STATIC_SENTINEL" in _ctx(
        handle_claude_hook("UserPromptSubmit", {"session_id": "claude-sess-3", "transcript_path": str(t2.path)}, env=env, state_base=state),
        "UserPromptSubmit",
    )

    # `--resume` from a later `mclaude` launch keeps the conversation's profile...
    env_resume = _env(repo, MEM_PROFILE="reviewer", MEM_LAUNCH_NONCE="launch-2")
    assert _turn(t, sid, env_resume, state) == {}
    assert load_conv_state("claude", sid, base=state)["profile"] == "op-dev"
    # ...unless the profile was chosen explicitly at that launch.
    env_switch = _env(repo, MEM_PROFILE="reviewer", MEM_LAUNCH_NONCE="launch-3", MEM_EXPLICIT_PROFILE="1")
    switched = _ctx(_turn(t, sid, env_switch, state), "UserPromptSubmit")
    assert switched.startswith("# Workspace memory - profile `reviewer`")


def test_claude_subagent_profile_selection(store: tuple[Path, Path], tmp_path: Path) -> None:
    repo, state = store
    sid = "claude-sess-sub"
    t = Transcript(tmp_path / f"{sid}.jsonl")
    env = _env(repo)
    _turn(t, sid, env, state)

    def pre(prompt: str, tool_use_id: str, **extra: Any) -> dict[str, Any]:
        return handle_claude_hook(
            "PreToolUse",
            {"session_id": sid, "tool_name": "Agent", "tool_use_id": tool_use_id,
             "tool_input": {"prompt": prompt, "subagent_type": "general-purpose", **extra}},
            env=env, state_base=state,
        )

    def start(agent_id: str) -> dict[str, Any]:
        return handle_claude_hook(
            "SubagentStart", {"session_id": sid, "agent_id": agent_id, "agent_type": "general-purpose"},
            env=env, state_base=state,
        )

    # Other tools pass through untouched.
    assert handle_claude_hook("PreToolUse", {"session_id": sid, "tool_name": "Bash", "tool_input": {}}, env=env, state_base=state) == {}

    # A prompt without the header is denied with the choices.
    denied = pre("Review the diff", "t0")["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny"
    assert "Memory-Profile: <profile>" in denied["permissionDecisionReason"]
    for choice in ("`inherit`", "`none`", "`op-dev`", "`reviewer`"):
        assert choice in denied["permissionDecisionReason"]
    assert "Unknown profile" in pre("Memory-Profile: nope\nwork", "t0b")["hookSpecificOutput"]["permissionDecisionReason"]

    # A child with no recorded choice (e.g. a built-in agent) gets no memory.
    assert start("agent-unclaimed") == {}

    # `inherit` resolves to the parent's profile; the child is injected at SubagentStart.
    assert pre("Memory-Profile: inherit\nReview the diff", "t1") == {}
    ctx = _ctx(start("agent-a"), "SubagentStart")
    child = child_conversation_id(sid, "agent-a")
    assert ctx.startswith("# Workspace memory - profile `op-dev`")
    assert f"--conversation-id {child}" in ctx
    assert load_conv_state("claude", child, base=state)["profile"] == "op-dev"

    # Parallel launches with the same profile are fine; a different one waits for the next message.
    assert pre("Memory-Profile: reviewer\nA", "t2") == {}
    assert pre("Memory-Profile: reviewer\nB", "t3") == {}
    clash = pre("Memory-Profile: op-dev\nC", "t4")["hookSpecificOutput"]
    assert clash["permissionDecision"] == "deny" and "separate message" in clash["permissionDecisionReason"]
    assert _ctx(start("agent-b"), "SubagentStart").startswith("# Workspace memory - profile `reviewer`")
    assert _ctx(start("agent-c"), "SubagentStart").startswith("# Workspace memory - profile `reviewer`")
    assert pre("Memory-Profile: op-dev\nC", "t4") == {}

    # A launch that failed before its subagent started is dropped, so it never reaches a later child.
    handle_claude_hook("PostToolUseFailure", {"session_id": sid, "tool_name": "Agent", "tool_use_id": "t4",
                                              "tool_input": {}}, env=env, state_base=state)
    assert start("agent-d") == {}

    # `none` binds the child to no memory at all.
    assert pre("Memory-Profile: none\nD", "t5") == {}
    assert start("agent-e") == {}
    assert load_conv_state("claude", child_conversation_id(sid, "agent-e"), base=state)["profile"] == "none"

    # Subagent prompts never touch the parent's own injection chain.
    assert _turn(t, sid, env, state) == {}


def test_claude_plugin_is_pinned_and_inert_without_flag(tmp_path: Path) -> None:
    fake_mem = tmp_path / "bin" / "mem"
    fake_mem.parent.mkdir()
    fake_mem.write_text("#!/bin/sh\necho CALLED \"$@\"\n", encoding="utf-8")
    fake_mem.chmod(0o755)
    files = claude_plugin_files(mem_bin=str(fake_mem))
    hooks = json.loads(files["hooks/hooks.json"])["hooks"]
    assert set(hooks) == {"UserPromptSubmit", "SessionStart", "PreToolUse", "SubagentStart", "PostToolUse", "PostToolUseFailure"}
    assert hooks["SessionStart"][0]["matcher"] == "compact"
    assert hooks["PreToolUse"][0]["matcher"] == "Agent|Task"

    cmd = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    off = subprocess.run(cmd, shell=True, input="{}", capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert off.stdout.strip() == "{}"
    on = subprocess.run(cmd, shell=True, input="{}", capture_output=True, text=True,
                        env={"PATH": "/usr/bin:/bin", "MEM_CLAUDE_HOOKS": "1"})
    assert on.stdout.strip() == "CALLED hook claude UserPromptSubmit"

    d1 = prepare_claude_plugin_dir(mem_bin=str(fake_mem), base=tmp_path / "state")
    d2 = prepare_claude_plugin_dir(mem_bin=str(fake_mem), base=tmp_path / "state")
    assert d1 == d2
    assert json.loads((d1 / ".claude-plugin" / "plugin.json").read_text())["name"] == "mem-v4"


def test_mclaude_launches_with_hooks_and_allows_resume(
    store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = store
    monkeypatch.delenv("MEM_CLAUDE_NO_HOOKS", raising=False)
    monkeypatch.delenv("MEM_FROZEN_MANIFEST", raising=False)
    monkeypatch.setenv("MEM_CLAUDE_BIN", "claude")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer-session")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_execvpe(file: str, argv: list[str], env: dict[str, str]) -> None:
        calls.append((list(argv), dict(env)))
        raise RuntimeError("STOP_EXEC")

    monkeypatch.setattr(os, "execvpe", fake_execvpe)
    with pytest.raises(RuntimeError, match="STOP_EXEC"):
        run_client_launcher("claude", ["--mem-ws", str(repo), "--profile", "op-dev", "--resume", "abc"])
    argv, env = calls[-1]
    assert argv[:2] == ["claude", "--plugin-dir"] and argv[3:] == ["--resume", "abc"]
    assert (Path(argv[2]) / "hooks" / "hooks.json").is_file()
    assert env["MEM_CLAUDE_HOOKS"] == "1" and env["MEM_EXPLICIT_PROFILE"] == "1"
    assert env["MEM_CLIENT"] == "claude" and env["MEM_PROFILE"] == "op-dev"
    assert "CLAUDE_CODE_SESSION_ID" not in env

    # File-backed fallback keeps its old limits.
    monkeypatch.setenv("MEM_CLAUDE_NO_HOOKS", "1")
    with pytest.raises(Exception, match="resume"):
        run_client_launcher("claude", ["--mem-ws", str(repo), "--profile", "op-dev", "--resume", "abc"])
    with pytest.raises(RuntimeError, match="STOP_EXEC"):
        run_client_launcher("claude", ["--mem-ws", str(repo), "--profile", "op-dev", "-p", "hi"])
    assert calls[-1][0][1] == "--append-system-prompt-file"
