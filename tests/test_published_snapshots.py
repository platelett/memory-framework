from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest

from agy import hooks
from claude.adapter import ClaudeAdapter
from codex.adapter import CodexAdapter
from conftest import complete_proposal, write_json, write_record, write_task
from memory_framework.errors import ValidationError
from memory_framework.parsing import load_records
from memory_framework.preflight import ensure_task_annotations
from memory_framework.published import (
    RETIRED_GRACE_GENERATIONS,
    candidate_published_generations,
    publish_workspace_snapshot,
)
from memory_framework.relabel import apply_relabel, prepare_relabel
from memory_framework.rendering import _record_key, render_task_view
from memory_framework.updates import submit_incremental_update
from memory_framework.validation import validate_workspace
from memory_framework.workspace import Workspace


LOADER = Path(__file__).resolve().parents[1] / "scripts/load.py"


def _label_task(
    workspace,
    task_id: str | None,
    *,
    sharing: str = "shared",
    always: str = "not-always",
    task_label: str = "lazy",
) -> None:
    proposal = prepare_relabel(workspace, scope="pending", sharing=sharing, task_id=task_id)
    complete_proposal(proposal, always=always, task=task_label)
    apply_relabel(workspace, proposal)


def _run_loader(workspace, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LOADER), "--workspace", str(workspace.root), *args],
        text=True,
        capture_output=True,
        cwd=workspace.root,
        check=False,
    )


def test_mid_edit_working_tree_does_not_break_hooks_readonly_or_loader(workspace, tmp_path, monkeypatch):
    rec = write_record(workspace, "reference", "docs", "sync", "SYNC_V1")
    task_file = write_task(workspace, "build")
    _label_task(workspace, "build", always="not-always", task_label="lazy")
    key = _record_key(load_records(workspace.records_dir)["reference.docs.sync"])
    cue_v1 = "Read when work concerns sync behavior."

    # Simulate an in-flight edit in another session: modified prose, changed load_when,
    # an unannotated new record, broken TOML in a third draft file, and a broken aliases file.
    rec.write_text(
        rec.read_text(encoding="utf-8")
        .replace("SYNC_V1", "SYNC_V2")
        .replace(cue_v1, "Read when work concerns sync v2 behavior."),
        encoding="utf-8",
    )
    write_record(workspace, "playbook", "build", "draft", "UNSUBMITTED_DRAFT")
    broken = workspace.records_dir / "reference" / "docs" / "half-written.md"
    broken.write_text("+++\nid = 'broken\n", encoding="utf-8")
    aliases_file = workspace.memory_dir / "record-aliases.json"
    aliases_file.write_text("{corrupt-json", encoding="utf-8")

    # Authoring validation still catches the dirty working tree strictly.
    with pytest.raises(ValidationError):
        validate_workspace(workspace)
    with pytest.raises(ValidationError):
        render_task_view(workspace, "build")

    # 1. Live agy hooks (PreInvocation & PreToolUse subagent check) serve V1 cleanly.
    monkeypatch.setenv("MEMORY_WORKSPACE", str(workspace.root))
    monkeypatch.setenv("MEMORY_TASK", "all-lazy")
    monkeypatch.setenv("MEMORY_SESSION_ID", "launch-snap")
    monkeypatch.setenv("MEMORY_AGY_HOOKS", "1")
    transcript = tmp_path / "conv.jsonl"
    transcript.touch()
    conv_id = "11111111-2222-3333-4444-555555555555"
    out = hooks.run(
        "PreInvocation",
        {
            "conversationId": conv_id,
            "rootConversationId": conv_id,
            "transcriptPath": str(transcript),
            "invocationNum": 0,
            "initialNumSteps": 0,
        },
    )
    injected_text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert cue_v1 in injected_text and "UNSUBMITTED_DRAFT" not in injected_text

    allow = hooks.run(
        "PreToolUse",
        {
            "conversationId": conv_id,
            "rootConversationId": conv_id,
            "transcriptPath": str(transcript),
            "toolCall": {
                "id": "call-1",
                "name": "invoke_subagent",
                "args": {"Prompt": "Memory-Task: build\nDo work."},
            },
        },
    )
    assert allow == {"decision": "allow"}

    # 2. load.py serves V1 by condition and short ID with canonical Source path despite malformed aliases.
    loaded_by_cue = _run_loader(workspace, cue_v1)
    assert loaded_by_cue.returncode == 0, loaded_by_cue.stderr
    assert "SYNC_V1" in loaded_by_cue.stdout and "SYNC_V2" not in loaded_by_cue.stdout
    assert f"Source: {rec}" in loaded_by_cue.stdout

    loaded_by_id = _run_loader(workspace, "--id", key)
    assert loaded_by_id.returncode == 0, loaded_by_id.stderr
    assert "SYNC_V1" in loaded_by_id.stdout

    # 3. Readonly launches succeed even when a task file is temporarily missing or broken, with zero bank writes.
    saved_task_text = task_file.read_text(encoding="utf-8")
    task_file.unlink()
    before_bank = {
        str(p): p.lstat().st_mtime_ns
        for p in workspace.memory_dir.rglob("*")
        if not p.is_symlink()
    }
    ensure_task_annotations(
        workspace,
        "build",
        classify=lambda *_: pytest.fail("readonly must not classify"),
        client_name="test",
        readonly=True,
    )
    codex_adapter = CodexAdapter(
        workspace,
        codex_home=tmp_path / "codex-home",
        executable="true",
        session_mode="readonly",
    )
    profile_name, profile_path = codex_adapter.build_task_profile("build")
    assert profile_path.is_file()
    codex_adapter.release_profile(profile_name)

    claude_adapter = ClaudeAdapter(
        workspace,
        executable="true",
        session_mode="readonly",
    )
    prompt_path = claude_adapter.build_task_prompt("build")
    assert cue_v1 in prompt_path.read_text(encoding="utf-8")
    claude_adapter.release_prompt(prompt_path)

    after_bank = {
        str(p): p.lstat().st_mtime_ns
        for p in workspace.memory_dir.rglob("*")
        if not p.is_symlink()
    }
    assert after_bank == before_bank

    # 4. Once broken drafts are cleaned and V2 is submitted, published advances atomically.
    task_file.write_text(saved_task_text, encoding="utf-8")
    broken.unlink()
    aliases_file.unlink()
    (workspace.records_dir / "playbook" / "build" / "draft.md").unlink()
    sub = tmp_path / "submit.json"
    write_json(
        sub,
        {
            "version": 1,
            "task": "build",
            "records": {"reference.docs.sync": {"always": "not-always", "task_label": "eager"}},
        },
    )
    submit_incremental_update(workspace, sub)
    loaded_v2 = _run_loader(workspace, "Read when work concerns sync v2 behavior.")
    assert loaded_v2.returncode == 0
    assert "SYNC_V2" in loaded_v2.stdout
    refreshed = render_task_view(workspace, "build", use_published=True)["content"]
    assert "SYNC_V2" in refreshed


