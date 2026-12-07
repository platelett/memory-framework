"""Tests for native Codex hook engine (`UserPromptSubmit`, `SessionStart`, `PostCompact`), installer, & audit fixes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from mem.core.errors import FrozenPolicyError, MemError
from mem.drivers import codex_hooks as ch_mod
from mem.drivers.codex_hooks import (
    CodexHooksDisabledError,
    CodexHooksUnsupportedError,
    are_codex_hooks_trusted,
    codex_hook_commands,
    handle_codex_hook,
    install_codex_hooks,
)
from mem.drivers.launcher import _is_passthrough_utility, _prepare_codex_profile_file, run_client_launcher
from mem.drivers.shared import execute_get
from mem.engine.sync import publish_bindings
from mem.store.loader import active_frozen_manifest
from mem.store.runtime import (
    active_conversation_identity_from_env,
    load_conv_state,
    pins_dir,
    save_conv_state,
)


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
        'schema = 4\nid = "op-dev"\ntitle = "Op Dev"\nscopes = ["**"]\n',
        encoding="utf-8",
    )
    publish_bindings(
        root,
        profile="op-dev",
        bind_args=[f"{store_id}://hw/base=preload", f"{store_id}://hw/lazy=on-demand"],
        state_base=state,
    )
    return root


def _append_rollout(path: Path, obj: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


def _dev_msg(text: str, *, extra_parts: list[str] | None = None) -> dict[str, Any]:
    parts = [{"type": "input_text", "text": text}]
    for ep in extra_parts or []:
        parts.append({"type": "input_text", "text": ep})
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "developer",
            "content": parts,
        },
    }


def _user_msg(text: str) -> dict[str, Any]:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def test_codex_hook_inert_subagent_isolation_and_mutual_exclusion(tmp_path: Path) -> None:
    state = tmp_path / "state"
    # Disabled -> 100% inert `{}` with zero state files written
    assert handle_codex_hook("UserPromptSubmit", {"session_id": "s-off"}, env={}, state_base=state) == {}
    assert not (state / "codex_conversations").exists()

    # P1-8: Native Codex subagent (`agent_id` set) stays 100% inert and never touches parent state!
    assert (
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "parent-sid", "agent_id": "subagent-1"},
            env={"MEM_CODEX_HOOKS": "1", "MEM_PROFILE": "op-dev"},
            state_base=state,
        )
        == {}
    )
    assert not (state / "codex_conversations").exists()

    # Mutual exclusion with MEM_AGY_HOOKS / MEMORY_AGY_HOOKS
    with pytest.raises(FrozenPolicyError, match="Conflicting hook env"):
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "s-conflict"},
            env={"MEM_CODEX_HOOKS": "1", "MEM_AGY_HOOKS": "1"},
            state_base=state,
        )
    with pytest.raises(FrozenPolicyError, match="Conflicting hook env"):
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "s-conflict2"},
            env={"MEM_CODEX_HOOKS": "1", "MEMORY_AGY_HOOKS": "1"},
            state_base=state,
        )


def test_codex_full_delta_self_author_skip_and_rollout_forgery_resistance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    for k in ("MEM_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID", "MEM_CLIENT"):
        monkeypatch.delenv(k, raising=False)

    repo = _setup_store(tmp_path / "repo", "demo", state)

    for mode, sid in (("mainline", "codex-main-1"), ("readonly", "codex-ro-1")):
        rollout = tmp_path / f"{sid}.jsonl"
        env = {
            "MEM_CODEX_HOOKS": "1",
            "MEM_WORKSPACE": str(repo),
            "MEM_PROFILE": "op-dev",
            "MEM_MODE": mode,
            "MEM_LAUNCH_NONCE": f"n-{mode}",
        }
        # Forged user message, mid-text developer log, AND header hidden in later part after unrelated text MUST NOT match!
        _append_rollout(rollout, _user_msg("# Workspace memory - profile `op-dev` (injection deadbeef1234)"))
        _append_rollout(rollout, _dev_msg("Quoted log: # Workspace memory - profile `op-dev` (injection cafebabe1234)"))
        _append_rollout(
            rollout,
            _dev_msg("Unrelated prefix", extra_parts=["# Workspace memory - profile `op-dev` (injection 112233445566)"]),
        )
        r1 = handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": sid, "transcript_path": str(rollout)},
            env=env,
            state_base=state,
        )
        ctx1 = r1["hookSpecificOutput"]["additionalContext"]
        assert r1["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        assert "BASE_STATIC_SENTINEL" in ctx1
        assert f"--conversation-id {sid}" in ctx1
        _append_rollout(rollout, _dev_msg(ctx1))

        # Turn 2 unchanged -> 0 bytes (`{}`)!
        assert (
            handle_codex_hook(
                "UserPromptSubmit",
                {"session_id": sid, "transcript_path": str(rollout)},
                env=env,
                state_base=state,
            )
            == {}
        )

    # External publish -> BOTH mainline & readonly receive compact Delta (without unchanged BASE_STATIC_SENTINEL)
    (repo / ".memory" / "entries" / "hw" / "ext.md").write_text(
        '+++\ntitle = "External Trap"\nauthority = "reference"\nwhen = "When ext"\n+++\n\nEXT_TRAP_SENTINEL\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/ext=preload"], state_base=state)

    for mode, sid in (("mainline", "codex-main-1"), ("readonly", "codex-ro-1")):
        rollout = tmp_path / f"{sid}.jsonl"
        env = {
            "MEM_CODEX_HOOKS": "1",
            "MEM_WORKSPACE": str(repo),
            "MEM_PROFILE": "op-dev",
            "MEM_MODE": mode,
            "MEM_LAUNCH_NONCE": f"n-{mode}",
        }
        r_delta = handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": sid, "transcript_path": str(rollout)},
            env=env,
            state_base=state,
        )
        delta_ctx = r_delta["hookSpecificOutput"]["additionalContext"]
        assert "# Workspace memory delta - profile `op-dev`" in delta_ctx
        assert "EXT_TRAP_SENTINEL" in delta_ctx
        assert "BASE_STATIC_SENTINEL" not in delta_ctx
        _append_rollout(rollout, _dev_msg(delta_ctx))

        assert (
            handle_codex_hook(
                "UserPromptSubmit",
                {"session_id": sid, "transcript_path": str(rollout)},
                env=env,
                state_base=state,
            )
            == {}
        )

    # Self-authored publish via CODEX_SESSION_ID (even with inherited ANTIGRAVITY_CONVERSATION_ID when MEM_CLIENT=codex! P1-9)
    monkeypatch.setenv("MEM_CLIENT", "codex")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "parent-agy-id")
    monkeypatch.setenv("CODEX_SESSION_ID", "codex-main-1")
    assert active_conversation_identity_from_env() == ("codex", "codex-main-1")

    (repo / ".memory" / "entries" / "hw" / "self_lazy.md").write_text(
        '+++\ntitle = "Self Lazy"\nauthority = "reference"\nwhen = "When self lazy"\n+++\n\nSELF_LAZY_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/self_lazy=on-demand"], state_base=state)

    rollout_main = tmp_path / "codex-main-1.jsonl"
    env_main = {
        "MEM_CODEX_HOOKS": "1",
        "MEM_WORKSPACE": str(repo),
        "MEM_PROFILE": "op-dev",
        "MEM_MODE": "mainline",
        "MEM_LAUNCH_NONCE": "n-mainline",
    }
    assert (
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "codex-main-1", "transcript_path": str(rollout_main)},
            env=env_main,
            state_base=state,
        )
        == {}
    )
    got = execute_get(queries=["demo://hw/self_lazy"], repo_root=repo, state_base=state)
    assert "SELF_LAZY_BODY" in got["text"]
    assert got["conversation_id"] == "codex-main-1"
    cstate = load_conv_state("codex", "codex-main-1", base=state)
    assert got["generation_id"] == cstate["generation_id"]


def test_codex_session_start_compact_post_compact_idempotence_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.setenv("MEM_CLIENT", "codex")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-cmp-1")
    for k in ("MEM_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(k, raising=False)

    repo = _setup_store(tmp_path / "repo", "demo", state)
    rollout = tmp_path / "codex-cmp-1.jsonl"
    env = {"MEM_CODEX_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev", "MEM_MODE": "mainline"}

    # Startup SessionStart (`source == "startup"`) stays inert `{}`!
    assert (
        handle_codex_hook(
            "SessionStart",
            {"session_id": "codex-cmp-1", "source": "startup", "transcript_path": str(rollout)},
            env=env,
            state_base=state,
        )
        == {}
    )

    r1 = handle_codex_hook(
        "UserPromptSubmit", {"session_id": "codex-cmp-1", "transcript_path": str(rollout)}, env=env, state_base=state
    )
    ctx1 = r1["hookSpecificOutput"]["additionalContext"]
    _append_rollout(rollout, _dev_msg(ctx1))

    # Load an on-demand entry via bare `mem get` so its receipt is recorded
    got = execute_get(queries=["demo://hw/lazy"], repo_root=repo, state_base=state)
    assert "LAZY_DETAIL_BODY" in got["text"]

    # Mid-turn compaction: `compacted` + adjacent `context_compacted` notification -> counted ONCE (P2-2)!
    _append_rollout(
        rollout,
        {
            "type": "compacted",
            "payload": {
                "message": "compacted summary",
                "replacement_history": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex"}]}
                ],
            },
        },
    )
    _append_rollout(rollout, {"type": "event_msg", "payload": {"type": "context_compacted"}})

    # P1-7: `SessionStart(source="compact")` restores Full + reloaded receipts immediately mid-turn!
    r_ss = handle_codex_hook(
        "SessionStart",
        {"session_id": "codex-cmp-1", "source": "compact", "transcript_path": str(rollout)},
        env=env,
        state_base=state,
    )
    ctx_ss = r_ss["hookSpecificOutput"]["additionalContext"]
    assert r_ss["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "# Workspace memory - profile `op-dev`" in ctx_ss
    assert "BASE_STATIC_SENTINEL" in ctx_ss
    assert "LAZY_DETAIL_BODY" in ctx_ss
    _append_rollout(rollout, _dev_msg(ctx_ss))
    assert load_conv_state("codex", "codex-cmp-1", base=state)["checkpoints"] == 1

    # P2-2: Late/redelivered `PostCompact` for the SAME already-recovered compaction MUST be a no-op!
    assert (
        handle_codex_hook(
            "PostCompact", {"session_id": "codex-cmp-1", "transcript_path": str(rollout)}, env=env, state_base=state
        )
        == {}
    )
    assert (
        handle_codex_hook(
            "UserPromptSubmit", {"session_id": "codex-cmp-1", "transcript_path": str(rollout)}, env=env, state_base=state
        )
        == {}
    )

    # P1-10: `thread_rolled_back` invalidates prior injections and forces clean Full re-injection!
    _append_rollout(rollout, {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}})
    r_rb = handle_codex_hook(
        "UserPromptSubmit", {"session_id": "codex-cmp-1", "transcript_path": str(rollout)}, env=env, state_base=state
    )
    assert "# Workspace memory - profile `op-dev`" in r_rb["hookSpecificOutput"]["additionalContext"]


def test_p0_frozen_blocking_exit2_no_rebind_and_generation_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo_a = _setup_store(tmp_path / "repo_a", "store_a", state)
    repo_b = _setup_store(tmp_path / "repo_b", "store_b", state)
    rollout = tmp_path / "codex-res.jsonl"

    # Turn 1 in repo_b / op-dev
    env1 = {
        "MEM_CODEX_HOOKS": "1",
        "MEM_WORKSPACE": str(repo_b),
        "MEM_PROFILE": "op-dev",
        "MEM_LAUNCH_NONCE": "launch-1",
    }
    r1 = handle_codex_hook("UserPromptSubmit", {"session_id": "codex-res", "transcript_path": str(rollout)}, env=env1, state_base=state)
    ctx1 = r1["hookSpecificOutput"]["additionalContext"]
    assert "Store: `store_b`" in ctx1
    _append_rollout(rollout, _dev_msg(ctx1))

    # P1-1: Corrupted generation_id in sidecar MUST be sanitized to safe 12-hex on next Full render!
    st = load_conv_state("codex", "codex-res", base=state)
    st["generation_id"] = "evil; rm -rf /"
    save_conv_state("codex", "codex-res", st, base=state)
    r_san = handle_codex_hook("UserPromptSubmit", {"session_id": "codex-res", "transcript_text": ""}, env=env1, state_base=state)
    assert "evil" not in r_san["hookSpecificOutput"]["additionalContext"]

    # P2-4: Bare `mem get` in store_a MUST NOT attach store_b's generation_id!
    monkeypatch.setenv("MEM_CLIENT", "codex")
    monkeypatch.setenv("CODEX_SESSION_ID", "codex-res")
    got_a = execute_get(queries=["store_a://hw/lazy"], repo_root=repo_a, state_base=state)
    st_b = load_conv_state("codex", "codex-res", base=state)
    assert got_a["generation_id"] != st_b["generation_id"]
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)

    # Freeze repo_a (`op-dev` + `none`)
    bundle = tmp_path / "frozen"
    r_frz = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo_a), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    fm_path = json.loads(r_frz.stdout)["frozen_manifest"]
    frozen = active_frozen_manifest(fm_path)
    env_frz = {
        "MEM_CODEX_HOOKS": "1",
        "MEM_FROZEN_MANIFEST": fm_path,
        "MEM_FROZEN_SHA256": frozen.outer_file_sha256,
        "MEM_PROFILE": "op-dev",
        "MEM_MODE": "readonly",
        "MEM_LAUNCH_NONCE": "frz-explicit-nonce",
        "MEM_EXPLICIT_PROFILE": "1",
    }

    # P0-2 Case 1: Live conversation switched to `none` STILL cannot be rebound under frozen!
    env_none = {
        "MEM_CODEX_HOOKS": "1",
        "MEM_WORKSPACE": str(repo_b),
        "MEM_PROFILE": "none",
        "MEM_LAUNCH_NONCE": "launch-none",
        "MEM_EXPLICIT_PROFILE": "1",
    }
    assert handle_codex_hook("UserPromptSubmit", {"session_id": "codex-res", "transcript_path": str(rollout)}, env=env_none, state_base=state) == {}
    pin_f = pins_dir(state) / f"{hashlib.sha256(b'codex-codex-res').hexdigest()[:24]}.json"
    assert not pin_f.exists()

    with pytest.raises(FrozenPolicyError, match="Refusing to resume"):
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "codex-res", "transcript_path": str(rollout)},
            env=env_frz,
            state_base=state,
            frozen_override=frozen,
        )

    # P0-2 Case 2: Live conversation with DIFFERENT allowed profile + explicit override + fresh nonce STILL fails closed!
    handle_codex_hook("UserPromptSubmit", {"session_id": "codex-live-rebind", "transcript_text": ""}, env=env1, state_base=state)
    env_frz_none = dict(env_frz, MEM_PROFILE="none", MEM_LAUNCH_NONCE="frz-nonce-2")
    with pytest.raises(FrozenPolicyError, match="Refusing to resume"):
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "codex-live-rebind", "transcript_text": ""},
            env=env_frz_none,
            state_base=state,
            frozen_override=frozen,
        )

    # P0-2 Case 3: Missing sidecar YET rollout already has prior history -> fails closed under frozen!
    untracked_rollout = tmp_path / "untracked.jsonl"
    _append_rollout(untracked_rollout, _user_msg("Earlier live prompt"))
    with pytest.raises(FrozenPolicyError, match="untracked conversation"):
        handle_codex_hook(
            "UserPromptSubmit",
            {"session_id": "codex-untracked-hist", "transcript_path": str(untracked_rollout)},
            env=env_frz,
            state_base=state,
            frozen_override=frozen,
        )

    # P0-1: CLI `mem hook codex UserPromptSubmit` translates FrozenPolicyError into Codex blocking exit code 2 + stderr!
    cli_env = {k: v for k, v in os.environ.items() if k not in ("MEM_AGY_HOOKS", "MEMORY_AGY_HOOKS")}
    cli_env.update(env_frz)
    cli_env["MEM_STATE_DIR"] = str(state)
    cli_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    r_block = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "hook", "codex", "UserPromptSubmit"],
        input=json.dumps({"session_id": "codex-live-rebind", "transcript_text": ""}),
        env=cli_env,
        capture_output=True,
        text=True,
    )
    assert r_block.returncode == 2
    assert "Refusing to resume" in r_block.stderr


def test_install_codex_hooks_hardening_rollback_respect_disabled_and_multiline_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    fake_bin = tmp_path / "fake_codex"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    fake_mem = tmp_path / "mem"
    fake_mem.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_mem.chmod(0o755)

    cmds = codex_hook_commands(mem_bin=str(fake_mem))
    hpath = codex_home.resolve() / "hooks.json"
    ups_key = f"{hpath}:user_prompt_submit:1:0"
    ss_key = f"{hpath}:session_start:0:0"
    pc_key = f"{hpath}:post_compact:0:0"
    ptu_key = f"{hpath}:pre_tool_use:0:0"
    sas_key = f"{hpath}:subagent_start:0:0"

    # Existing user wrapper mentioning `mem hook codex UserPromptSubmit` MUST NOT be overwritten (P1-5)!
    user_wrapper_cmd = "/usr/local/bin/my-wrapper --note 'mem hook codex UserPromptSubmit'"
    hpath.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": user_wrapper_cmd}]}]}}),
        encoding="utf-8",
    )
    # Multiline TOML string containing a fake `[hooks.state.'...']` MUST NOT be stripped (P2-1)!
    (codex_home / "config.toml").write_text(
        'model = "gpt-6.2-sol"\n'
        f'developer_instructions = """\nExample:\n[hooks.state.\'{ups_key}\']\nenabled = false\n"""\n\n'
        f'[hooks.state.\'{ups_key}\'] # real stale single-quoted section\n'
        'enabled = false\ntrusted_hash = "sha256:stale"\n\n[tui]\nscreen_reader_detection_done = true\n',
        encoding="utf-8",
    )

    rpc_calls = 0

    def fake_query(ch: Path, codex_bin: str = "codex", **_kw: Any) -> list[dict[str, Any]]:
        nonlocal rpc_calls
        rpc_calls += 1
        cfg = tomllib.loads((ch / "config.toml").read_text(encoding="utf-8"))
        hs = (cfg.get("hooks") or {}).get("state") or {}
        out: list[dict[str, Any]] = []
        for ev, key, cmd, matcher, limit, hsh in (
            ("userPromptSubmit", ups_key, cmds["UserPromptSubmit"], None, 0, "sha256:ups-new"),
            ("sessionStart", ss_key, cmds["SessionStart"], "compact", 0, "sha256:ss-new"),
            ("postCompact", pc_key, cmds["PostCompact"], None, None, "sha256:pc-new"),
            ("preToolUse", ptu_key, cmds["PreToolUse"], ".*spawn_agent", None, "sha256:ptu-new"),
            ("subagentStart", sas_key, cmds["SubagentStart"], None, 0, "sha256:sas-new"),
        ):
            st = hs.get(key) if isinstance(hs, dict) else None
            enabled = bool(st.get("enabled")) if isinstance(st, dict) and "enabled" in st else True
            trusted = isinstance(st, dict) and enabled and st.get("trusted_hash") == hsh
            out.append(
                {
                    "key": key,
                    "eventName": ev,
                    "handlerType": "command",
                    "async": False,
                    "matcher": matcher,
                    "additionalContextLimit": limit,
                    "sourcePath": str(ch / "hooks.json"),
                    "command": cmd,
                    "currentHash": hsh,
                    "enabled": enabled,
                    "trustStatus": "trusted" if trusted else "untrusted",
                }
            )
        return out

    monkeypatch.setattr(ch_mod, "_query_codex_hooks_list", fake_query)

    res = install_codex_hooks(codex_home, codex_bin=str(fake_bin), mem_bin=str(fake_mem), state_base=state)
    assert res["ok"] is True

    # User wrapper preserved intact alongside our own pinned hook!
    hj = json.loads(hpath.read_text(encoding="utf-8"))
    ups_cmds = [h["command"] for g in hj["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    assert user_wrapper_cmd in ups_cmds
    assert cmds["UserPromptSubmit"] in ups_cmds

    # Multiline string preserved intact AND real stale section cleanly replaced!
    cfg = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert f"[hooks.state.'{ups_key}']" in cfg["developer_instructions"]
    assert cfg["tui"]["screen_reader_detection_done"] is True
    assert cfg["hooks"]["state"][ups_key] == {"enabled": True, "trusted_hash": "sha256:ups-new"}
    assert cfg["hooks"]["state"][ss_key] == {"enabled": True, "trusted_hash": "sha256:ss-new"}
    assert cfg["hooks"]["state"][pc_key] == {"enabled": True, "trusted_hash": "sha256:pc-new"}
    assert cfg["hooks"]["state"][ptu_key] == {"enabled": True, "trusted_hash": "sha256:ptu-new"}
    assert cfg["hooks"]["state"][sas_key] == {"enabled": True, "trusted_hash": "sha256:sas-new"}
    assert hj["hooks"]["PreToolUse"] == [{"matcher": ".*spawn_agent", "hooks": [{"type": "command", "command": cmds["PreToolUse"]}]}]

    # Warm check hits trust cache with ZERO RPC calls; frozen check (`use_cache=False`) runs RPC!
    calls_before = rpc_calls
    assert are_codex_hooks_trusted(codex_home, codex_bin=str(fake_bin), mem_bin=str(fake_mem), use_cache=True, state_base=state) is True
    assert rpc_calls == calls_before
    assert are_codex_hooks_trusted(codex_home, codex_bin=str(fake_bin), mem_bin=str(fake_mem), use_cache=False, state_base=state) is True
    assert rpc_calls == calls_before + 1

    # P1-5: User explicitly disables hook -> auto-launch (`respect_disabled=True`) refuses to re-enable!
    cfg_txt = (codex_home / "config.toml").read_text(encoding="utf-8")
    (codex_home / "config.toml").write_text(cfg_txt.replace("enabled = true", "enabled = false", 1), encoding="utf-8")
    with pytest.raises(CodexHooksDisabledError):
        install_codex_hooks(codex_home, codex_bin=str(fake_bin), mem_bin=str(fake_mem), respect_disabled=True, state_base=state)

    # P2-1: Rollback hooks.json if RPC fails on a fresh codex_home!
    fresh_home = tmp_path / "fresh_home"
    fresh_home.mkdir()
    monkeypatch.setattr(ch_mod, "_query_codex_hooks_list", lambda *a, **kw: (_ for _ in ()).throw(CodexHooksUnsupportedError("old")))
    with pytest.raises(CodexHooksUnsupportedError):
        install_codex_hooks(fresh_home, codex_bin=str(fake_bin), mem_bin=str(fake_mem), state_base=state)
    assert not (fresh_home / "hooks.json").exists()


def test_mcodex_launcher_hooks_frozen_guards_and_utilities(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("MEM_FROZEN_MANIFEST", raising=False)
    monkeypatch.delenv("MEM_CODEX_NO_HOOKS", raising=False)
    repo = _setup_store(tmp_path / "repo", "demo", state)
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('developer_instructions = "AMBIENT_RULE"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("MEM_CODEX_BIN", "codex")

    # P2-5: migrate-rollouts & migrate-nfs-db are utility subcommands; literal --frozen-manifest rejected!
    assert _is_passthrough_utility("codex", ["migrate-rollouts"]) is True
    assert _is_passthrough_utility("codex", ["migrate-nfs-db"]) is True
    with pytest.raises(FrozenPolicyError, match="MEM_FROZEN_MANIFEST"):
        run_client_launcher("codex", ["--frozen-manifest", "/tmp/x.json"])

    # P0-3: Frozen profile file NEVER merges ambient developer_instructions!
    frz_prof = _prepare_codex_profile_file("FROZEN_ONLY_BODY", {"CODEX_HOME": str(codex_home)}, frozen_mode=True)
    parsed_frz = tomllib.loads((codex_home / f"{frz_prof}.config.toml").read_text(encoding="utf-8"))
    assert "FROZEN_ONLY_BODY" in parsed_frz["developer_instructions"]
    assert "AMBIENT_RULE" not in parsed_frz["developer_instructions"]

    exec_calls: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_execvpe(file: str, argv: list[str], env: dict[str, str]) -> None:
        exec_calls.append((file, list(argv), dict(env)))
        raise RuntimeError("STOP_EXEC")

    monkeypatch.setattr(os, "execvpe", fake_execvpe)
    from mem.drivers import launcher as launcher_mod

    # 1. With hooks trusted -> execs `codex --profile personal exec hi` verbatim with MEM_CODEX_HOOKS=1 & scrubbed parent IDs!
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "parent-agy")
    monkeypatch.setattr(launcher_mod, "are_codex_hooks_trusted", lambda *a, **kw: True)
    with pytest.raises(RuntimeError, match="STOP_EXEC"):
        run_client_launcher(
            "codex",
            ["--mem-ws", str(repo), "--profile", "op-dev", "--", "--profile", "personal", "exec", "hi"],
        )
    _, argv1, env1 = exec_calls[0]
    assert argv1 == ["codex", "--profile", "personal", "exec", "hi"]
    assert env1["MEM_CODEX_HOOKS"] == "1"
    assert env1["MEM_EXPLICIT_PROFILE"] == "1"
    assert "ANTIGRAVITY_CONVERSATION_ID" not in env1

    # 2. Fresh `--profile none` does NOT call `install_codex_hooks` when hooks aren't trusted (P2-5)!
    exec_calls.clear()
    monkeypatch.setattr(launcher_mod, "are_codex_hooks_trusted", lambda *a, **kw: False)
    install_called = False

    def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal install_called
        install_called = True
        raise AssertionError("Should not auto-install hooks for fresh --profile none")

    monkeypatch.setattr(launcher_mod, "install_codex_hooks", _boom)
    with pytest.raises(RuntimeError, match="STOP_EXEC"):
        run_client_launcher("codex", ["--mem-ws", str(repo), "--profile", "none", "exec", "hi"])
    assert install_called is False
    assert "MEM_CODEX_HOOKS" not in exec_calls[0][2]

    # 3. Frozen manifest blocks `codex resume` & `codex fork` at launcher boundary (P0-3)!
    bundle = tmp_path / "frozen_l"
    r_frz = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    monkeypatch.setenv("MEM_FROZEN_MANIFEST", json.loads(r_frz.stdout)["frozen_manifest"])
    with pytest.raises(FrozenPolicyError, match="resume"):
        run_client_launcher("codex", ["--profile", "op-dev", "resume", "old-sid"])
    with pytest.raises(FrozenPolicyError, match="resume"):
        run_client_launcher("codex", ["--profile", "op-dev", "exec", "resume", "old-sid"])
