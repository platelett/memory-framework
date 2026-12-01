from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import REPOSITORY, write_category, write_json, write_record, write_task
from memory_framework.rendering import render_auto_view


MEMORY_PY = REPOSITORY / "scripts" / "memory.py"
LOAD_PY = REPOSITORY / "scripts" / "load.py"
CODEX_BIN = REPOSITORY / "bin" / "memory-codex"
CLAUDE_BIN = REPOSITORY / "bin" / "memory-claude"
AGY_BIN = REPOSITORY / "bin" / "memory-agy"
PACKAGE_PY = REPOSITORY / "tools" / "build_clean_package.py"


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "initial bank"], check=True, capture_output=True, text=True)


def _fresh_annotated_workspace(workspace) -> None:
    from memory_framework.updates import submit_incremental_update

    write_category(workspace, "reference", "docs")
    write_category(workspace, "playbook", "ops")
    rec = write_record(workspace, "reference", "docs", "api", "Authoritative API contract.")
    task = write_task(workspace, "build", "Build and optimize kernels.")
    sub = workspace.generated_dir / "updates" / "init" / "submission.json"
    write_json(
        sub,
        {
            "version": 1,
            "task": "build",
            "records": {
                "reference.docs.api": {"always": "not-always", "task_label": "eager"},
            },
        },
    )
    submit_incremental_update(workspace, sub)
    # Remove generated/state from setup so readonly tests verify zero runtime artifacts are created
    import shutil
    if workspace.generated_dir.exists():
        shutil.rmtree(workspace.generated_dir)
    if workspace.state_dir.exists():
        shutil.rmtree(workspace.state_dir)
    assert rec.exists() and task.exists()


def _fake_client(tmp_path: Path, name: str) -> tuple[Path, Path]:
    exe = tmp_path / f"fake-{name}"
    log = tmp_path / f"{name}-calls.jsonl"
    exe.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

entry = {
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "memory_mode": os.environ.get("MEMORY_MODE"),
    "memory_workspace": os.environ.get("MEMORY_WORKSPACE"),
    "memory_main_workspace": os.environ.get("MEMORY_MAIN_WORKSPACE"),
}
if "--profile" in sys.argv:
    prof = sys.argv[sys.argv.index("--profile") + 1]
    p = Path(os.environ["CODEX_HOME"]) / f"{prof}.config.toml"
    entry["prompt"] = p.read_text(encoding="utf-8")
if "--append-system-prompt-file" in sys.argv:
    p = Path(sys.argv[sys.argv.index("--append-system-prompt-file") + 1])
    entry["prompt"] = p.read_text(encoding="utf-8")
if "--agent" in sys.argv:
    ag = sys.argv[sys.argv.index("--agent") + 1]
    p = Path(os.environ["MEMORY_AGY_AGENT_ROOT"]) / ag / "agent.md"
    if p.exists():
        entry["prompt"] = p.read_text(encoding="utf-8")