def test_partial_task_submit_binds_rendered_loader_to_exact_pinned_generation(workspace, tmp_path):
    rec = write_record(workspace, "reference", "docs", "api", "BODY_V1")
    write_task(workspace, "build")
    write_task(workspace, "check")
    _label_task(workspace, "build", always="not-always", task_label="eager")
    _label_task(workspace, "check", always="not-always", task_label="lazy")
    cue = "Read when work concerns api behavior."
    key = _record_key(load_records(workspace.records_dir)["reference.docs.api"])

    # Edit prose WITHOUT changing load_when and submit ONLY for `build`, leaving `check` on V1.
    rec.write_text(rec.read_text(encoding="utf-8").replace("BODY_V1", "BODY_V2"), encoding="utf-8")
    sub = tmp_path / "sub.json"
    write_json(
        sub,
        {
            "version": 1,
            "task": "build",
            "records": {"reference.docs.api": {"always": "not-always", "task_label": "eager"}},
        },
    )
    submit_incremental_update(workspace, sub)

    build_view = render_task_view(workspace, "build", use_published=True, persist_output=False)["content"]
    assert "BODY_V2" in build_view

    check_view = render_task_view(workspace, "check", use_published=True, persist_output=False)["content"]
    gen_match = re.search(r"--generation\s+([0-9]{14}-[0-9a-f]{12})", check_view)
    assert gen_match is not None
    check_gen = gen_match.group(1)

    # Bound --generation returns V1 for BOTH unchanged cue and short ID even though V2 is current!
    assert "BODY_V1" in _run_loader(workspace, "--generation", check_gen, cue).stdout
    assert "BODY_V1" in _run_loader(workspace, "--generation", check_gen, "--id", key).stdout
    assert "BODY_V2" in _run_loader(workspace, cue).stdout


