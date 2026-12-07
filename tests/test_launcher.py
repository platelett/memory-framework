"""Tests for interactive v4 client launchers (`magy`, `mcodex`, `mclaude`) & audit regressions."""

from __future__ import annotations

import io
import json
import os
import pty
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

from mem.core.errors import FrozenPolicyError, MemError
from mem.drivers.agy import handle_agy_hook
from mem.drivers.launcher import (
    ChoiceItem,
    LaunchCancelled,
    _clean_child_env,
    _find_default_index,
    _is_passthrough_utility,
    _parse_launcher_args,
    _prepare_claude_prompt_file,
    _prepare_codex_profile_file,
    _save_last_choice,
    collect_choices,
    discover_launch_workspaces,
    interactive_pick,
    resolve_explicit_choice,
    run_client_launcher,
)
from mem.engine.sync import publish_bindings
from mem.store.publish import publish_store_snapshots


def _make_store(root: Path, store_id: str, profiles: list[str], *, state_base: Path | None = None) -> Path:
    mem = root / ".memory"
    (mem / "entries" / "hw").mkdir(parents=True)
    (mem / "profiles").mkdir(parents=True)
    (mem / "bindings").mkdir(parents=True)
    (mem / "memory.toml").write_text(f'schema = 4\nstore = "{store_id}"\n', encoding="utf-8")
    (mem / "entries" / "hw" / "doc.md").write_text(
        '+++\ntitle = "Doc"\nauthority = "reference"\nwhen = "When testing"\n+++\n\nBODY\n',
        encoding="utf-8",
    )
    for pid in profiles:
        (mem / "profiles" / f"{pid}.toml").write_text(
            f'schema = 4\nid = "{pid}"\ntitle = "{store_id} {pid}"\nscopes = ["**"]\n',
            encoding="utf-8",
        )
        publish_bindings(
            root,
            profile=pid,
            bind_args=[f"{store_id}://hw/doc=preload"],
            state_base=state_base,
        )
    return root


