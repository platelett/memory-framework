from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import complete_proposal, write_record
from memory_framework.relabel import apply_relabel, prepare_relabel
from memory_framework.rendering import render_task_view
from memory_framework.stats import summarize_usage_stats, usage_log_path


FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
LOADER = FRAMEWORK_ROOT / "scripts" / "load.py"
MEMORY_CLI = FRAMEWORK_ROOT / "scripts" / "memory.py"


def _run_py(script: Path, workspace: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("MEMORY_STATS_DISABLE", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(script), "--workspace", str(workspace), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_usage_stats_hits_misses_reloads_renders_and_reset(workspace):
    write_record(workspace, "playbook", "build", "hot-recipe", "HOT_BODY")
    write_record(workspace, "reference", "docs", "cold-ref", "COLD_BODY")
    for sharing in ("shared", "local"):
        prop = prepare_relabel(workspace, scope="all", sharing=sharing)
        complete_proposal(prop)
        apply_relabel(workspace, prop)

    render_task_view(workspace, "all-lazy")

    # Load hot-recipe twice in same session (1 hit + 1 compaction-style reload) + once in a second session
    r1 = _run_py(
        LOADER, workspace.root, "--id", "playbook.build.hot-recipe",
        extra_env={"MEMORY_CLIENT": "agy", "MEMORY_TASK": "all-lazy", "MEMORY_SESSION_ID": "sess-1"},
    )
    assert r1.returncode == 0, r1.stderr
    r2 = _run_py(
        LOADER, workspace.root, "--id", "playbook.build.hot-recipe",
        extra_env={"MEMORY_CLIENT": "agy", "MEMORY_TASK": "all-lazy", "MEMORY_SESSION_ID": "sess-1"},
    )
    assert r2.returncode == 0, r2.stderr
    r3 = _run_py(
        LOADER, workspace.root, "Read when work concerns hot-recipe behavior.",
        extra_env={"MEMORY_CLIENT": "codex", "MEMORY_TASK": "all-lazy", "MEMORY_SESSION_ID": "sess-2"},
    )
    assert r3.returncode == 0, r3.stderr
    # Trigger one miss to verify miss telemetry
    r_miss = _run_py(
        LOADER, workspace.root, "--id", "playbook.build.nonexistent",
        extra_env={"MEMORY_CLIENT": "claude", "MEMORY_TASK": "all-lazy", "MEMORY_SESSION_ID": "sess-2"},
    )
    assert r_miss.returncode == 2

    cli_res = _run_py(MEMORY_CLI, workspace.root, "stats", "--task", "all-lazy", "--promote-threshold", "3")
    assert cli_res.returncode == 0, cli_res.stderr
    st = json.loads(cli_res.stdout)
    assert st["total_loads"] == 4
    assert st["hits"] == 3
    assert st["misses"] == 1
    assert st["hit_rate"] == 0.75
    assert st["total_renders"] == 1
    assert st["distinct_sessions"] == 2
    assert st["loads_by_mode"] == {"condition": 1, "id": 3}
    assert st["loads_by_client"] == {"agy": 2, "claude": 1, "codex": 1}

    assert len(st["top_loaded"]) == 1
    hot = st["top_loaded"][0]
    assert hot["id"] == "playbook.build.hot-recipe"
    assert hot["load_count"] == 3
    assert hot["reload_count"] == 1
    assert hot["distinct_sessions"] == 2
    assert hot["disposition"] == "lazy"

    assert [r["id"] for r in st["reloaded_in_session"]] == ["playbook.build.hot-recipe"]
    assert [r["id"] for r in st["promote_candidates"]] == ["playbook.build.hot-recipe"]
    assert [r["id"] for r in st["never_loaded_lazy"]] == ["reference.docs.cold-ref"]
    assert st["miss_summary"]["total_misses"] == 1
    assert st["miss_summary"]["by_mode"] == {"id": 1}

    # Reset clears usage log cleanly
    rst = _run_py(MEMORY_CLI, workspace.root, "stats", "--reset")
    assert rst.returncode == 0, rst.stderr
    assert json.loads(rst.stdout)["had_log"] is True
    assert not usage_log_path(workspace).exists()
    after = summarize_usage_stats(workspace, task_id="all-lazy")
    assert after["total_loads"] == 0


def test_usage_stats_never_writes_to_frozen_bank_or_portable_snapshot(workspace, tmp_path):
    write_record(workspace, "playbook", "build", "recipe", "RECIPE_BODY")
    for sharing in ("shared", "local"):
        prop = prepare_relabel(workspace, scope="all", sharing=sharing)
        complete_proposal(prop)
        apply_relabel(workspace, prop)

    # 1. Portable snapshot MUST remain strictly write-free!
    from codex.snapshot import export_snapshot
    snap_dir = tmp_path / "snap"
    export_snapshot(workspace, "all-lazy", snap_dir)
    res_snap = subprocess.run(
        [sys.executable, str(snap_dir / "framework/scripts/load.py"), "--id", "playbook.build.recipe"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_snap.returncode == 0, res_snap.stderr
    assert not (snap_dir / ".memory" / "state").exists()

    # 2. Frozen bank MUST remain strictly write-free!
    usage_log_path(workspace).unlink(missing_ok=True)
    (workspace.memory_dir / "FROZEN").write_text("frozen\n", encoding="utf-8")
    res_frz = _run_py(LOADER, workspace.root, "--id", "playbook.build.recipe")
    assert res_frz.returncode == 0, res_frz.stderr
    assert not usage_log_path(workspace).exists()