def test_shared_relabel_with_stale_local_preserves_prior_local_pin_and_blocks_leak(workspace, tmp_path):
    shared_rec = write_record(workspace, "reference", "docs", "api", "SHARED_V1")
    local_rec = write_record(workspace, "policy", "local", "machine", "LOCAL_V1")
    write_task(workspace, "build")
    _label_task(workspace, "build", sharing="shared", always="not-always", task_label="eager")
    _label_task(workspace, None, sharing="local", always="always")

    # Make local policy stale, then publish a shared-only update.
    local_rec.write_text(local_rec.read_text(encoding="utf-8").replace("LOCAL_V1", "LOCAL_UNSUBMITTED"), encoding="utf-8")
    shared_rec.write_text(shared_rec.read_text(encoding="utf-8").replace("SHARED_V1", "SHARED_V2"), encoding="utf-8")
    sub = tmp_path / "shared-sub.json"
    write_json(
        sub,
        {
            "version": 1,
            "task": "build",
            "records": {"reference.docs.api": {"always": "not-always", "task_label": "eager"}},
        },
    )
    submit_incremental_update(workspace, sub)

    # Default include_local=True render still succeeds from preserved V1 full pin without leaking LOCAL_UNSUBMITTED!
    full_view = render_task_view(workspace, "build", include_local=True, use_published=True, persist_output=False)["content"]
    assert "LOCAL_V1" in full_view and "LOCAL_UNSUBMITTED" not in full_view
    # Shared-only render gets SHARED_V2 immediately!
    shared_view = render_task_view(workspace, "build", include_local=False, use_published=True, persist_output=False)["content"]
    assert "SHARED_V2" in shared_view

    # Loader refuses to leak unsubmitted local policy when no local_ready snapshot exists at all.
    shutil.rmtree(workspace.state_dir / "published")
    leaked = _run_loader(workspace, "Read when work concerns machine behavior.")
    assert leaked.returncode == 2
    assert "unsubmitted changes" in leaked.stderr


def test_explicit_readonly_calls_on_clean_unprepared_bank_never_create_published_state(workspace, tmp_path):
    rec = write_record(workspace, "reference", "docs", "api", "CLEAN_BODY")
    write_task(workspace, "build")
    rec_hash = load_records(workspace.records_dir)["reference.docs.api"].content_hash
    write_json(
        workspace.matrix_path("shared"),
        {"version": 2, "always": {"reference.docs.api": {"label": "always", "record_hash": rec_hash}}, "tasks": {}},
    )
    if workspace.state_dir.exists():
        shutil.rmtree(workspace.state_dir)

    ensure_task_annotations(
        workspace,
        "build",
        classify=lambda *_: pytest.fail("must not classify"),
        client_name="test",
        readonly=True,
    )
    out = tmp_path / "ro-view.md"
    rendered = render_task_view(workspace, "build", output_path=out, write_manifest=False, session_mode="readonly")
    assert "CLEAN_BODY" in rendered["content"]
    assert not workspace.state_dir.exists()


def test_external_clean_update_like_git_pull_is_never_shadowed_by_older_published_snapshot(workspace):
    rec = write_record(workspace, "reference", "docs", "api", "BEFORE_PULL")
    write_task(workspace, "build")
    _label_task(workspace, "build", always="always")
    assert "BEFORE_PULL" in render_task_view(workspace, "build", use_published=True)["content"]

    rec.write_text(rec.read_text(encoding="utf-8").replace("BEFORE_PULL", "AFTER_PULL"), encoding="utf-8")
    new_hash = load_records(workspace.records_dir)["reference.docs.api"].content_hash
    matrix = json.loads(workspace.matrix_path("shared").read_text(encoding="utf-8"))
    matrix["always"]["reference.docs.api"]["record_hash"] = new_hash
    write_json(workspace.matrix_path("shared"), matrix)

    assert "AFTER_PULL" in _run_loader(workspace, "Read when work concerns api behavior.").stdout
    assert "AFTER_PULL" in render_task_view(workspace, "build", use_published=True)["content"]