def test_discover_xdg_config_and_qualified_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("MEM_DEFAULT_WORKSPACE", raising=False)
    ws_root = tmp_path / "ws"
    s1 = _make_store(ws_root / "repo-a", "store-a", ["alpha"], state_base=state)
    s2 = _make_store(ws_root / "repo-b", "store-b", ["beta"], state_base=state)
    (ws_root / "workspace.toml").write_text(
        'schema = 4\nworkspace = "multi"\nmembers = ["repo-a", "repo-b"]\n',
        encoding="utf-8",
    )

    # XDG ~/.config/mem/config.toml fallback works from a sibling directory truly outside ws_root (audit P2)
    xdg = tmp_path / "xdg"
    (xdg / "mem").mkdir(parents=True)
    (xdg / "mem" / "config.toml").write_text(f'default_workspace = "{ws_root}"\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert discover_launch_workspaces(cwd=outside) == [s1.resolve(), s2.resolve()]
    assert discover_launch_workspaces(cwd=s2) == [s2.resolve()]

    # Qualified profile resolution works for second member built-in (audit P2)
    choice = resolve_explicit_choice("store-b:all-eager", [s1, s2])
    assert choice.store == "store-b"
    assert choice.workspace == s2
    assert choice.profile == "all-eager"


def test_root_leader_store_coexists_with_workspace_toml_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("MEM_DEFAULT_WORKSPACE", raising=False)
    s1 = _make_store(tmp_path / "repo-a", "store-a", ["alpha"], state_base=state)
    s2 = _make_store(tmp_path / "repo-b", "store-b", ["beta"], state_base=state)
    # Create a root leader store directly at tmp_path/.memory alongside workspace.toml
    root_store = _make_store(tmp_path, "ws-root", ["workspace-leader"], state_base=state)
    (tmp_path / "workspace.toml").write_text(
        'schema = 4\nworkspace = "multi"\nleader = "workspace-leader"\nmembers = ["repo-a", "repo-b"]\n',
        encoding="utf-8",
    )

    # Root cwd, explicit --mem-ws, and non-store subdir all discover [root, repo-a, repo-b] (root first!)
    assert discover_launch_workspaces(cwd=tmp_path) == [root_store.resolve(), s1.resolve(), s2.resolve()]
    assert discover_launch_workspaces(explicit_workspace=str(tmp_path)) == [
        root_store.resolve(),
        s1.resolve(),
        s2.resolve(),
    ]
    other = tmp_path / "scratch-subdir"
    other.mkdir()
    assert discover_launch_workspaces(cwd=other) == [root_store.resolve(), s1.resolve(), s2.resolve()]
    # Inside a member repo, walk-up still stops at that member store only
    assert discover_launch_workspaces(cwd=s2) == [s2.resolve()]

    # Deduplicates if "." is also explicitly listed in members
    (tmp_path / "workspace.toml").write_text(
        'schema = 4\nworkspace = "multi"\nleader = "workspace-leader"\nmembers = [".", "repo-a", "repo-b"]\n',
        encoding="utf-8",
    )
    assert discover_launch_workspaces(cwd=tmp_path) == [root_store.resolve(), s1.resolve(), s2.resolve()]

    # collect_choices lists workspace-leader first and keeps member profiles directly bound to member stores
    choices = collect_choices([root_store, s1, s2])
    std = [(c.store, c.profile, c.workspace) for c in choices if not c.built_in]
    assert std == [
        ("ws-root", "workspace-leader", root_store),
        ("store-a", "alpha", s1),
        ("store-b", "beta", s2),
    ]
    assert resolve_explicit_choice("workspace-leader", [root_store, s1, s2]).workspace == root_store
    assert resolve_explicit_choice("beta", [root_store, s1, s2]).workspace == s2
    assert resolve_explicit_choice("store-b:beta", [root_store, s1, s2]).workspace == s2

    # Corrupt workspace.toml (both invalid TOML and malformed NUL member path) falls back to healthy root store
    (tmp_path / "workspace.toml").write_text("schema = 999\nnot valid", encoding="utf-8")
    assert discover_launch_workspaces(cwd=tmp_path) == [root_store.resolve()]
    assert discover_launch_workspaces(explicit_workspace=str(tmp_path)) == [root_store.resolve()]
    (tmp_path / "workspace.toml").write_text(
        'schema = 4\nworkspace = "multi"\nmembers = ["\\u0000"]\n', encoding="utf-8"
    )
    assert discover_launch_workspaces(cwd=tmp_path) == [root_store.resolve()]
    # Cyclic symlink member also falls back cleanly to healthy root store (audit Turn-3 P2)
    cyc = tmp_path / "cyc_link"
    cyc.symlink_to(cyc)
    (tmp_path / "workspace.toml").write_text(
        'schema = 4\nworkspace = "multi"\nmembers = ["cyc_link"]\n', encoding="utf-8"
    )
    assert discover_launch_workspaces(cwd=tmp_path) == [root_store.resolve()]

    # Broken or missing sole member does not block launching healthy root leader store, AND must NEVER redirect
    # `<member>:<prof>` to an imported profile on the root store (audit Turn-2 & Turn-3 P1)
    imp_root = tmp_path / "imp-ws"
    imp_mem = _make_store(imp_root / "m1", "m1", ["dev"], state_base=state)
    (imp_root / "workspace.toml").write_text(
        'schema = 4\nworkspace = "imp"\nleader = "workspace-leader"\nmembers = ["m1"]\n',
        encoding="utf-8",
    )
    (imp_root / ".memory" / "entries").mkdir(parents=True)
    (imp_root / ".memory" / "profiles").mkdir(parents=True)
    (imp_root / ".memory" / "memory.toml").write_text(
        'schema = 4\nstore = "ws-imp"\n\n[imports.m1]\nsource = "./m1"\nscopes = ["**"]\n',
        encoding="utf-8",
    )
    (imp_root / ".memory" / "profiles" / "workspace-leader.toml").write_text(
        'schema = 4\nid = "workspace-leader"\ntitle = "Leader"\ndescription = "Leader"\nscopes = ["**"]\n',
        encoding="utf-8",
    )
    publish_bindings(imp_root, profile="workspace-leader", bind_args=["m1://hw/doc=preload"], state_base=state)
    # Break m1 (both source config AND its cached published manifest) after imp_root published its own snapshot
    (imp_mem / ".memory" / "memory.toml").write_text("schema = 999\n", encoding="utf-8")
    for mf in state.rglob("manifest.json"):
        if json.loads(mf.read_text(encoding="utf-8")).get("store") == "m1":
            mf.unlink()
    assert resolve_explicit_choice("workspace-leader", [imp_root, imp_mem]).workspace == imp_root
    with pytest.raises(MemError, match="skipped unreadable member"):
        resolve_explicit_choice("m1:dev", [imp_root, imp_mem])
    # Also when sole declared member loses its memory.toml completely (discovery returns [imp_root])
    (imp_mem / ".memory" / "memory.toml").unlink()
    disc_missing = discover_launch_workspaces(cwd=imp_root)
    assert disc_missing == [imp_root.resolve()]
    with pytest.raises(MemError, match="Unknown memory profile"):
        resolve_explicit_choice("m1:dev", disc_missing)
    # Explicit root-scoped selector `<root>:<member>:<prof>` still works intentionally
    root_scoped = resolve_explicit_choice("ws-imp:m1:dev", disc_missing)
    assert root_scoped.workspace == imp_root.resolve() and root_scoped.profile == "m1:dev"

    broken = tmp_path / "broken-member"
    (broken / ".memory").mkdir(parents=True)
    (broken / ".memory" / "memory.toml").write_text("schema = 999\n", encoding="utf-8")
    assert resolve_explicit_choice("workspace-leader", [root_store, broken]).workspace == root_store
    assert [c.profile for c in collect_choices([root_store, broken]) if not c.built_in] == ["workspace-leader"]

    # Duplicate store IDs fail closed on qualified selectors instead of silently picking root (audit P2-1)
    dup = _make_store(tmp_path / "repo-dup", "ws-root", ["workspace-leader"], state_base=state)
    with pytest.raises(MemError, match="Ambiguous qualified profile"):
        resolve_explicit_choice("ws-root:workspace-leader", [root_store, dup])
    with pytest.raises(MemError, match="Ambiguous qualified profile"):
        resolve_explicit_choice("ws-root:all-eager", [root_store, dup])


def test_prefix_parsing_and_utility_detection() -> None:
    # Leading prefix stops at first native flag so `magy -p '--raw'` NEVER becomes --raw!
    p1 = _parse_launcher_args(["-p", "--raw"])
    assert p1["raw"] is False
    assert p1["remaining"] == ["-p", "--raw"]

    # Wrapper `--` boundary is consumed cleanly so `mcodex -- --profile personal` forwards intact
    p2 = _parse_launcher_args(["--profile", "op-dev", "--mem-mode", "readonly", "--", "--profile", "personal"])
    assert p2["profile"] == "op-dev"
    assert p2["mode"] == "readonly"
    assert p2["remaining"] == ["--profile", "personal"]

    # Utility & help detection across native value options
    assert _is_passthrough_utility("agy", ["usage"]) is True
    assert _is_passthrough_utility("claude", ["auth", "status"]) is True
    assert _is_passthrough_utility("claude", ["-v"]) is True
    assert _is_passthrough_utility("codex", ["-c", "foo=1", "login", "status"]) is True
    assert _is_passthrough_utility("codex", ["exec", "--help"]) is True
    assert _is_passthrough_utility("agy", ["-c"]) is False
    assert _is_passthrough_utility("codex", ["-m", "gpt-6.2-astra", "exec", "hello"]) is False


def test_clean_child_env_and_file_backed_codex_claude_injections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    parent_env = {
        "PATH": os.environ.get("PATH", ""),
        "MEM_AGY_HOOKS": "1",
        "MEM_CONVERSATION_ID": "conv-parent",
        "MEM_SNAPSHOT": "deadbeef",
        "MEM_WORKSPACE": "/old/ws",
        "MEM_FROZEN_MANIFEST": "/frozen/m.json",
        "MEMORY_AGY_HOOKS": "1",
    }
    cleaned = _clean_child_env(parent_env, keep_frozen=True)
    assert "MEM_AGY_HOOKS" not in cleaned
    assert "MEM_CONVERSATION_ID" not in cleaned
    assert "MEM_SNAPSHOT" not in cleaned
    assert "MEM_WORKSPACE" not in cleaned
    assert "MEMORY_AGY_HOOKS" not in cleaned
    assert cleaned["MEM_FROZEN_MANIFEST"] == "/frozen/m.json"

    # Codex file-backed developer_instructions composes existing config.toml
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('developer_instructions = "EXISTING_USER_RULE"\n', encoding="utf-8")
    prof_name = _prepare_codex_profile_file("WORKSPACE_MEMORY_BODY", {"CODEX_HOME": str(codex_home)})
    reg = codex_home / f"{prof_name}.config.toml"
    assert reg.is_symlink()
    parsed = tomllib.loads(reg.read_text(encoding="utf-8"))
    assert "EXISTING_USER_RULE" in parsed["developer_instructions"]
    assert "WORKSPACE_MEMORY_BODY" in parsed["developer_instructions"]
    assert (reg.resolve().stat().st_mode & 0o777) == 0o600

    # Claude prompt file is private 0600 (eliminates E2BIG)
    pfile = _prepare_claude_prompt_file("LARGE_PROMPT_" + "x" * 200000)
    assert pfile.is_file()
    assert (pfile.stat().st_mode & 0o777) == 0o600


def test_frozen_launcher_blocks_live_discovery_and_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo = _make_store(tmp_path / "repo", "demo", ["op-dev"], state_base=state)

    bundle = tmp_path / "frozen"
    r = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    fm_path = json.loads(r.stdout)["frozen_manifest"]
    monkeypatch.setenv("MEM_FROZEN_MANIFEST", fm_path)

    with pytest.raises(FrozenPolicyError, match="--raw"):
        run_client_launcher("agy", ["--raw"])
    with pytest.raises(FrozenPolicyError, match="--mem-ws"):
        run_client_launcher("agy", ["--mem-ws", str(repo)])
    with pytest.raises(FrozenPolicyError, match="readonly"):
        run_client_launcher("agy", ["--mem-mode", "mainline"])
    with pytest.raises(FrozenPolicyError, match="forbidden"):
        run_client_launcher("agy", ["--profile", "all-eager"])


def test_list_and_explicit_profile_with_no_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.delenv("MEM_FROZEN_MANIFEST", raising=False)
    monkeypatch.delenv("MEM_DEFAULT_WORKSPACE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_xdg"))
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)

    # --list MUST NOT exec client when no workspace exists
    rc = run_client_launcher("agy", ["--list"])
    assert rc == 0
    assert "No v4" in capsys.readouterr().err

    # Explicit --profile MUST fail closed instead of silently launching without memory
    with pytest.raises(MemError, match="no v4"):
        run_client_launcher("agy", ["--profile", "op-dev"])


