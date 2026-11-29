from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memory_framework.config import (
    WRITE_CONFIRMATION_ENV,
    resolve_write_confirmation,
    set_write_confirmation,
    unset_write_confirmation,
)
from memory_framework.errors import ValidationError
from memory_framework.rendering import (
    render_auto_view,
    render_task_view,
    validate_generated_task_views,
)
from memory_framework.validation import validate_workspace
from memory_framework.workspace import Workspace, initialize_bank

from conftest import write_task


def _run_cli(workspace_root: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).resolve().parents[1] / "scripts" / "memory.py"
    env = dict(os.environ)
    env.pop(WRITE_CONFIRMATION_ENV, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(script), "--workspace", str(workspace_root), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_write_confirmation_precedence_and_exclude_local(tmp_path, monkeypatch):
    monkeypatch.delenv(WRITE_CONFIRMATION_ENV, raising=False)
    ws = initialize_bank(tmp_path / "bank")
    assert "/config.local.json" in (ws.memory_dir / ".gitignore").read_text(encoding="utf-8")

    # Built-in default is confirm
    assert resolve_write_confirmation(ws)["write_confirmation"] == "confirm"
    assert resolve_write_confirmation(ws)["source"] == "default"

    # Shared config overrides default
    set_write_confirmation(ws, "confirm-structural", sharing="shared")
    cfg = resolve_write_confirmation(ws)
    assert cfg["write_confirmation"] == "confirm-structural"
    assert cfg["source"] == "shared"
    assert (ws.memory_dir / "config.json").is_file()

    # Local config overrides shared, unless include_local=False
    set_write_confirmation(ws, "auto", sharing="local")
    assert resolve_write_confirmation(ws)["write_confirmation"] == "auto"
    assert resolve_write_confirmation(ws)["source"] == "local"
    assert resolve_write_confirmation(ws, include_local=False)["write_confirmation"] == "confirm-structural"

    # Environment variable overrides both local and shared
    monkeypatch.setenv(WRITE_CONFIRMATION_ENV, "confirm")
    cfg_env = resolve_write_confirmation(ws)
    assert cfg_env["write_confirmation"] == "confirm"
    assert cfg_env["source"] == f"env:{WRITE_CONFIRMATION_ENV}"
    monkeypatch.delenv(WRITE_CONFIRMATION_ENV)

    # Unset local falls back cleanly to shared and deletes empty file
    res = unset_write_confirmation(ws, sharing="local")
    assert res["removed"] is True
    assert not (ws.memory_dir / "config.local.json").exists()
    assert res["write_confirmation"] == "confirm-structural"


def test_write_confirmation_renders_into_views_and_invalidates_manifest(tmp_path, monkeypatch):
    monkeypatch.delenv(WRITE_CONFIRMATION_ENV, raising=False)
    ws = initialize_bank(tmp_path / "bank")
    write_task(ws)

    # Real framework instructions (not fixture stub)
    ws_real = Workspace(ws.root)
    view_confirm = render_task_view(ws_real, "build")["content"]
    auto_confirm = render_auto_view(ws_real)["content"]
    assert "Active write confirmation policy: `confirm`." in view_confirm
    assert "Active write confirmation policy: `confirm`." in auto_confirm
    assert "{{WRITE_CONFIRMATION_RULE}}" not in view_confirm
    assert "{{WRITE_CONFIRMATION_RULE}}" not in auto_confirm
    assert validate_generated_task_views(ws_real) == []

    # Switching to confirm-structural invalidates existing generated task view manifest!
    set_write_confirmation(ws_real, "confirm-structural", sharing="local")
    stale = validate_generated_task_views(ws_real)
    assert any("source state changed" in issue for issue in stale)

    view_struct = render_task_view(ws_real, "build")["content"]
    auto_struct = render_auto_view(ws_real)["content"]
    assert "Active write confirmation policy: `confirm-structural`." in view_struct
    assert "Active write confirmation policy: `confirm-structural`." in auto_struct
    assert "Policy changes, record deletions" in view_struct
    assert validate_generated_task_views(ws_real) == []

    # exclude_local ignores config.local.json and renders shared/default
    view_shared = render_task_view(ws_real, "build", include_local=False)["content"]
    assert "Active write confirmation policy: `confirm`." in view_shared

    # auto mode renders auto rule
    set_write_confirmation(ws_real, "auto", sharing="local")
    view_auto = render_task_view(ws_real, "build")["content"]
    assert "Active write confirmation policy: `auto`." in view_auto
    assert "FROZEN" in view_auto


def test_write_confirmation_validation_and_frozen_guard(tmp_path, monkeypatch):
    monkeypatch.delenv(WRITE_CONFIRMATION_ENV, raising=False)
    ws = initialize_bank(tmp_path / "bank")

    # Invalid mode rejected
    with pytest.raises(ValidationError, match="invalid write_confirmation"):
        set_write_confirmation(ws, "yolo", sharing="local")

    # Invalid env var rejected loudly
    monkeypatch.setenv(WRITE_CONFIRMATION_ENV, "bogus")
    with pytest.raises(ValidationError, match="invalid write_confirmation"):
        resolve_write_confirmation(ws)
    monkeypatch.delenv(WRITE_CONFIRMATION_ENV)

    # Malformed config file caught by validate_workspace
    (ws.memory_dir / "config.local.json").write_text(
        json.dumps({"version": 1, "write_confirmation": "auto", "extra": True}),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="unknown keys"):
        validate_workspace(ws)
    (ws.memory_dir / "config.local.json").unlink()

    # Frozen workspace refuses config mutation
    (ws.memory_dir / "FROZEN").write_text("", encoding="utf-8")
    with pytest.raises(ValidationError, match="frozen"):
        set_write_confirmation(ws, "auto", sharing="local")


def test_write_confirmation_cli_roundtrip(tmp_path):
    ws = initialize_bank(tmp_path / "bank")
    r_get = _run_cli(ws.root, "config", "get")
    assert r_get.returncode == 0, r_get.stderr
    assert json.loads(r_get.stdout)["write_confirmation"] == "confirm"

    r_set = _run_cli(ws.root, "config", "set", "write_confirmation", "confirm-structural", "--local")
    assert r_set.returncode == 0, r_set.stderr
    payload = json.loads(r_set.stdout)
    assert payload["write_confirmation"] == "confirm-structural"
    assert payload["source"] == "local"

    r_excl = _run_cli(ws.root, "config", "get", "--exclude-local")
    assert r_excl.returncode == 0
    assert json.loads(r_excl.stdout)["write_confirmation"] == "confirm"

    r_env = _run_cli(ws.root, "config", "get", env_extra={WRITE_CONFIRMATION_ENV: "auto"})
    assert r_env.returncode == 0
    assert json.loads(r_env.stdout)["write_confirmation"] == "auto"

    r_unset = _run_cli(ws.root, "config", "unset", "write_confirmation", "--local")
    assert r_unset.returncode == 0, r_unset.stderr
    assert json.loads(r_unset.stdout)["write_confirmation"] == "confirm"
