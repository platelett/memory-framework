"""Tests for parent-selected memory of native Codex subagents (`spawn_agent` -> `SubagentStart`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mem.drivers.codex_hooks import handle_codex_hook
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


def _spawn(env: dict[str, str], state: Path, task_name: str, *, agent_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"session_id": ROOT, "tool_name": "collaborationspawn_agent",
                               "tool_input": {"task_name": task_name, "message": "gAAAAAB-encrypted"}}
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


def _start(env: dict[str, str], state: Path, thread_id: str, rollout: Path) -> dict[str, Any]:
    return handle_codex_hook(
        "SubagentStart",
        {"session_id": ROOT, "agent_id": thread_id, "agent_type": "default", "transcript_path": str(rollout)},
        env=env, state_base=state,
    )


def test_spawn_requires_a_profile_in_task_name(env_and_root: tuple[dict[str, str], Path, Path]) -> None:
    env, _, state = env_and_root
    deny = _spawn(env, state, "review_api")["hookSpecificOutput"]
    assert deny["permissionDecision"] == "deny"
    reason = deny["permissionDecisionReason"]
    for option in ("`__mem_inherit`", "`__mem_none`", "`__mem_op_dev` (`op-dev`)", "`__mem_code_review` (`code-review`)"):
        assert option in reason
    assert "fork_turns" in reason
    assert "Unknown profile" in _spawn(env, state, "review_api__mem_nope")["hookSpecificOutput"]["permissionDecisionReason"]
    assert handle_codex_hook("PreToolUse", {"session_id": ROOT, "tool_name": "exec_command", "tool_input": {}},
                             env=env, state_base=state) == {}


def test_subagent_gets_the_chosen_profile(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    assert _spawn(env, state, "review_api__mem_code_review") == {}
    child = "019a0000-0000-7000-8000-0000000000c1"
    rollout = _child(tmp_path, root_rollout, child, "/root/review_api__mem_code_review", fork=False)
    ctx = _start(env, state, child, rollout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SubagentStart"
    text = ctx["additionalContext"]
    assert text.startswith("# Workspace memory - profile `code-review`")
    assert "REVIEW_SENTINEL" in text and f"--conversation-id {child}" in text
    cst = load_conv_state("codex", child, base=state)
    assert cst["profile"] == "code-review" and cst["parent_conversation_id"] == ROOT

    # The choice is consumed: a second start of the same name gets nothing.
    assert _start(env, state, "019a0000-0000-7000-8000-0000000000c2", rollout) == {}

    # The child's own later hooks run against the child's conversation, never the parent's chain.
    _line(rollout, _dev(text))
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "agent_id": child, "transcript_path": str(rollout)},
                             env=env, state_base=state) == {}
    assert load_conv_state("codex", ROOT, base=state)["profile"] == "op-dev"
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "transcript_path": str(root_rollout)},
                             env=env, state_base=state) == {}


def test_forked_child_inheriting_profile_gets_no_duplicate(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    assert _spawn(env, state, "fix_tests__mem_inherit") == {}
    child = "019a0000-0000-7000-8000-0000000000f1"
    rollout = _child(tmp_path, root_rollout, child, "/root/fix_tests__mem_inherit", fork=True)
    assert _start(env, state, child, rollout) == {}
    assert load_conv_state("codex", child, base=state)["profile"] == "op-dev"

    # Without the parent's history (fork_turns="none") the same choice injects in full.
    assert _spawn(env, state, "fix_more__mem_inherit") == {}
    child2 = "019a0000-0000-7000-8000-0000000000f2"
    rollout2 = _child(tmp_path, root_rollout, child2, "/root/fix_more__mem_inherit", fork=False)
    assert "BASE_STATIC_SENTINEL" in _start(env, state, child2, rollout2)["hookSpecificOutput"]["additionalContext"]


def test_none_and_nested_spawns(env_and_root: tuple[dict[str, str], Path, Path], tmp_path: Path) -> None:
    env, root_rollout, state = env_and_root
    assert _spawn(env, state, "scratch__mem_none") == {}
    child = "019a0000-0000-7000-8000-0000000000a1"
    rollout = _child(tmp_path, root_rollout, child, "/root/scratch__mem_none", fork=False)
    assert _start(env, state, child, rollout) == {}
    assert load_conv_state("codex", child, base=state)["profile"] == "none"
    # A child without memory stays inert for its own prompts.
    assert handle_codex_hook("UserPromptSubmit", {"session_id": ROOT, "agent_id": child, "transcript_path": str(rollout)},
                             env=env, state_base=state) == {}

    # A grandchild spawned by a `none` child inherits `none`; one spawned with an explicit profile gets it.
    assert _spawn(env, state, "deeper__mem_inherit", agent_id=child) == {}
    gc = "019a0000-0000-7000-8000-0000000000a2"
    gc_rollout = _child(tmp_path, root_rollout, gc, "/root/scratch__mem_none/deeper__mem_inherit", parent=child, fork=False)
    assert _start(env, state, gc, gc_rollout) == {}
    assert _spawn(env, state, "reviewer__mem_code_review", agent_id=child) == {}
    gc2 = "019a0000-0000-7000-8000-0000000000a3"
    gc2_rollout = _child(tmp_path, root_rollout, gc2, "/root/scratch__mem_none/reviewer__mem_code_review", parent=child, fork=False)
    assert "REVIEW_SENTINEL" in _start(env, state, gc2, gc2_rollout)["hookSpecificOutput"]["additionalContext"]
