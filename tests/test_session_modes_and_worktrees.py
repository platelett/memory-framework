from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import shutil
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


def _tree_snapshot(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        meta = p.lstat()
        if stat.S_ISLNK(meta.st_mode):
            snap[rel] = f"link:{os.readlink(p)}"
        elif stat.S_ISDIR(meta.st_mode):
            snap[rel] = "dir"
        elif stat.S_ISREG(meta.st_mode):
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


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
if sys.argv[1:3] == ["plugin", "install"]:
    # agy's native plugin manager: copy the plugin into the configured plugin root.
    import shutil
    source = Path(sys.argv[3])
    target = Path(os.environ["MEMORY_AGY_PLUGIN_ROOT"]) / json.loads((source / "plugin.json").read_text())["name"]
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    raise SystemExit(0)
if os.environ.get("MEMORY_AGY_HOOKS") == "1":
    # agy runs the installed plugin's PreInvocation hook before the first model call.
    import subprocess, uuid
    shim = Path(os.environ["MEMORY_AGY_PLUGIN_ROOT"]) / "memory-framework"
    conversation = str(uuid.uuid4())
    transcript = Path(os.environ["FAKE_CLIENT_LOG"]).with_name(conversation + ".jsonl")
    transcript.touch()
    payload = {"hookEventName": "PreInvocation", "conversationId": conversation,
               "rootConversationId": conversation, "transcriptPath": str(transcript),
               "invocationNum": 0, "initialNumSteps": 1}
    done = subprocess.run(["sh", "./hook.sh", "PreInvocation"], cwd=shim, input=json.dumps(payload),
                          text=True, capture_output=True, check=True)
    steps = json.loads(done.stdout).get("injectSteps", [])
    entry["prompt"] = "".join(
        step.get("systemMessage", {}).get("systemMessage", "") or step.get("errorMessage", {}).get("userMessage", "")
        for step in steps
    )
with open(os.environ["FAKE_CLIENT_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(entry) + "\\n")
""",
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, log


def test_readonly_mode_zero_bank_writes_and_frozen_bank_support(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)
    # Also place a FROZEN sentinel to prove --mode readonly works on genuinely frozen banks with 0 bank writes!
    (workspace.memory_dir / "FROZEN").write_text("frozen\n", encoding="utf-8")
    before_bank = _tree_snapshot(workspace.root)

    for client_name, wrapper, extra_args in (
        ("codex", CODEX_BIN, ["exec", "solve kernel"]),
        ("claude", CLAUDE_BIN, ["-p", "solve kernel"]),
        ("agy", AGY_BIN, ["--accept-limitations", "-p", "solve kernel"]),
    ):
        exe, log = _fake_client(tmp_path, client_name)
        env = os.environ.copy()
        env.pop("MEMORY_MODE", None)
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

        # --list and --snapshot outside bank also succeed in readonly mode with zero bank writes
        res_list = subprocess.run(
            [str(wrapper), "--mode", "readonly", "--list"],
            cwd=workspace.root,
            env=env,
            text=True,
            capture_output=True,
        )
        assert res_list.returncode == 0 and "build" in res_list.stdout

        snap_out = tmp_path / f"snap-{client_name}"
        res_snap = subprocess.run(
            [str(wrapper), "--mode", "readonly", "--snapshot", "build", str(snap_out)],
            cwd=workspace.root,
            env=env,
            text=True,
            capture_output=True,
        )
        assert res_snap.returncode == 0, res_snap.stderr

    # Remove FROZEN and verify pure MEMORY_MODE=readonly bank snapshot stays 100% byte-identical too
    assert _tree_snapshot(workspace.root) == before_bank
    (workspace.memory_dir / "FROZEN").unlink()
    before_unfrozen = _tree_snapshot(workspace.root)

    ro_sub_env = dict(os.environ, MEMORY_WORKSPACE=str(workspace.root), MEMORY_MODE="readonly")
    for ok_cmd in (
        [sys.executable, str(MEMORY_PY), "validate"],
        [sys.executable, str(LOAD_PY), "--id", "reference.docs.api"],
        [sys.executable, str(MEMORY_PY), "render", "--task", "build", "--readonly", "--output", str(tmp_path / "ro_view.md")],
    ):
        r = subprocess.run(ok_cmd, env=ro_sub_env, text=True, capture_output=True)
        assert r.returncode == 0, r.stderr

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
        assert mut.returncode == 2 and "read-only" in mut.stderr

    assert _tree_snapshot(workspace.root) == before_unfrozen


def test_cli_flag_ordering_empty_duplicate_and_agy_resume_utilities(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)
    exe, log = _fake_client(tmp_path, "cli-hardening")
    env = dict(
        os.environ,
        MEMORY_WORKSPACE=str(workspace.root),
        MEMORY_CODEX_BIN=str(exe),
        MEMORY_CLAUDE_BIN=str(exe),
        MEMORY_AGY_BIN=str(exe),
        FAKE_CLIENT_LOG=str(log),
        CODEX_HOME=str(tmp_path / "codex-home"),
        MEMORY_AGY_AGENT_ROOT=str(tmp_path / "agy-agents"),
    )

    # Misplaced --mode after native options must fail closed instead of silently running mainline
    for wrapper, args in (
        (CODEX_BIN, ["--task", "build", "-m", "gpt", "--mode", "readonly", "exec", "x"]),
        (CLAUDE_BIN, ["--task", "build", "--model", "sonnet", "--mode", "readonly", "-p", "x"]),
        (AGY_BIN, ["--task", "build", "--accept-limitations", "--model", "m", "--mode", "readonly", "-p", "x"]),
        (CLAUDE_BIN, ["--mode=", "--task", "build", "-p", "x"]),
        (CLAUDE_BIN, ["--mode", "readonly", "--mode", "mainline", "--task", "build", "-p", "x"]),
    ):
        r = subprocess.run([str(wrapper), *args], cwd=workspace.root, env=env, text=True, capture_output=True)
        assert r.returncode == 2, f"Expected rejection for {args}: {r.stdout}"

    # Native agy --mode plan BEFORE --memory-mode readonly works cleanly, and -r/--resume/conversations work
    r_agy = subprocess.run(
        [str(AGY_BIN), "--mode", "plan", "--memory-mode", "readonly", "--task", "build", "--accept-limitations", "-r", "conv-123", "-p", "cont"],
        cwd=workspace.root,
        env=env,
        text=True,
        capture_output=True,
        start_new_session=True,
    )
    assert r_agy.returncode == 0, r_agy.stderr
    assert "A resumed conversation receives" in r_agy.stderr
    call = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert call["memory_mode"] == "readonly"
    assert call["argv"] == ["--mode", "plan", "-r", "conv-123", "-p", "cont"]
    assert "Read-only workspace memory session" in call["prompt"]

    r_conv = subprocess.run([str(AGY_BIN), "conversations", "list"], cwd=workspace.root, env=env, text=True, capture_output=True)
    assert r_conv.returncode == 0
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["argv"] == ["conversations", "list"]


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


def test_concurrent_worktrees_three_way_diff_and_safe_drop_guards(workspace, tmp_path):
    _fresh_annotated_workspace(workspace)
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

    # Git-invalid worktree IDs (`a.`, `b.lock`) are rejected up front
    for bad_id in ("a.", "b.lock", "../esc"):
        bad = subprocess.run(
            [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "create", "--id", bad_id],
            capture_output=True,
            text=True,
        )
        assert bad.returncode == 2

    # Pre-existing collided branch is rejected rather than blindly adopted
    subprocess.run(["git", "-C", str(workspace.root), "branch", "mem/practice-collided"], check=True)
    coll = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "create", "--id", "collided"],
        capture_output=True,
        text=True,
    )
    assert coll.returncode == 2 and "already exists" in coll.stderr
    subprocess.run(["git", "-C", str(workspace.root), "branch", "-D", "mem/practice-collided"], check=True)

    # Concurrent creation of 3 worktrees under flock
    def _create_wt(wid: str) -> dict:
        r = subprocess.run(
            [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "create", "--id", wid],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(r.stdout)

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        metas = list(pool.map(_create_wt, ["op-a", "op-b", "op-clean"]))

    wt_a = Path(metas[0]["path"])
    wt_b = Path(metas[1]["path"])
    wt_clean = Path(metas[2]["path"])

    # Advance mainline AFTER fork by adding a brand-new mainline record!
    # 3-way inspection MUST NOT falsely report that op-a / op-b / op-clean deleted this new mainline record!
    write_record(workspace, "reference", "docs", "post-fork", "Added on mainline after worktrees forked.")
    from memory_framework.updates import submit_incremental_update
    sub_main = workspace.generated_dir / "updates" / "m1" / "submission.json"
    write_json(
        sub_main,
        {
            "version": 1,
            "task": "build",
            "records": {"reference.docs.post-fork": {"always": "not-always", "task_label": "lazy"}},
        },
    )
    submit_incremental_update(workspace, sub_main)
    subprocess.run(["git", "-C", str(workspace.root), "add", ".memory"], check=True)
    subprocess.run(["git", "-C", str(workspace.root), "commit", "-m", "mainline post-fork"], check=True, capture_output=True)

    # Evolve op-a and op-b
    from memory_framework.workspace import Workspace as WsCls

    ws_a, ws_b = WsCls(wt_a), WsCls(wt_b)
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
    subprocess.run([sys.executable, str(MEMORY_PY), "--workspace", str(wt_a), "update", "submit", str(sub_a)], check=True)

    write_record(ws_b, "playbook", "ops", "vf-additive", "LNEXP and VALU share EXQ0+EXQ1 additively.")
    write_record(ws_b, "reference", "docs", "api", "Authoritative API contract + op-b note.")
    # Also modify a category body in op-b to verify structural hash detection
    write_category(ws_b, "playbook", "ops", notes="Updated category notes in op-b.")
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
    subprocess.run([sys.executable, str(MEMORY_PY), "--workspace", str(wt_b), "update", "submit", str(sub_b)], check=True)

    # Zero-mutation check: inspect must NOT falsely attribute `reference.docs.post-fork` as deleted!
    insp = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "inspect"],
        check=True,
        capture_output=True,
        text=True,
    )
    packet = json.loads(insp.stdout)
    assert packet["worktree_count"] == 3
    assert packet["cross_worktree_record_overlaps"] == {"reference.docs.api": ["op-a", "op-b"]}
    assert packet["category_clusters"] == {
        "playbook.ops": ["op-a:playbook.ops.l2-coalesce", "op-b:playbook.ops.vf-additive"],
        "reference.docs": ["op-a:reference.docs.api", "op-b:reference.docs.api"],
    }
    by_wt = {w["id"]: w for w in packet["worktrees"]}
    assert by_wt["op-clean"]["deleted_records"] == []
    assert by_wt["op-clean"]["has_deltas"] is False
    assert by_wt["op-b"]["modified_categories"] == ["playbook.ops"]

    insp_md = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "inspect", "--format", "markdown"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Modified categories: `playbook.ops`" in insp_md.stdout

    # Non-forced drop of clean untouched worktree succeeds!
    ok_clean_drop = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-clean"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(ok_clean_drop.stdout)["dropped"][0]["id"] == "op-clean"

    # Non-forced drop refuses when a worktree has a clean unpublished code commit or modified local policy!
    meta_c2 = _create_wt("op-commit")
    wt_c2 = Path(meta_c2["path"])
    (wt_c2 / "notes.txt").write_text("unpublished work\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_c2), "add", "notes.txt"], check=True)
    subprocess.run(["git", "-C", str(wt_c2), "commit", "-m", "clean unpublished commit"], check=True, capture_output=True)
    refuse_unpub = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-commit"],
        capture_output=True,
        text=True,
    )
    assert refuse_unpub.returncode == 2 and "unpublished commits" in refuse_unpub.stderr

    # Malformed file in op-b marks comparison_complete=False WITHOUT fabricating 38 fake deletions, and --force drop still works!
    (wt_b / ".memory" / "records" / "playbook" / "ops" / "broken.md").write_text("not toml\n", encoding="utf-8")
    insp_broken = json.loads(
        subprocess.run(
            [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "inspect", "op-b"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    wt_b_info = insp_broken["worktrees"][0]
    assert wt_b_info["comparison_complete"] is False
    assert wt_b_info["deleted_records"] == []

    # Active client lease blocks even --force drop!
    reg_dir = wt_a / ".memory" / "state" / "clients" / "claude" / "registrations"
    reg_dir.mkdir(parents=True, exist_ok=True)
    cur_pid = os.getpid()
    cur_stime = Path(f"/proc/{cur_pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
    fake_reg = reg_dir / f"{'a' * 32}.json"
    fake_reg.write_text(json.dumps({"pid": cur_pid, "process_start_time": cur_stime}), encoding="utf-8")
    blocked_active = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-a", "--force"],
        capture_output=True,
        text=True,
    )
    assert blocked_active.returncode == 2 and "active" in blocked_active.stderr
    fake_reg.unlink()

    ok_drop = subprocess.run(
        [sys.executable, str(MEMORY_PY), "--workspace", str(workspace.root), "worktree", "drop", "op-a", "op-b", "op-commit", "--force"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert len(json.loads(ok_drop.stdout)["dropped"]) == 3


def test_distill_skill_metadata_and_clean_package_build_under_readonly_env(workspace, tmp_path):
    auto_content = render_auto_view(workspace)["content"]
    assert "`distill-memory`" in auto_content

    archive = tmp_path / "memory-framework-test.tar.gz"
    res = subprocess.run(
        [sys.executable, str(PACKAGE_PY), str(REPOSITORY), str(archive)],
        cwd=REPOSITORY,
        env=dict(os.environ, MEMORY_MODE="readonly"),
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr
    assert archive.is_file()
