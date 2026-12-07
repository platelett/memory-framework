"""CLI end-to-end and hardening edge-case tests for `mem` v4."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mem.core.errors import GraphError, ValidationError
from mem.core.graph import assert_unique_short_keys
from mem.core.model import Entry
from mem.store.io import (
    atomic_write_text,
    format_frontmatter_markdown,
    format_profile_toml,
    format_store_toml,
)
from mem.store.loader import load_store_graph


def _run_mem(*args: str, env_extra: dict[str, str] | None = None, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith(("MEM_", "MEMORY_")):
            env.pop(k, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["mem", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _setup_cli_store(root: Path, store_id: str = "demo") -> Path:
    mem_dir = root / ".memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(mem_dir / "memory.toml", format_store_toml(store=store_id))
    (root / "include").mkdir(exist_ok=True)
    (root / "include" / "rt.h").write_text("// rt\n", encoding="utf-8")
    atomic_write_text(
        mem_dir / "entries" / "hw" / "ub-banks.md",
        format_frontmatter_markdown(
            {
                "title": "UB Bank Conflict Guide",
                "authority": "reference",
                "when": "When tuning UB bank conflicts on Ascend 950",
                "cites": ["include/rt.h"],
            },
            "Silicon-verified 128 B subbank period for SIMT LDS/STS.",
        ),
    )
    atomic_write_text(
        mem_dir / "profiles" / "op-dev.toml",
        format_profile_toml(
            profile_id="op-dev",
            title="Operator Development",
            description="Kernel engineering",
            scopes=["**"],
        ),
    )
    return root


def test_cli_full_lifecycle_zero_write_and_workspace_status(tmp_path: Path) -> None:
    state = tmp_path / "state"
    env = {"MEM_STATE_DIR": str(state)}
    repo = _setup_cli_store(tmp_path / "repo")

    # 1. Publish author binding via CLI
    r_pub = _run_mem("publish", "--workspace", str(repo), "--profile", "op-dev", "--bind", "demo://hw/ub-banks=preload", "--json", env_extra=env)
    assert r_pub.returncode == 0, r_pub.stderr
    pub = json.loads(r_pub.stdout)
    assert "op-dev" in pub["profiles_fresh"]

    # 2. Check passes with --require-fresh
    r_chk = _run_mem("check", "--workspace", str(repo), "--require-fresh", "--json", env_extra=env)
    assert r_chk.returncode == 0, r_chk.stderr
    assert json.loads(r_chk.stdout)["ok"] is True

    # 3. Make `.memory/` read-only to prove 0-byte runtime writes during prepare / render / get / find / export!
    for dirpath, dirnames, filenames in os.walk(repo / ".memory"):
        for fn in filenames:
            os.chmod(Path(dirpath) / fn, 0o444)
    for dirpath, _, _ in sorted(os.walk(repo / ".memory"), reverse=True):
        os.chmod(dirpath, 0o555)

    try:
        r_prep = _run_mem("prepare", "--workspace", str(repo), "--profile", "op-dev", "--mode", "readonly", "--json", env_extra=env)
        assert r_prep.returncode == 0, r_prep.stderr
        prep = json.loads(r_prep.stdout)
        assert prep["api_version"] == 4
        assert "128 B subbank period" in prep["instructions"]

        r_ren = _run_mem("render", "--workspace", str(repo), "--profile", "op-dev", "--json", env_extra=env)
        assert r_ren.returncode == 0, r_ren.stderr
        assert json.loads(r_ren.stdout)["counts"]["preload"] == 1

        # Lookup by short_key, URI, and exact `when`
        r_exp = _run_mem("export", "--workspace", str(repo), env_extra=env)
        assert r_exp.returncode == 0, r_exp.stderr
        exp = json.loads(r_exp.stdout)
        assert exp["count"] == 1
        sk = exp["entries"][0]["short_key"]

        for q in (sk, "demo://hw/ub-banks", "When tuning UB bank conflicts on Ascend 950"):
            r_get = _run_mem("get", "--workspace", str(repo), q, "--json", env_extra=env)
            assert r_get.returncode == 0, f"failed for {q}: {r_get.stderr}"
            assert json.loads(r_get.stdout)["matched"][0]["short_key"] == sk

        r_find = _run_mem("find", "--workspace", str(repo), "subbank", "SIMT", "--json", env_extra=env)
        assert r_find.returncode == 0, r_find.stderr
        assert json.loads(r_find.stdout)["hits"][0]["short_key"] == sk

        # Freeze bundle + run against empty XDG state
        bundle = tmp_path / "frozen_out"
        r_frz = _run_mem("freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle), env_extra=env)
        assert r_frz.returncode == 0, r_frz.stderr
        fm_path = json.loads(r_frz.stdout)["frozen_manifest"]

        r_fprep = _run_mem(
            "--frozen-manifest", fm_path,
            "prepare", "--profile", "op-dev", "--mode", "readonly", "--json",
            env_extra={"MEM_STATE_DIR": str(tmp_path / "cold_empty_xdg")},
        )
        assert r_fprep.returncode == 0, r_fprep.stderr
        assert "128 B subbank period" in json.loads(r_fprep.stdout)["instructions"]

        # Workspace explicit members status (also verifies root leader store coexistence & subdir walk-up)
        atomic_write_text(
            tmp_path / "workspace.toml",
            'schema = 4\nworkspace = "test-ws"\nleader = "workspace-leader"\nmembers = ["repo"]\n',
        )
        r_ws = _run_mem("workspace", "status", "--workspace", str(tmp_path), "--json", env_extra=env)
        assert r_ws.returncode == 0, r_ws.stderr
        assert json.loads(r_ws.stdout)["members"][0]["store"] == "demo"

        # Add a root leader store alongside workspace.toml and verify status reports [root, demo]
        root_mem = tmp_path / ".memory"
        (root_mem / "entries").mkdir(parents=True)
        (root_mem / "profiles").mkdir(parents=True)
        atomic_write_text(
            root_mem / "memory.toml",
            format_store_toml(
                store="ws-leader",
                imports=[{"store": "demo", "source": "./repo", "scopes": ["**"]}],
            ),
        )
        atomic_write_text(
            root_mem / "profiles" / "workspace-leader.toml",
            'schema = 4\nid = "workspace-leader"\ntitle = "Leader"\ndescription = "Root leader"\nscopes = ["**"]\n',
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        src_env = {k: v for k, v in os.environ.items() if not k.startswith(("MEM_", "MEMORY_"))}
        src_env.update(env)
        src_env["PYTHONPATH"] = src_dir

        r_ws_both = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "workspace", "status", "--workspace", str(tmp_path), "--json"],
            env=src_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_ws_both.returncode == 0, r_ws_both.stderr
        ws_stores = [m["store"] for m in json.loads(r_ws_both.stdout)["members"]]
        assert ws_stores == ["ws-leader", "demo"]

        # Running `mem workspace status` from inside a member repo walks up to workspace.toml cleanly
        r_ws_sub = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "workspace", "status", "--json"],
            cwd=str(repo),
            env=src_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_ws_sub.returncode == 0, r_ws_sub.stderr
        assert [m["store"] for m in json.loads(r_ws_sub.stdout)["members"]] == ["ws-leader", "demo"]

        # Member session launched from workspace root (cwd=tmp_path, MEM_WORKSPACE=repo):
        # bare `mem check` must target the member store `demo`, NEVER the root leader store (audit P1-1)!
        member_env = {**src_env, "MEM_WORKSPACE": str(repo)}
        r_mem_from_root = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "check", "--json"],
            cwd=str(tmp_path),
            env=member_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_mem_from_root.returncode == 0, r_mem_from_root.stderr
        assert json.loads(r_mem_from_root.stdout)["store"] == "demo"

        # Plain shell at workspace root (no MEM_WORKSPACE) still targets root leader store `ws-leader`
        r_root_plain = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "check", "--json"],
            cwd=str(tmp_path),
            env=src_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_root_plain.returncode == 0, r_root_plain.stderr
        assert json.loads(r_root_plain.stdout)["store"] == "ws-leader"

        # Leader session (MEM_WORKSPACE=tmp_path) that cd's into member repo `repo` targets member `demo`
        leader_env = {**src_env, "MEM_WORKSPACE": str(tmp_path)}
        r_leader_in_member = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "check", "--json"],
            cwd=str(repo),
            env=leader_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_leader_in_member.returncode == 0, r_leader_in_member.stderr
        assert json.loads(r_leader_in_member.stdout)["store"] == "demo"

        # Unrelated MEM_WORKSPACE from another workspace must NOT override cwd's own workspace root store (audit Turn-2 P1-2)
        other_repo = _setup_cli_store(tmp_path / "other_unrelated_repo")
        unrelated_env = {**src_env, "MEM_WORKSPACE": str(other_repo)}
        r_unrelated = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "check", "--json"],
            cwd=str(tmp_path),
            env=unrelated_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_unrelated.returncode == 0, r_unrelated.stderr
        assert json.loads(r_unrelated.stdout)["store"] == "ws-leader"

        # `mem workspace status` from an external cwd still honors MEM_WORKSPACE pointing to a manifest root (audit Turn-2 P2-1)
        ext_cwd = tmp_path.parent / (tmp_path.name + "_ext")
        ext_cwd.mkdir(exist_ok=True)
        r_ws_ext = subprocess.run(
            [sys.executable, "-m", "mem.cli.main", "workspace", "status", "--json"],
            cwd=str(ext_cwd),
            env={**src_env, "MEM_WORKSPACE": str(tmp_path)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_ws_ext.returncode == 0, r_ws_ext.stderr
        assert [m["store"] for m in json.loads(r_ws_ext.stdout)["members"]] == ["ws-leader", "demo"]

        # Hook CLI stdin/stdout protocol (native agy camelCase envelope!)
        r_hk = _run_mem(
            "hook", "agy", "PreInvocation",
            env_extra={**env, "MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev"},
            stdin_text=json.dumps({"conversationId": "conv-cli-1", "rootConversationId": "conv-cli-1", "transcript_text": ""}),
        )
        assert r_hk.returncode == 0, r_hk.stderr
        hk_out = json.loads(r_hk.stdout)
        assert "128 B subbank period" in hk_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    finally:
        for dirpath, _, _ in os.walk(repo / ".memory"):
            os.chmod(dirpath, 0o755)
        for dirpath, _, filenames in os.walk(repo / ".memory"):
            for fn in filenames:
                os.chmod(Path(dirpath) / fn, 0o644)


def test_offline_remote_import_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "remote_imp"
    mem_dir = repo / ".memory"
    mem_dir.mkdir(parents=True)
    atomic_write_text(
        mem_dir / "memory.toml",
        format_store_toml(
            store="down",
            imports=[{"store": "up", "source": "git+https://example.invalid/up.git", "commit": "deadbeef1234"}],
        ),
    )
    with pytest.raises(GraphError, match="Offline fail-closed"):
        load_store_graph(repo)


def test_short_key_collision_guard() -> None:
    e1 = Entry(
        uri="s1://a/b", store="s1", scope="a", slug="b", sharing="shared",
        authority="reference", title="T1", when="W1", body="B1", rel_path="entries/a/b.md",
    )
    # Monkey-verify collision detector by subclassing property
    class FakeColliding(Entry):
        @property
        def short_key(self) -> str:
            return e1.short_key

    e2 = FakeColliding(
        uri="s2://c/d", store="s2", scope="c", slug="d", sharing="shared",
        authority="reference", title="T2", when="W2", body="B2", rel_path="entries/c/d.md",
    )
    with pytest.raises(ValidationError, match="short_key collision"):
        assert_unique_short_keys([e1, e2])