with open(os.environ["FAKE_CLIENT_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(entry) + "\\n")
""",
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, log


def test_readonly_mode_strips_stewardship_and_blocks_mutations_across_all_clients(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)

    # 1. Verify all three client wrappers in --mode readonly
    for client_name, wrapper, extra_args in (
        ("codex", CODEX_BIN, ["exec", "solve kernel"]),
        ("claude", CLAUDE_BIN, ["-p", "solve kernel"]),
        ("agy", AGY_BIN, ["--accept-limitations", "-p", "solve kernel"]),
    ):
        exe, log = _fake_client(tmp_path, client_name)
        env = os.environ.copy()
        env.update(
            {
                "MEMORY_WORKSPACE": str(workspace.root),
                "FAKE_CLIENT_LOG": str(log),
                "MEMORY_CODEX_BIN": str(exe),
                "MEMORY_CLAUDE_BIN": str(exe),
                "MEMORY_AGY_BIN": str(exe),
                "CODEX_HOME": str(tmp_path / f"codex-{client_name}"),
                "MEMORY_AGY_AGENT_ROOT": str(tmp_path / f"agy-agents-{client_name}"),
            }
        )
        res = subprocess.run(
            [str(wrapper), "--mode", "readonly", "--task", "build", *extra_args],
            cwd=workspace.root,
            env=env,
            text=True,
            capture_output=True,
            start_new_session=True,
        )
        assert res.returncode == 0, f"{client_name} failed: {res.stderr}"
        call = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        assert call["memory_mode"] == "readonly"
        assert call["memory_workspace"] == str(workspace.root)
        prompt = call["prompt"]
        assert "Read-only workspace memory session" in prompt
        assert "Built-in memory stewardship" not in prompt
        assert "maintain-memory" not in prompt
        assert "Authoritative API contract." in prompt

    # Readonly launches must NOT create FROZEN sentinel, routing preferences, or usage telemetry
    assert not (workspace.memory_dir / "FROZEN").exists()
    assert not (workspace.state_dir / "clients" / "codex" / "preferences.json").exists()
    assert not (workspace.state_dir / "clients" / "claude" / "preferences.json").exists()
    assert not (workspace.state_dir / "usage.jsonl").exists()

    # --auto is rejected in readonly mode
    env_ro = dict(os.environ, MEMORY_WORKSPACE=str(workspace.root))
    bad_auto = subprocess.run(
        [str(CLAUDE_BIN), "--mode", "readonly", "--auto", "try auto"],
        cwd=workspace.root,
        env=env_ro,
        text=True,
        capture_output=True,
    )
    assert bad_auto.returncode == 2
    assert "--auto is not available in readonly mode" in bad_auto.stderr

    # 2. Mutating memory.py commands fail closed under MEMORY_MODE=readonly, while read-only queries succeed
    ro_sub_env = dict(os.environ, MEMORY_WORKSPACE=str(workspace.root), MEMORY_MODE="readonly")
    val_ok = subprocess.run(
        [sys.executable, str(MEMORY_PY), "validate"],
        env=ro_sub_env,
        text=True,
        capture_output=True,
    )
    assert val_ok.returncode == 0, val_ok.stderr

    load_ok = subprocess.run(
        [sys.executable, str(LOAD_PY), "--id", "reference.docs.api"],
        env=ro_sub_env,
        text=True,
        capture_output=True,
    )
    assert load_ok.returncode == 0 and "Authoritative API contract." in load_ok.stdout
    assert not (workspace.state_dir / "usage.jsonl").exists()

    for mut_args in (
        ["config", "set", "write_confirmation", "auto", "--local"],
        ["relabel", "prepare", "--scope", "all", "--sharing", "shared"],
        ["render", "--task", "build"],
        ["worktree", "create", "--id", "blocked"],
    ):
        mut = subprocess.run(
            [sys.executable, str(MEMORY_PY), *mut_args],
            env=ro_sub_env,
            text=True,
            capture_output=True,
        )
        assert mut.returncode == 2, f"Expected failure for {mut_args}: {mut.stdout}"
        assert "read-only" in mut.stderr


def test_readonly_mode_fails_closed_on_pending_annotations_without_mutating_matrix(workspace, tmp_path):
    write_record(workspace, "reference", "docs", "unannotated", "Needs classification.")
    write_task(workspace, "build", "Build kernels.")
    before = workspace.matrix_path("shared").read_bytes()
    exe, log = _fake_client(tmp_path, "claude-pending")
    env = dict(
        os.environ,
        MEMORY_WORKSPACE=str(workspace.root),
        MEMORY_CLAUDE_BIN=str(exe),
        FAKE_CLIENT_LOG=str(log),
    )
    res = subprocess.run(
        [str(CLAUDE_BIN), "--mode", "readonly", "--task", "build", "-p", "run"],
        cwd=workspace.root,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 2
    assert "readonly memory session cannot run annotation preflight" in res.stderr
    assert not log.exists()
    assert workspace.matrix_path("shared").read_bytes() == before


def test_agy_native_mode_flag_coexists_with_memory_session_mode(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)
    exe, log = _fake_client(tmp_path, "agy-native")
    env = dict(
        os.environ,
        MEMORY_WORKSPACE=str(workspace.root),
        MEMORY_AGY_BIN=str(exe),
        FAKE_CLIENT_LOG=str(log),
        MEMORY_AGY_AGENT_ROOT=str(tmp_path / "agy-agents"),
    )
    res = subprocess.run(
        [str(AGY_BIN), "--mode", "readonly", "--task", "build", "--accept-limitations", "--mode", "plan", "-p", "hi"],
        cwd=workspace.root,
        env=env,
        text=True,
        capture_output=True,
        start_new_session=True,
    )
    assert res.returncode == 0, res.stderr
    call = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert call["memory_mode"] == "readonly"
    assert call["argv"][2:] == ["--mode", "plan", "-p", "hi"]


def test_concurrent_practice_worktrees_and_inspection_lifecycle(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)
    # Add a machine-local policy to verify it is seeded into practice worktrees cleanly
    local_rec = write_record(workspace, "policy", "local", "slurm-guard", "Never run NPU binaries on login node.")
    from memory_framework.parsing import load_records
    l_hash = load_records(workspace.records_dir)["policy.local.slurm-guard"].content_hash
    write_json(
        workspace.matrix_path("local"),
        {
            "version": 2,
            "always": {"policy.local.slurm-guard": {"label": "always", "record_hash": l_hash}},
            "tasks": {},
        },
    )
    assert local_rec.exists()
    _init_git_repo(workspace.root)

    # Launch client in --mode worktree=op-a
    exe, log = _fake_client(tmp_path, "codex-wt")
    env = dict(
        os.environ,
        MEMORY_WORKSPACE=str(workspace.root),
        MEMORY_CODEX_BIN=str(exe),
        CODEX_HOME=str(tmp_path / "codex-wt-home"),
        FAKE_CLIENT_LOG=str(log),
    )
    res_a = subprocess.run(
        [str(CODEX_BIN), "--mode", "worktree=op-a", "--task", "build", "exec", "optimize op-a"],
        cwd=workspace.root,
        env=env,
        text=True,
        capture_output=True,
    )
    assert res_a.returncode == 0, res_a.stderr
    call_a = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    wt_a = Path(call_a["memory_workspace"])
    assert wt_a == workspace.state_dir / "worktrees" / "op-a"
    assert call_a["memory_mode"] == "worktree:op-a"
    assert call_a["memory_main_workspace"] == str(workspace.root)
    assert "Practice memory worktree" in call_a["prompt"]
    assert "Never run NPU binaries on login node." in call_a["prompt"]

    # Clean git status inside newly created practice worktree despite copied gitignored local files
    st = subprocess.run(["git", "-C", str(wt_a), "status", "--porcelain"], check=True, capture_output=True, text=True)
    assert st.stdout.strip() == ""

    # Create a second concurrent worktree op-b via memory.py worktree create
    res_b = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "create", "--id", "op-b"],
        check=True,
        capture_output=True,
        text=True,
    )
    meta_b = json.loads(res_b.stdout)
    wt_b = Path(meta_b["path"])
    assert meta_b["write_confirmation"] == "confirm-structural"

    # Both practice worktrees evolve memory independently (including an overlapping modification + distinct additions)
    from memory_framework.workspace import Workspace as WsCls

    ws_a = WsCls(wt_a)
    ws_b = WsCls(wt_b)
    write_record(ws_a, "playbook", "ops", "l2-coalesce", "Use ctl=0 when slice < 512 B.")
    write_record(ws_a, "reference", "docs", "api", "Authoritative API contract + op-a note.")
    sub_a = wt_a / ".memory" / "generated" / "updates" / "u1" / "submission.json"
    write_json(
        sub_a,
        {
            "version": 1,
            "task": "build",
            "records": {
                "playbook.ops.l2-coalesce": {"always": "not-always", "task_label": "eager"},
                "reference.docs.api": {"always": "not-always", "task_label": "eager"},
            },
        },
    )
    subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(wt_a), "update", "submit", str(sub_a)],
        check=True,
        capture_output=True,
        text=True,
    )

    write_record(ws_b, "playbook", "ops", "vf-additive", "LNEXP and VALU share EXQ0+EXQ1 additively.")
    write_record(ws_b, "reference", "docs", "api", "Authoritative API contract + op-b note.")
    sub_b = wt_b / ".memory" / "generated" / "updates" / "u1" / "submission.json"
    write_json(
        sub_b,
        {
            "version": 1,
            "task": "build",
            "records": {
                "playbook.ops.vf-additive": {"always": "not-always", "task_label": "lazy"},
                "reference.docs.api": {"always": "not-always", "task_label": "eager"},
            },
        },
    )
    subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(wt_b), "update", "submit", str(sub_b)],
        check=True,
        capture_output=True,
        text=True,
    )

    # Mainline remains 100% untouched!
    assert not (workspace.records_dir / "playbook" / "ops" / "l2-coalesce.md").exists()
    assert not (workspace.records_dir / "playbook" / "ops" / "vf-additive.md").exists()
    assert "op-a note" not in (workspace.records_dir / "reference" / "docs" / "api.md").read_text(encoding="utf-8")

    # Inspect packet reports both worktrees + cross_worktree_record_overlaps
    insp = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "inspect"],
        check=True,
        capture_output=True,
        text=True,
    )
    packet = json.loads(insp.stdout)
    assert packet["worktree_count"] == 2
    assert packet["cross_worktree_record_overlaps"] == {"reference.docs.api": ["op-a", "op-b"]}

    insp_md = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "inspect", "--format", "markdown"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Cross-Worktree Record Overlaps" in insp_md.stdout
    assert "playbook.ops.l2-coalesce" in insp_md.stdout
    assert "playbook.ops.vf-additive" in insp_md.stdout

    # Nested worktree creation inside wt_a is refused; list from inside wt_a with MEMORY_MAIN_WORKSPACE resolves mainline
    nested = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(wt_a), "worktree", "create", "--id", "nested"],
        capture_output=True,
        text=True,
    )
    assert nested.returncode == 2 and "refusing nested practice worktree" in nested.stderr

    inside_list = subprocess.run(
        [sys.executable, str(MEMORY_PY), "worktree", "list"],
        env=dict(os.environ, MEMORY_WORKSPACE=str(wt_a), MEMORY_MAIN_WORKSPACE=str(workspace.root)),
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(inside_list.stdout)["count"] == 2

    # Drop without --force refuses discarding unmerged deltas; --force cleans up worktree + branch
    refuse_drop = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-a"],
        capture_output=True,
        text=True,
    )
    assert refuse_drop.returncode == 2 and "unmerged memory deltas" in refuse_drop.stderr

    ok_drop = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-a", "op-b", "--force"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert len(json.loads(ok_drop.stdout)["dropped"]) == 2
    assert not wt_a.exists() and not wt_b.exists()
    branches = subprocess.run(
        ["git", "-C", str(workspace.root), "branch", "--list", "mem/practice-*"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert branches.stdout.strip() == ""


def test_distill_skill_metadata_and_clean_package_build(workspace, tmp_path):
    auto_content = render_auto_view(workspace)["content"]
    assert "`distill-memory`" in auto_content

    archive = tmp_path / "memory-framework-test.tar.gz"
    res = subprocess.run(
        [sys.executable, str(PACKAGE_PY), str(REPOSITORY), str(archive)],
        cwd=REPOSITORY,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr
    assert archive.is_file()
