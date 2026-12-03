"""Adversarial regression tests for all codex-sc P0/P1 findings on memory-framework v4."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mem.core.errors import FrozenPolicyError, GraphError, LookupError, MigrationError, SchemaError, ValidationError
from mem.drivers.agy import handle_agy_hook
from mem.drivers.shared import execute_get
from mem.engine.migrate import migrate_v3_to_v4
from mem.engine.promote import promote_entry
from mem.engine.sync import publish_bindings
from mem.store.io import atomic_write_text, format_frontmatter_markdown, format_profile_toml, format_store_toml
from mem.store.loader import load_store, load_store_graph, verify_frozen_manifest
from mem.store.publish import publish_store_snapshots


def _run_mem(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith(("MEM_", "MEMORY_")):
            env.pop(k, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["mem", *args], capture_output=True, text=True, env=env, check=False)


def _mk_store(root: Path, store_id: str, entries: list[dict], profiles: list[dict] | None = None, imports: list[dict] | None = None) -> Path:
    mem = root / ".memory"
    mem.mkdir(parents=True, exist_ok=True)
    atomic_write_text(mem / "memory.toml", format_store_toml(store=store_id, imports=imports))
    for e in entries:
        atomic_write_text(
            mem / "entries" / e["scope"] / f"{e['slug']}.md",
            format_frontmatter_markdown(
                {"title": e["title"], "authority": e.get("authority", "reference"), "when": e["when"]},
                e["body"],
            ),
        )
    for pr in profiles or []:
        atomic_write_text(
            mem / "profiles" / f"{pr['id']}.toml",
            format_profile_toml(profile_id=pr["id"], title=pr["title"], description="", scopes=pr.get("scopes", ["**"])),
        )
    return root


def test_p02_p03_frozen_inner_tamper_symlink_omitted_and_command_gates(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _mk_store(
        tmp_path / "repo",
        "demo",
        entries=[
            {"scope": "hw", "slug": "vis", "title": "Visible", "when": "When vis", "body": "VISIBLE_BODY"},
            {"scope": "hw", "slug": "hid", "title": "Hidden", "when": "When hid", "body": "OMITTED_SECRET"},
        ],
        profiles=[{"id": "op", "title": "Op", "scopes": ["**"]}],
    )
    publish_bindings(repo, profile="op", bind_args=["demo://hw/vis=preload", "demo://hw/hid=omit"], state_base=state)

    out_dir = tmp_path / "frozen"
    r_frz = _run_mem("freeze", "--workspace", str(repo), "--profile", "op", "--output-dir", str(out_dir), env_extra={"MEM_STATE_DIR": str(state)})
    assert r_frz.returncode == 0, r_frz.stderr
    fm_path = Path(json.loads(r_frz.stdout)["frozen_manifest"])
    fm = verify_frozen_manifest(fm_path)
    # P0-3: all-lazy is NOT auto-authorized; omitted body is NOT materialized!
    assert "all-lazy" not in fm.allowed_profiles
    assert "OMITTED_SECRET" not in (fm.snapshot_dir / "manifest.json").read_text(encoding="utf-8")

    # P0-3: `get`, `find`, `export` cannot see omitted entries or unlisted profiles; `check`, `workspace status`, `render --output` fail closed
    assert _run_mem("--frozen-manifest", str(fm_path), "get", "--profile", "all-eager", "When vis").returncode != 0
    assert _run_mem("--frozen-manifest", str(fm_path), "render", "--profile", "op", "--output", str(tmp_path / "evil.md")).returncode != 0
    assert not (tmp_path / "evil.md").exists()
    r_vf = _run_mem("verify-frozen", str(fm_path), "--expected-sha256", fm.outer_file_sha256, "--json")
    assert r_vf.returncode == 0 and json.loads(r_vf.stdout)["ok"] is True
    r_find = _run_mem("--frozen-manifest", str(fm_path), "find", "OMITTED_SECRET", "--json")
    assert r_find.returncode == 0 and json.loads(r_find.stdout)["hits"] == []
    r_exp = _run_mem("--frozen-manifest", str(fm_path), "export")
    assert r_exp.returncode == 0 and json.loads(r_exp.stdout)["count"] == 1
    assert _run_mem("--frozen-manifest", str(fm_path), "check", "--workspace", str(repo)).returncode != 0
    assert _run_mem("--frozen-manifest", str(fm_path), "workspace", "status", "--workspace", str(tmp_path)).returncode != 0

    # P0-2: Mutating INNER snapshot manifest.json MUST fail verify_frozen_manifest!
    inner_p = fm.snapshot_dir / "manifest.json"
    orig_inner = inner_p.read_text(encoding="utf-8")
    os.chmod(inner_p, 0o644)
    inner_p.write_text(orig_inner.replace("VISIBLE_BODY", "POISONED_BODY"), encoding="utf-8")
    with pytest.raises(FrozenPolicyError, match="Inner snapshot manifest tampered"):
        verify_frozen_manifest(fm_path)
    inner_p.write_text(orig_inner, encoding="utf-8")

    # P0-2: Symlinked frozen_manifest.json MUST fail verify_frozen_manifest!
    sym_fm = tmp_path / "sym_fm.json"
    os.symlink(fm_path, sym_fm)
    with pytest.raises(FrozenPolicyError, match="Symlink"):
        verify_frozen_manifest(sym_fm)


def test_p04_shared_snapshot_ignores_local_config_and_rejects_symlink_bindings(tmp_path: Path) -> None:
    state = tmp_path / "state"
    up_real = _mk_store(tmp_path / "up_real", "up", entries=[{"scope": "s", "slug": "e", "title": "Real", "when": "When e", "body": "REAL_UP"}])
    up_evil = _mk_store(tmp_path / "up_evil", "up", entries=[{"scope": "s", "slug": "e", "title": "Evil", "when": "When e", "body": "EVIL_REMAP"}])
    down = _mk_store(tmp_path / "down", "down", entries=[], imports=[{"store": "up", "source": str(up_real)}])
    # Host-local config tries to override write_confirmation AND remap `up` to `up_evil`
    atomic_write_text(
        down / ".memory" / "config.local.toml",
        f'write_confirmation = "auto"\n[import_remaps]\nup = "{up_evil}"\n',
    )
    pub = publish_store_snapshots(down, state_base=state)
    shared_m = json.loads((state / "snapshots" / pub["shared_snapshot_sha"] / "manifest.json").read_text(encoding="utf-8"))
    full_m = json.loads((state / "snapshots" / pub["full_snapshot_sha"] / "manifest.json").read_text(encoding="utf-8"))
    assert shared_m["write_confirmation"] == "confirm-structural"
    assert shared_m["entries"][0]["body"].strip() == "REAL_UP"
    assert full_m["write_confirmation"] == "auto"
    assert full_m["entries"][0]["body"].strip() == "EVIL_REMAP"

    # Symlinked shared bindings dir pointing at bindings.local MUST be rejected!
    (down / ".memory" / "bindings.local").mkdir(parents=True, exist_ok=True)
    os.symlink(down / ".memory" / "bindings.local", down / ".memory" / "bindings")
    with pytest.raises(ValidationError, match="Symlink"):
        load_store(down)


def test_p12_transitive_import_narrowing_and_empty_scopes(tmp_path: Path) -> None:
    c = _mk_store(
        tmp_path / "c", "store-c",
        entries=[
            {"scope": "ok", "slug": "x", "title": "X", "when": "When x", "body": "CX"},
            {"scope": "secret", "slug": "y", "title": "Y", "when": "When y", "body": "CY"},
        ],
    )
    b = _mk_store(
        tmp_path / "b", "store-b",
        entries=[{"scope": "ok", "slug": "b1", "title": "B1", "when": "When b1", "body": "B1"}],
        imports=[{"store": "store-c", "source": str(c), "scopes": ["**"]}],
    )
    # A only imports `ok/**` from B -> MUST NOT receive `store-c://secret/y`!
    a = _mk_store(
        tmp_path / "a", "store-a",
        entries=[],
        imports=[{"store": "store-b", "source": str(b), "scopes": ["store-b://ok/**", "store-c://ok/**"]}],
    )
    g = load_store_graph(a)
    assert "store-b://ok/b1" in g.effective_entries
    assert "store-c://ok/x" in g.effective_entries
    assert "store-c://secret/y" not in g.effective_entries

    # Explicit empty `scopes = []` must stay empty (NEVER widened to `**`)
    a_empty = _mk_store(tmp_path / "a_empty", "store-ae", entries=[])
    atomic_write_text(
        a_empty / ".memory" / "memory.toml",
        f'schema = 4\nstore = "store-ae"\n\n[imports.store-c]\nsource = "{c}"\nscopes = []\n',
    )
    ge = load_store_graph(a_empty)
    assert ge.effective_entries == {}


def test_p13_unpin_inherited_pin_and_orphan_pruning(tmp_path: Path) -> None:
    state = tmp_path / "state"
    up = _mk_store(tmp_path / "up", "up", entries=[{"scope": "hw", "slug": "p", "title": "P", "when": "When p", "body": "v1"}])
    publish_bindings(up, bind_args=["up://hw/p=pin"], state_base=state)

    down = _mk_store(
        tmp_path / "down", "down",
        entries=[{"scope": "s", "slug": "delme", "title": "Del", "when": "When d", "body": "d"}],
        profiles=[{"id": "op", "title": "Op", "scopes": ["**"]}],
        imports=[{"store": "up", "source": str(up)}],
    )
    # Downstream masks upstream inherited pin with `omit`!
    publish_bindings(down, profile="op", bind_args=["up://hw/p=omit", "down://s/delme=preload"], state_base=state)
    pub = publish_store_snapshots(down, state_base=state)
    m = json.loads((state / "snapshots" / pub["full_snapshot_sha"] / "manifest.json").read_text(encoding="utf-8"))
    op_entries = {x["uri"]: x["binding"] for x in m["profiles"]["op"]["entries"]}
    assert op_entries["up://hw/p"] == "omit"

    # Editing up://hw/p body must NOT stale `all-lazy` due to `unpinned` tombstone!
    atomic_write_text(
        up / ".memory" / "entries" / "hw" / "p.md",
        format_frontmatter_markdown({"title": "P", "authority": "reference", "when": "When p"}, "v2"),
    )
    pub2 = publish_store_snapshots(down, state_base=state)
    m2 = json.loads((state / "snapshots" / pub2["full_snapshot_sha"] / "manifest.json").read_text(encoding="utf-8"))
    assert m2["profiles"]["all-lazy"]["stale_entries"] == []

    # Delete `down://s/delme` and republish -> orphan binding is pruned from bindings/op.toml!
    (down / ".memory" / "entries" / "s" / "delme.md").unlink()
    publish_bindings(down, profile="op", state_base=state)
    assert "down://s/delme" not in (down / ".memory" / "bindings" / "op.toml").read_text(encoding="utf-8")


def test_p15_promote_rejects_traversal_and_directory_evidence(tmp_path: Path) -> None:
    state = tmp_path / "state"
    dst = _mk_store(tmp_path / "xpu", "xpu-arch", entries=[])
    (dst / "subdir").mkdir()
    src = _mk_store(
        tmp_path / "cb", "cannbench",
        entries=[{"scope": "d", "slug": "e", "title": "E", "authority": "reference", "when": "When e", "body": "Bare word provenance only"}],
    )
    with pytest.raises(SchemaError):
        promote_entry(src_root=src, dst_root=dst, entry_key="cannbench://d/e", dst_scope="../escape", state_base=state)
    with pytest.raises(ValidationError, match="regular file"):
        promote_entry(src_root=src, dst_root=dst, entry_key="cannbench://d/e", dst_scope="dav3510/hw", evidence_path="subdir", state_base=state)
    with pytest.raises(ValidationError, match="Evidence gate"):
        promote_entry(src_root=src, dst_root=dst, entry_key="cannbench://d/e", dst_scope="dav3510/hw", state_base=state)


def test_p16_migrate_rejects_stale_v3_annotations(tmp_path: Path) -> None:
    src = tmp_path / "v3"
    (src / ".memory" / "records" / "reference" / "hw").mkdir(parents=True)
    (src / ".memory" / "task-types").mkdir(parents=True)
    (src / ".memory" / "annotations").mkdir(parents=True)
    (src / ".memory" / "records" / "reference" / "hw" / "r1.md").write_text(
        '+++\nid = "reference.hw.r1"\ntitle = "R1"\nlayer = "reference"\ncategory = "hw"\nload_when = "When r1"\n+++\n\nBody\n',
        encoding="utf-8",
    )
    (src / ".memory" / "task-types" / "t1.md").write_text("# T1\n", encoding="utf-8")
    # Task record_hash != always record_hash (stale!)
    (src / ".memory" / "annotations" / "matrix.json").write_text(
        json.dumps(
            {
                "always": {"reference.hw.r1": {"label": "not-always", "record_hash": "hash_new"}},
                "tasks": {"t1": {"task_hash": "th", "records": {"reference.hw.r1": {"label": "eager", "record_hash": "hash_old"}}}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(MigrationError, match="stale"):
        migrate_v3_to_v4(src, tmp_path / "v4_out")
    assert not (tmp_path / "v4_out" / ".memory").exists()

    # Even when always AND task carry the SAME stale hash != on-disk bytes, migration MUST fail closed (P1-6!)
    (src / ".memory" / "annotations" / "matrix.json").write_text(
        json.dumps(
            {
                "always": {"reference.hw.r1": {"label": "not-always", "record_hash": "matching_but_stale"}},
                "tasks": {"t1": {"task_hash": "th", "records": {"reference.hw.r1": {"label": "eager", "record_hash": "matching_but_stale"}}}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(MigrationError, match="stale"):
        migrate_v3_to_v4(src, tmp_path / "v4_out2")


def test_p06_agy_batched_subagents_validation(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _mk_store(tmp_path / "repo", "demo", entries=[{"scope": "hw", "slug": "a", "title": "A", "when": "When A", "body": "B"}])
    publish_store_snapshots(repo, state_base=state)
    env = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "all-lazy"}
    # Batched Subagents where 2nd prompt is missing Memory-Profile MUST be denied!
    res = handle_agy_hook(
        "PreToolUse",
        {
            "conversationId": "root",
            "toolCall": {
                "id": "batch1",
                "name": "invoke_subagent",
                "args": {
                    "Subagents": [
                        {"Prompt": "Memory-Profile: all-lazy\nTask 1"},
                        {"Prompt": "Task 2 missing directive"},
                    ]
                },
            },
        },
        env=env,
        state_base=state,
    )
    assert res["decision"] == "deny"