def test_agy_resume_reconciles_new_launch_nonce(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _make_store(tmp_path / "repo", "demo", ["op-dev"], state_base=state)
    publish_store_snapshots(repo, state_base=state)

    env1 = {
        "MEM_AGY_HOOKS": "1",
        "MEM_WORKSPACE": str(repo),
        "MEM_PROFILE": "all-lazy",
        "MEM_LAUNCH_NONCE": "nonce-1",
    }
    resp1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-r1", "transcript_text": ""}, env=env1, state_base=state)
    msg1 = resp1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "profile `all-lazy`" in msg1

    # Resume same conversation with EXPLICIT `--profile op-dev` -> MUST switch & re-inject!
    env2 = {
        "MEM_AGY_HOOKS": "1",
        "MEM_WORKSPACE": str(repo),
        "MEM_PROFILE": "op-dev",
        "MEM_LAUNCH_NONCE": "nonce-2",
        "MEM_EXPLICIT_PROFILE": "1",
    }
    resp2 = handle_agy_hook("PreInvocation", {"conversationId": "conv-r1", "transcript_text": msg1}, env=env2, state_base=state)
    msg2 = resp2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "profile `op-dev`" in msg2

    # Resume same conversation with EXPLICIT `--profile none` -> MUST reconcile to none & emit {}!
    env3 = {
        "MEM_AGY_HOOKS": "1",
        "MEM_WORKSPACE": str(repo),
        "MEM_PROFILE": "none",
        "MEM_LAUNCH_NONCE": "nonce-3",
        "MEM_EXPLICIT_PROFILE": "1",
    }
    resp3 = handle_agy_hook("PreInvocation", {"conversationId": "conv-r1", "transcript_text": msg2}, env=env3, state_base=state)
    assert resp3 == {}


def test_line_mode_picker_and_last_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEM_STATE_DIR", str(tmp_path / "state"))
    items = [
        ChoiceItem("s", tmp_path, "arch-explore", "Explore", "s"),
        ChoiceItem("s", tmp_path, "op-dev", "Op Dev", "s"),
        ChoiceItem("s", tmp_path, "all-lazy", "Lazy", "built-in", built_in=True),
    ]
    chosen, mode = interactive_pick(
        client="agy", items=items, default_index=1, initial_mode="mainline",
        in_stream=io.StringIO("\n"), out_stream=io.StringIO(), allow_raw=False,
    )
    assert (chosen.profile, mode) == ("op-dev", "mainline")

    with pytest.raises(LaunchCancelled):
        interactive_pick(
            client="agy", items=items, in_stream=io.StringIO("q\n"), out_stream=io.StringIO(), allow_raw=False,
        )

    _save_last_choice(str(tmp_path), tmp_path, "op-dev", "readonly")
    assert _find_default_index(items, str(tmp_path)) == (1, "readonly")


def test_raw_pty_arrows_utf8_ctrl_left_mode_toggle_and_jump(tmp_path: Path) -> None:
    items = [
        ChoiceItem("s", tmp_path, "p1", "Profile 1", "s"),
        ChoiceItem("s", tmp_path, "p2", "Profile 2", "s"),
        ChoiceItem("s", tmp_path, "p3", "Profile 3", "s"),
    ]
    master_fd, slave_fd = pty.openpty()
    result: dict[str, object] = {}

    def _run_picker() -> None:
        with os.fdopen(slave_fd, "r", encoding="utf-8", buffering=1, closefd=False) as tin, \
             os.fdopen(os.dup(slave_fd), "w", encoding="utf-8", buffering=1) as tout:
            try:
                chosen, mode = interactive_pick(
                    client="agy", items=items, default_index=0, initial_mode="mainline",
                    in_stream=tin, out_stream=tout, allow_raw=True,
                )
                result["profile"] = chosen.profile
                result["mode"] = mode
            except Exception as exc:
                result["err"] = exc

    t = threading.Thread(target=_run_picker, daemon=True)
    t.start()
    try:
        time.sleep(0.08)
        # Send Ctrl+Left (unrecognized CSI must NOT cancel), non-ASCII UTF-8 `串` (must NOT crash!),
        # then Arrow down, 'm' toggle readonly, '3' jump + Enter!
        os.write(master_fd, b"\x1b[1;5D")
        time.sleep(0.05)
        os.write(master_fd, "串".encode("utf-8"))
        time.sleep(0.05)
        os.write(master_fd, b"\x1b[B")
        time.sleep(0.05)
        os.write(master_fd, b"m")
        time.sleep(0.05)
        os.write(master_fd, b"3\r")
        t.join(timeout=3.0)
        assert not t.is_alive(), "PTY picker hung"
    finally:
        os.close(master_fd)
        os.close(slave_fd)

    assert "err" not in result, f"Unexpected error: {result.get('err')}"
    assert result["profile"] == "p3"
    assert result["mode"] == "readonly"


def test_round2_audit_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mem.drivers.launcher import (
        _claude_is_resuming,
        _extract_codex_native_profile,
        _reclaim_stale_files,
        _render_menu_lines,
    )

    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))

    # 1. --raw stops prefix parsing immediately so `--profile personal` is preserved for Codex!
    p_raw = _parse_launcher_args(["--raw", "--profile", "personal", "login", "status"])
    assert p_raw["raw"] is True
    assert p_raw["profile"] is None
    assert p_raw["remaining"] == ["--profile", "personal", "login", "status"]

    # 2. Utility routing covers agy acp, agy --settings '{}' usage, codex queue
    assert _is_passthrough_utility("agy", ["acp"]) is True
    assert _is_passthrough_utility("agy", ["--settings", "{}", "usage"]) is True
    assert _is_passthrough_utility("codex", ["queue", "list"]) is True
    assert _claude_is_resuming(["-c"]) is True
    assert _claude_is_resuming(["--resume", "abc"]) is True
    assert _claude_is_resuming(["-p", "hi"]) is False

    # 3. Safe reclamation NEVER deletes user-owned files or live PID artifacts in CODEX_HOME
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    profiles_dir = state / "codex_profiles"
    profiles_dir.mkdir(parents=True)
    user_file = codex_home / "mem-personal.config.toml"
    user_file.write_text('model = "o3"\n', encoding="utf-8")
    os.utime(user_file, (0, 0))  # very old user file!
    live_target = profiles_dir / f"mem-{os.getpid()}-abcdef01.config.toml"
    live_target.write_text('developer_instructions = "live"\n', encoding="utf-8")
    os.utime(live_target, (0, 0))
    live_link = codex_home / live_target.name
    live_link.symlink_to(live_target)
    dead_target = profiles_dir / "mem-9999999-deadbeef.config.toml"
    dead_target.write_text('developer_instructions = "dead"\n', encoding="utf-8")
    dead_link = codex_home / dead_target.name
    dead_link.symlink_to(dead_target)

    _reclaim_stale_files(profiles_dir, suffix=".config.toml")
    _reclaim_stale_files(codex_home, suffix=".config.toml", require_symlink_into=profiles_dir)
    assert user_file.is_file()
    assert live_target.is_file() and live_link.is_symlink()
    assert not dead_target.exists() and not dead_link.exists()

    # 4. Native Codex --profile composes cleanly without duplicate --profile collision
    # Including scalar key AFTER subtable (approval_policy must stay top-level, NEVER inside [features]!)
    (codex_home / "config.toml").write_text(
        '[profiles.personal]\nfeatures.web_search = true\napproval_policy = "never"\nmodel = "gpt-6.2-astra"\n'
        'developer_instructions = "PERSONAL_RULE"\n\n[profiles.personal.mcp_servers."工具"]\ncommand = "echo"\n',
        encoding="utf-8",
    )
    native_p, fwd = _extract_codex_native_profile(["--profile", "personal", "exec", "hi"])
    assert native_p == "personal"
    assert fwd == ["exec", "hi"]
    composed_name = _prepare_codex_profile_file("MEM_V4_RULE", {"CODEX_HOME": str(codex_home)}, native_profile=native_p)
    parsed = tomllib.loads((codex_home / f"{composed_name}.config.toml").read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-6.2-astra"
    assert parsed["approval_policy"] == "never"
    assert parsed["features"]["web_search"] is True
    assert parsed["mcp_servers"]["工具"]["command"] == "echo"
    assert "approval_policy" not in parsed["features"]
    assert "PERSONAL_RULE" in parsed["developer_instructions"]
    assert "MEM_V4_RULE" in parsed["developer_instructions"]

    # Missing requested native Codex profile MUST fail closed!
    with pytest.raises(MemError, match="not found"):
        _prepare_codex_profile_file("MEM_V4_RULE", {"CODEX_HOME": str(codex_home)}, native_profile="nonexistent")

    # 5. Tiny 20x4 terminal NEVER emits more than max_rows - 1 lines AND every line width <= cols - 1!
    import re
    from mem.drivers.launcher import _display_width
    items = [ChoiceItem("s", tmp_path, f"p{i}", f"Long title {i}", "s") for i in range(1, 10)]
    lines = _render_menu_lines("agy", items, 4, "mainline", "", cols=20, max_rows=4)
    assert len(lines) <= 3
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    for ln in lines:
        assert _display_width(ansi_re.sub("", ln)) <= 19, f"line overflowed 20 cols: {ln!r}"

    # 6. Imported profile renders exact qualified key in header so agy never re-injects on turn 2!
    up = _make_store(tmp_path / "up", "up", ["explore"], state_base=state)
    down = tmp_path / "down"
    (down / ".memory" / "entries" / "h").mkdir(parents=True)
    (down / ".memory" / "profiles").mkdir(parents=True)
    (down / ".memory" / "bindings").mkdir(parents=True)
    (down / ".memory" / "memory.toml").write_text(
        f'schema = 4\nstore = "down"\n\n[imports.up]\nsource = "{up}"\nscopes = ["**"]\n',
        encoding="utf-8",
    )
    publish_store_snapshots(down, state_base=state)
    env_imp = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(down), "MEM_PROFILE": "up:explore"}
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "c-imp", "transcript_text": ""}, env=env_imp, state_base=state)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "profile `up:explore`" in msg1
    r2 = handle_agy_hook("PreInvocation", {"conversationId": "c-imp", "transcript_text": msg1}, env=env_imp, state_base=state)
    assert r2 == {}
