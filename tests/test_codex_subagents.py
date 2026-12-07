"""Tests for parent-selected memory of native Codex subagents (memory roles: `spawn_agent` `agent_type`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mem.drivers.codex_hooks import codex_memory_role_overrides, handle_codex_hook
from mem.engine.sync import publish_bindings
from mem.store.runtime import load_conv_state

ROOT = "019a0000-0000-7000-8000-000000000001"


def _setup_store(root: Path, state: Path) -> Path:
    mem = root / ".memory"
    (mem / "entries" / "hw").mkdir(parents=True)
    (mem / "profiles").mkdir(parents=True)
    (mem / "bindings").mkdir(parents=True)
    (mem / "memory.toml").write_text('schema = 4\nstore = "demo"\n', encoding="utf-8")
    (mem / "entries" / "hw" / "base.md").write_text(
        '+++\ntitle = "Base Rule"\nauthority = "reference"\nwhen = "When base applies"\n+++\n\nBASE_STATIC_SENTINEL\n',
        encoding="utf-8",
    )
    (mem / "entries" / "hw" / "review.md").write_text(
        '+++\ntitle = "Review Rule"\nauthority = "reference"\nwhen = "When reviewing"\n+++\n\nREVIEW_SENTINEL\n',
        encoding="utf-8",
    )
    (mem / "profiles" / "op-dev.toml").write_text('schema = 4\nid = "op-dev"\ntitle = "Op Dev"\nscopes = ["**"]\n', encoding="utf-8")
    (mem / "profiles" / "code-review.toml").write_text(
        'schema = 4\nid = "code-review"\ntitle = "Code Review"\nscopes = ["**"]\n', encoding="utf-8"
    )
    publish_bindings(root, profile="op-dev", bind_args=["demo://hw/base=preload", "demo://hw/review=omit"], state_base=state)
    publish_bindings(root, profile="code-review", bind_args=["demo://hw/base=omit", "demo://hw/review=preload"], state_base=state)
    return root


def _line(path: Path, obj: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


def _dev(text: str) -> dict[str, Any]:
    return {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                  "content": [{"type": "input_text", "text": text}]}}


def _meta(thread_id: str, *, parent: str | None = None, agent_path: str | None = None) -> dict[str, Any]:
    pl: dict[str, Any] = {"id": thread_id, "session_id": ROOT}
    if parent:
        pl.update({"parent_thread_id": parent, "agent_path": agent_path, "thread_source": "subagent",
                   "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent, "agent_path": agent_path}}}})
    return {"type": "session_meta", "payload": pl}


@pytest.fixture()
def env_and_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], Path, Path]:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    for k in ("MEM_CONVERSATION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID", "MEM_CLIENT", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(k, raising=False)
    repo = _setup_store(tmp_path / "repo", state)
    env = {"MEM_CODEX_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev", "MEM_LAUNCH_NONCE": "n1"}
    root_rollout = tmp_path / "root.jsonl"
    _line(root_rollout, _meta(ROOT))
    resp = handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "transcript_path": str(root_rollout)}, env=env, state_base=state)
    _line(root_rollout, _dev(resp["hookSpecificOutput"]["additionalContext"]))
    return env, root_rollout, state


def _spawn(env: dict[str, str], state: Path, agent_type: str | None, *, agent_id: str | None = None,
           fork_turns: str = "none") -> dict[str, Any]:
    tool_input: dict[str, Any] = {"task_name": "t", "fork_turns": fork_turns, "message": "gAAAAAB-encrypted"}
    if agent_type is not None:
        tool_input["agent_type"] = agent_type
    payload: dict[str, Any] = {"session_id": ROOT, "tool_name": "collaborationspawn_agent", "tool_input": tool_input}
    if agent_id:
        payload["agent_id"] = agent_id
    return handle_codex_hook("PreToolUse", payload, env=env, state_base=state)


def _child(tmp_path: Path, root_rollout: Path, thread_id: str, agent_path: str, *, parent: str = ROOT,
           fork: bool = True) -> Path:
    p = tmp_path / f"{thread_id}.jsonl"
    _line(p, _meta(thread_id, parent=parent, agent_path=agent_path))
    if fork:
        for line in root_rollout.read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            if obj.get("type") != "session_meta":
                _line(p, obj)
    return p


def _start(env: dict[str, str], state: Path, thread_id: str, rollout: Path, agent_type: str) -> dict[str, Any]:
    return handle_codex_hook(
        "SubagentStart",
        {"session_id": ROOT, "agent_id": thread_id, "agent_type": agent_type, "transcript_path": str(rollout)},
        env=env, state_base=state,
    )


def test_role_overrides_register_every_choice() -> None:
    args = codex_memory_role_overrides([("all-lazy", "All entries on-demand"), ("none", "No memory"), ("demo:op-dev", "Op")])
    keys = [a.split("=", 1)[0] for a in args[1::2]]
    assert args[0::2] == ["-c"] * len(keys)
    assert keys == [
        "agents.mem-inherit.description",
        "agents.mem-all-lazy.description",
        "agents.mem-none.description",
        "agents.mem-demo:op-dev.description",
    ]
    assert all(json.loads(a.split("=", 1)[1]).startswith("General-purpose subagent") for a in args[1::2])


def test_spawn_requires_a_memory_role(env_and_root: tuple[dict[str, str], Path, Path]) -> None:
    env, _, state = env_and_root
    for agent_type in (None, "default", "explorer", "worker"):
        deny = _spawn(env, state, agent_type)["hookSpecificOutput"]
        assert deny["permissionDecision"] == "deny"
        for role in ("`mem-inherit`", "`mem-none`", "`mem-op-dev`", "`mem-code-review`"):
            assert role in deny["permissionDecisionReason"]
        assert "fork_turns" in deny["permissionDecisionReason"]
    assert "Unknown profile" in _spawn(env, state, "mem-nope")["hookSpecificOutput"]["permissionDecisionReason"]
    assert _spawn(env, state, "my-reviewer") == {}  # a role the user defined: allowed, starts without memory
    assert _spawn(env, state, "mem-code-review") == {}
    assert _spawn(env, state, "mem-inherit", fork_turns="all") == {}
    assert handle_codex_hook("PreToolUse", {"session_id": ROOT, "tool_name": "exec_command", "tool_input": {}},
                             env=env, state_base=state) == {}


def test_subagent_gets_the_chosen_profile(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    child = "019a0000-0000-7000-8000-0000000000c1"
    rollout = _child(tmp_path, root_rollout, child, "/root/review", fork=False)
    ctx = _start(env, state, child, rollout, "mem-code-review")["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SubagentStart"
    text = ctx["additionalContext"]
    assert text.startswith("# Workspace memory - profile `code-review`")
    assert "REVIEW_SENTINEL" in text and f"--conversation-id {child}" in text
    cst = load_conv_state("codex", child, base=state)
    assert cst["profile"] == "code-review" and cst["parent_conversation_id"] == ROOT

    # A child of any other type gets nothing and no state.
    other = "019a0000-0000-7000-8000-0000000000c2"
    assert _start(env, state, other, _child(tmp_path, root_rollout, other, "/root/x", fork=False), "default") == {}
    assert load_conv_state("codex", other, base=state) == {}

    # The child's own later hooks run against the child's conversation, never the parent's chain.
    _line(rollout, _dev(text))
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "agent_id": child, "transcript_path": str(rollout)},
                             env=env, state_base=state) == {}
    assert load_conv_state("codex", ROOT, base=state)["profile"] == "op-dev"
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "transcript_path": str(root_rollout)},
                             env=env, state_base=state) == {}


def test_forked_child_inheriting_profile_gets_no_duplicate(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    child = "019a0000-0000-7000-8000-0000000000f1"
    rollout = _child(tmp_path, root_rollout, child, "/root/fix_tests", fork=True)
    assert _start(env, state, child, rollout, "mem-inherit") == {}
    assert load_conv_state("codex", child, base=state)["profile"] == "op-dev"

    # Without the parent's history (fork_turns="none") the same choice injects in full.
    child2 = "019a0000-0000-7000-8000-0000000000f2"
    rollout2 = _child(tmp_path, root_rollout, child2, "/root/fix_more", fork=False)
    assert "BASE_STATIC_SENTINEL" in _start(env, state, child2, rollout2, "mem-inherit")["hookSpecificOutput"]["additionalContext"]


def test_none_and_nested_spawns(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    child = "019a0000-0000-7000-8000-0000000000a1"
    rollout = _child(tmp_path, root_rollout, child, "/root/scratch", fork=False)
    assert _start(env, state, child, rollout, "mem-none") == {}
    assert load_conv_state("codex", child, base=state)["profile"] == "none"
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "agent_id": child, "transcript_path": str(rollout)},
                             env=env, state_base=state) == {}

    # A grandchild of a `none` child that inherits gets `none`; one given an explicit profile gets it.
    assert _spawn(env, state, "mem-inherit", agent_id=child) == {}
    gc = "019a0000-0000-7000-8000-0000000000a2"
    assert _start(env, state, gc, _child(tmp_path, root_rollout, gc, "/root/scratch/deeper", parent=child, fork=False),
                  "mem-inherit") == {}
    assert load_conv_state("codex", gc, base=state)["profile"] == "none"
    gc2 = "019a0000-0000-7000-8000-0000000000a3"
    gc2_rollout = _child(tmp_path, root_rollout, gc2, "/root/scratch/reviewer", parent=child, fork=False)
    assert "REVIEW_SENTINEL" in _start(env, state, gc2, gc2_rollout, "mem-code-review")["hookSpecificOutput"]["additionalContext"]