def test_unpinned_old_generation_gets_full_grace_window_frozen_sentinel_and_symlink_defense(workspace, tmp_path):
    rec = write_record(workspace, "reference", "docs", "api", "GEN_0")
    write_task(workspace, "build")
    write_task(workspace, "check")
    _label_task(workspace, "build", always="not-always", task_label="eager")
    _label_task(workspace, "check", always="not-always", task_label="lazy")

    gen0 = (workspace.state_dir / "published" / "tasks" / "check").resolve()
    # Published generations declare kind="snapshot" + FROZEN and reject Workspace bank operations.
    assert (gen0 / ".memory" / "FROZEN").is_file()
    with pytest.raises(ValidationError, match="read-only snapshot"):
        Workspace(gen0, framework_root=workspace.framework_root)

    # Age gen0's mtime into the distant past while advancing `build` beyond RETIRED_GRACE_GENERATIONS.
    os.utime(gen0, (1000, 1000))
    for idx in range(1, RETIRED_GRACE_GENERATIONS + 3):
        rec.write_text(rec.read_text(encoding="utf-8").replace(f"GEN_{idx - 1}", f"GEN_{idx}"), encoding="utf-8")
        sub = tmp_path / f"sub-{idx}.json"
        write_json(
            sub,
            {
                "version": 1,
                "task": "build",
                "records": {"reference.docs.api": {"always": "not-always", "task_label": "eager"}},
            },
        )
        submit_incremental_update(workspace, sub)
    assert gen0.is_dir()

    # Now release `check` from gen0 by relabeling `check`: gen0 must STILL survive in the grace window!
    _label_task(workspace, "check", always="not-always", task_label="lazy")
    assert gen0.is_dir()

    # Symlinked `.memory/state` pointing to another bank is rejected by both published.py and load.py.
    foreign = tmp_path / "foreign-state"
    shutil.move(str(workspace.state_dir), str(foreign))
    os.symlink(str(foreign), workspace.state_dir)
    assert candidate_published_generations(workspace, "build") == []
    rec.write_text(rec.read_text(encoding="utf-8") + "\nDIRTY\n", encoding="utf-8")
    blocked = _run_loader(workspace, "Read when work concerns api behavior.")
    assert blocked.returncode == 2


def test_strict_generation_binding_readonly_relabel_and_local_corruption_isolation(workspace, tmp_path):
    rec = write_record(workspace, "reference", "docs", "api", "API_V1")
    _label_task(workspace, None, always="not-always")
    cue = "Read when work concerns api behavior."

    # 1. Explicit nonexistent --generation fails closed instead of silently returning live records.
    bad_gen = _run_loader(workspace, "--generation", "20990101000000-000000000000", cue)
    assert bad_gen.returncode == 2
    assert "unavailable or ineligible" in bad_gen.stderr

    # 2. First custom task mid-edit with zero previously published custom tasks still falls back cleanly for built-ins.
    (workspace.tasks_dir / "first-broken.md").write_text("+++\nid = 'broken\n", encoding="utf-8")
    ro_out = tmp_path / "ro-builtin.md"
    builtin_view = render_task_view(
        workspace, "all-lazy", output_path=ro_out, write_manifest=False, session_mode="readonly",
    )["content"]
    assert cue in builtin_view
    (workspace.tasks_dir / "first-broken.md").unlink()

    # 3. Clean external relabel (`not-always` -> `always`) + unpublished `git pull` under readonly
    # uses new matrix AND binds `live-<digest>` so subsequent dirtying cannot return old V1!
    rec.write_text(rec.read_text(encoding="utf-8").replace("API_V1", "API_V2"), encoding="utf-8")
    new_hash = load_records(workspace.records_dir)["reference.docs.api"].content_hash
    write_json(
        workspace.matrix_path("shared"),
        {"version": 2, "always": {"reference.docs.api": {"label": "always", "record_hash": new_hash}}, "tasks": {}},
    )
    ro_v2 = render_task_view(
        workspace, "all-lazy", output_path=ro_out, write_manifest=False, session_mode="readonly",
    )["content"]
    assert "API_V2" in ro_v2  # Must reflect `always` label (loaded body, not old `not-always` lazy catalog!)
    live_match = re.search(r"--generation\s+(live-[0-9a-f]{12})", ro_v2)
    assert live_match is not None
    live_token = live_match.group(1)
    assert "API_V2" in _run_loader(workspace, "--generation", live_token, "--id", "reference.docs.api").stdout

    # Dirtying working tree before V2 is published causes `live-<digest>` lookup to fail closed rather than serve V1.
    rec.write_text(rec.read_text(encoding="utf-8") + "\nUNSUBMITTED\n", encoding="utf-8")
    stale_lookup = _run_loader(workspace, "--generation", live_token, "--id", "reference.docs.api")
    assert stale_lookup.returncode == 2

    # 4. Corrupt `matrix.local.json` does not block `--exclude-local` loads or shared-only publication.
    rec.write_text(rec.read_text(encoding="utf-8").replace("\nUNSUBMITTED\n", ""), encoding="utf-8")
    workspace.matrix_path("local").write_text("{corrupt-local", encoding="utf-8")
    assert publish_workspace_snapshot(workspace) is not None
    shared_load = _run_loader(workspace, "--exclude-local", "--id", "reference.docs.api")
    assert shared_load.returncode == 0
    assert "API_V2" in shared_load.stdout

