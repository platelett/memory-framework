"""Comprehensive verification suite for memory-framework v4 (`src/mem/`)."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mem.core.errors import FrozenPolicyError, GraphError, LookupError, MigrationError, PublishError, ValidationError
from mem.drivers.agy import handle_agy_hook
from mem.drivers.shared import execute_get, prepare_session_payload, render_profile_payload
from mem.engine.migrate import migrate_v3_to_v4
from mem.engine.promote import promote_entry
from mem.engine.sync import publish_bindings
from mem.engine.validate import check_store
from mem.store.io import (
    atomic_write_text,
    format_bindings_toml,
    format_frontmatter_markdown,
    format_pins_toml,
    format_profile_toml,
    format_store_toml,
)
from mem.store.loader import active_frozen_manifest, load_store_graph
from mem.store.publish import materialize_frozen_bundle, prune_retired_snapshots, publish_store_snapshots
from mem.store.runtime import is_lease_record_alive, pin_session_snapshot, read_get_receipt


def _make_store(
    root: Path,
    store_id: str,
    *,
    entries: list[dict],
    profiles: list[dict],
    imports: list[dict] | None = None,
    local_entries: list[dict] | None = None,
) -> Path:
    mem_dir = root / ".memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(mem_dir / "memory.toml", format_store_toml(store=store_id, imports=imports))
    for e in entries:
        p = mem_dir / "entries" / e["scope"] / f"{e['slug']}.md"
        atomic_write_text(
            p,
            format_frontmatter_markdown(
                {
                    "title": e["title"],
                    "authority": e.get("authority", "reference"),
                    "when": e["when"],
                    "cites": e.get("cites"),
                    "legacy_id": e.get("legacy_id"),
                },
                e["body"],
            ),
        )
    for e in local_entries or []:
        p = mem_dir / "entries.local" / e["scope"] / f"{e['slug']}.md"
        atomic_write_text(
            p,
            format_frontmatter_markdown(
                {
                    "title": e["title"],
                    "authority": e.get("authority", "policy"),
                    "when": e["when"],
                },
                e["body"],
            ),
        )
    for pr in profiles:
        atomic_write_text(
            mem_dir / "profiles" / f"{pr['id']}.toml",
            format_profile_toml(
                profile_id=pr["id"],
                title=pr["title"],
                description=pr.get("description", ""),
                scopes=pr.get("scopes", ["**"]),
            ),
        )
    return root


def test_core_layer_has_zero_io_or_subprocess_imports() -> None:
    core_dir = Path(__file__).resolve().parents[1] / "src" / "mem" / "core"
    forbidden = {"os", "pathlib", "subprocess", "shutil", "socket", "tempfile", "io"}
    for py in sorted(core_dir.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{py} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, f"{py} imports from {node.module}"


def test_option_a_strict_body_digest_and_author_publish(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _make_store(
        tmp_path / "repo",
        "demo",
        entries=[
            {
                "scope": "hw",
                "slug": "sync",
                "title": "Sync rules",
                "authority": "reference",
                "when": "When writing barriers",
                "body": "Initial body text.",
            }
        ],
        profiles=[
            {"id": "p1", "title": "Profile 1", "scopes": ["**"]},
            {"id": "p2", "title": "Profile 2", "scopes": ["**"]},
        ],
    )
    uri = "demo://hw/sync"
    publish_bindings(repo, profile="p1", bind_args=[f"{uri}=on-demand"], state_base=state)
    publish_bindings(repo, profile="p2", bind_args=[f"{uri}=on-demand"], state_base=state)
    assert check_store(repo, require_fresh=True)["ok"] is True

    # Body-only edit (like e0187b3 adding a hard deadlock condition) -> BOTH p1 & p2 become stale!
    md_path = repo / ".memory" / "entries" / "hw" / "sync.md"
    atomic_write_text(
        md_path,
        format_frontmatter_markdown(
            {"title": "Sync rules", "authority": "reference", "when": "When writing barriers"},
            "Initial body text.\nCRITICAL: >64 cores causes hardware deadlock!",
        ),
    )
    rep = check_store(repo, require_fresh=True)
    assert rep["ok"] is False
    assert rep["profiles"]["p1"]["stale"] == 1
    assert rep["profiles"]["p2"]["stale"] == 1

    # Author upgrades p1 to preload via `mem publish` -> p1 is immediately fresh & published, p2 stays stale (Option A!)
    pub = publish_bindings(repo, profile="p1", bind_args=[f"{uri}=preload"], state_base=state)
    assert "p1" in pub["profiles_fresh"]
    assert pub["profiles_stale"]["p2"] == 1

    r1 = render_profile_payload(repo_root=repo, profile="p1", state_base=state)
    assert r1["counts"]["preload"] == 1
    with pytest.raises(PublishError):
        render_profile_payload(repo_root=repo, profile="p2", state_base=state, require_fresh=True)


def test_shared_vs_local_isolation_and_cross_store_passthrough_intersection(tmp_path: Path) -> None:
    state = tmp_path / "state"
    up = _make_store(
        tmp_path / "xpu",
        "xpu-arch",
        entries=[
            {"scope": "dav3510/hw", "slug": "ub", "title": "UB", "when": "When UB", "body": "UB facts"},
            {"scope": "secret/internal", "slug": "priv", "title": "Priv", "when": "When priv", "body": "Hidden"},
        ],
        local_entries=[
            {"scope": "local/host", "slug": "slurm", "title": "Host Slurm", "when": "When host", "body": "Host only"},
        ],
        profiles=[
            {"id": "arch-all", "title": "Arch All", "scopes": ["**"]},
        ],
    )
    publish_bindings(
        up,
        profile="arch-all",
        bind_args=[
            "xpu-arch://dav3510/hw/ub=preload",
            "xpu-arch://secret/internal/priv=preload",
            "xpu-arch://local/host/slurm=pin",
        ],
        state_base=state,
    )

    down = _make_store(
        tmp_path / "cb",
        "cannbench",
        entries=[
            {"scope": "ops", "slug": "exp", "title": "Exp op", "when": "When Exp", "body": "Exp notes"},
        ],
        profiles=[
            {"id": "op-dev", "title": "Op Dev", "scopes": ["**"]},
        ],
        imports=[
            {"store": "xpu-arch", "source": str(up), "scopes": ["dav3510/**"]},
        ],
    )
    publish_bindings(
        down,
        profile="op-dev",
        bind_args=[
            "cannbench://ops/exp=preload",
            "xpu-arch://dav3510/hw/ub=preload",
        ],
        state_base=state,
    )

    # 1. Downstream MUST NOT see upstream local entry OR upstream out-of-slice `secret/internal/priv`
    graph = load_store_graph(down, include_local=True)
    assert "xpu-arch://dav3510/hw/ub" in graph.effective_entries
    assert "xpu-arch://local/host/slurm" not in graph.effective_entries
    assert "xpu-arch://secret/internal/priv" not in graph.effective_entries

    # 2. Cross-store passthrough `xpu-arch:arch-all` MUST intersect with caller's import slice (`dav3510/**`) (P1-8)
    pass_view = render_profile_payload(repo_root=down, profile="xpu-arch:arch-all", state_base=state)
    uris = {e["uri"] for e in pass_view["entries"]}
    assert uris == {"xpu-arch://dav3510/hw/ub"}


def test_import_cycle_and_cites_escape_rejected(tmp_path: Path) -> None:
    a = _make_store(tmp_path / "a", "store-a", entries=[], profiles=[], imports=[{"store": "store-b", "source": str(tmp_path / "b")}])
    _make_store(tmp_path / "b", "store-b", entries=[], profiles=[], imports=[{"store": "store-a", "source": str(a)}])
    with pytest.raises(GraphError, match="cycle"):
        load_store_graph(a)

    # Symlink / traversal escape in `cites` must fail closed (P1-8)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    bad = _make_store(
        tmp_path / "bad_cites",
        "bad",
        entries=[
            {"scope": "s", "slug": "e", "title": "E", "when": "When e", "body": "B", "cites": ["../secret.txt"]}
        ],
        profiles=[],
    )
    with pytest.raises(ValidationError, match="Path traversal"):
        check_store(bad, validate_cites=True)

    sym_repo = tmp_path / "sym_cites"
    _make_store(
        sym_repo,
        "sym",
        entries=[
            {"scope": "s", "slug": "e", "title": "E", "when": "When e", "body": "B", "cites": ["link.txt"]}
        ],
        profiles=[],
    )
    os.symlink(outside, sym_repo / "link.txt")
    with pytest.raises(ValidationError, match="Symlink"):
        check_store(sym_repo, validate_cites=True)


def test_frozen_manifest_offline_cold_start_and_security_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    repo = _make_store(
        tmp_path / "repo",
        "demo",
        entries=[{"scope": "hw", "slug": "a", "title": "A", "when": "When A", "body": "Body A"}],
        local_entries=[{"scope": "local", "slug": "priv", "title": "Priv", "when": "When P", "body": "Host secret"}],
        profiles=[{"id": "op-dev", "title": "Op Dev", "scopes": ["**"]}],
    )
    publish_bindings(
        repo,
        profile="op-dev",
        bind_args=["demo://hw/a=preload", "demo://local/priv=pin"],
        state_base=state,
    )

    # Freeze via CLI-equivalent manifest with real manifest_sha256 + engine_digest, then DELETE live repo & use EMPTY XDG state (P0-1 & P0-2!)
    from mem.store.loader import compute_engine_digest
    import hashlib
    bundle = tmp_path / "arena_bundle"
    snap_sha, snap_dir = materialize_frozen_bundle(repo, bundle_dir=bundle / "snapshots", profile="op-dev")
    fm_body = {
        "schema": 4,
        "profile": "op-dev",
        "snapshot_sha": snap_sha,
        "snapshot_dir": str(snap_dir),
        "allowed_stores": {"demo": {"root": str(repo)}},
        "allowed_profiles": ["op-dev", "none"],
        "writable": False,
        "allow_imports_override": False,
        "allow_remote_fetch": False,
        "allow_local_overlay": False,
        "engine_digest": compute_engine_digest(),
    }
    fm_body["manifest_sha256"] = hashlib.sha256(json.dumps(fm_body, sort_keys=True).encode("utf-8")).hexdigest()
    fm_path = bundle / "frozen_manifest.json"
    fm_path.write_text(json.dumps(fm_body, indent=2, sort_keys=True), encoding="utf-8")
    shutil.rmtree(repo)
    empty_state = tmp_path / "empty_xdg"

    fm = active_frozen_manifest(fm_path)
    assert fm is not None
    prep = prepare_session_payload(repo_root=None, profile="op-dev", mode="readonly", state_base=empty_state, frozen=fm)
    assert "Body A" in prep["instructions"]
    assert "Host secret" not in prep["instructions"]  # Local overlay stripped!

    # `mem get` works offline with deleted repo & empty XDG
    got = execute_get(queries=["When A"], state_base=empty_state, frozen=fm)
    assert len(got["matched"]) == 1

    # Security boundary checks
    with pytest.raises(FrozenPolicyError):
        prepare_session_payload(repo_root=None, profile="op-dev", mode="mainline", frozen=fm)
    with pytest.raises(FrozenPolicyError):
        render_profile_payload(profile="all-eager", frozen=fm)
    with pytest.raises(FrozenPolicyError):
        publish_bindings(tmp_path, profile="op-dev", frozen=fm)

    monkeypatch.setenv("MEM_IMPORT_MAP", "demo=/tmp/evil")
    with pytest.raises(FrozenPolicyError, match="MEM_IMPORT_MAP"):
        active_frozen_manifest(fm_path)


def test_snapshot_gc_protects_pinned_sessions_and_nfs_leases(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _make_store(
        tmp_path / "repo",
        "demo",
        entries=[{"scope": "hw", "slug": "x", "title": "X", "when": "When X", "body": "v0"}],
        profiles=[{"id": "p", "title": "P", "scopes": ["**"]}],
    )
    pub0 = publish_bindings(repo, profile="p", bind_args=["demo://hw/x=preload"], state_base=state)
    snap0 = pub0["full_snapshot_sha"]
    pin_session_snapshot(session_id="long-lived-reader", snapshot_sha=snap0, repo_root=repo, profile="p", base=state)

    # Publish 12 newer versions so GC runs aggressively
    for i in range(1, 13):
        atomic_write_text(
            repo / ".memory" / "entries" / "hw" / "x.md",
            format_frontmatter_markdown({"title": "X", "authority": "reference", "when": "When X"}, f"v{i}"),
        )
        publish_bindings(repo, profile="p", bind_args=["demo://hw/x=preload"], state_base=state)

    prune_retired_snapshots(base=state, keep=2)
    assert (state / "snapshots" / snap0 / "manifest.json").is_file()

    # Remote NFS host lease stays alive within TTL without local /proc kill
    assert is_lease_record_alive({"hostname": "other-nfs-node", "pid": 99999999, "updated_at": time.time()}) is True
    assert is_lease_record_alive({"hostname": "other-nfs-node", "pid": 99999999, "updated_at": 1.0}) is False


def test_agy_hook_coexistence_and_sibling_receipt_isolation(tmp_path: Path) -> None:
    state = tmp_path / "state"
    repo = _make_store(
        tmp_path / "repo",
        "demo",
        entries=[
            {"scope": "hw", "slug": "a", "title": "Entry A", "when": "When A", "body": "BODY_A"},
            {"scope": "hw", "slug": "b", "title": "Entry B", "when": "When B", "body": "BODY_B"},
        ],
        profiles=[],
    )
    publish_store_snapshots(repo, state_base=state)

    # Inactive without MEM_AGY_HOOKS=1 (coexists with v3 MEMORY_AGY_HOOKS=1!)
    assert handle_agy_hook("PreInvocation", {"conversationId": "c1"}, env={"MEMORY_AGY_HOOKS": "1"}, state_base=state) == {}
    assert handle_agy_hook("PreToolUse", {"conversationId": "c1"}, env={"MEMORY_AGY_HOOKS": "1"}, state_base=state) == {"decision": "allow"}

    # Dual activation MUST fail closed (P0-6!)
    with pytest.raises(FrozenPolicyError, match="Both MEM_AGY_HOOKS=1"):
        handle_agy_hook("PreInvocation", {"conversationId": "c1"}, env={"MEM_AGY_HOOKS": "1", "MEMORY_AGY_HOOKS": "1"}, state_base=state)

    env = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "all-lazy"}
    # PreToolUse native camelCase envelope blocks invoke_subagent without Memory-Profile line
    blk = handle_agy_hook(
        "PreToolUse",
        {"conversationId": "root", "toolCall": {"id": "tc1", "name": "invoke_subagent", "args": {"Prompt": "do work"}}},
        env=env,
        state_base=state,
    )
    assert blk["decision"] == "deny"
    ok = handle_agy_hook(
        "PreToolUse",
        {"conversationId": "root", "toolCall": {"id": "tc2", "name": "invoke_subagent", "args": {"Prompt": "Memory-Profile: all-lazy\ndo work"}}},
        env=env,
        state_base=state,
    )
    assert ok["decision"] == "allow"

    # Two sibling conversations share launch but load DIFFERENT on-demand entries (P1-9 & P1-4!)
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "sib-1", "rootConversationId": "sib-1", "transcript_text": ""}, env=env, state_base=state)
    r2 = handle_agy_hook("PreInvocation", {"conversationId": "sib-2", "rootConversationId": "sib-2", "transcript_text": ""}, env=env, state_base=state)
    assert "injectSteps" in r1 and "injectSteps" in r2

    from mem.drivers.agy import _load_conv_state
    gen1 = _load_conv_state("sib-1", state)["generation_id"]
    gen2 = _load_conv_state("sib-2", state)["generation_id"]
    got_a = execute_get(queries=["When A"], repo_root=repo, conversation_id="sib-1", generation_id=gen1, state_base=state)
    got_b = execute_get(queries=["When B"], repo_root=repo, conversation_id="sib-2", generation_id=gen2, state_base=state)
    handle_agy_hook(
        "PostToolUse",
        {"conversationId": "sib-1", "toolCall": {"name": "run_command", "args": {"CommandLine": "mem get 'When A'"}}, "result": got_a["text"]},
        env=env,
        state_base=state,
    )
    handle_agy_hook(
        "PostToolUse",
        {"conversationId": "sib-2", "toolCall": {"name": "run_command", "args": {"CommandLine": "mem get 'When B'"}}, "result": got_b["text"]},
        env=env,
        state_base=state,
    )
    # Delayed/mismatched generation receipt MUST be ignored!
    got_stale_gen = execute_get(queries=["When B"], repo_root=repo, conversation_id="sib-1", generation_id="stale0000000", state_base=state)
    handle_agy_hook(
        "PostToolUse",
        {"conversationId": "sib-1", "toolCall": {"name": "run_command", "args": {"CommandLine": "mem get 'When B'"}}, "result": got_stale_gen["text"]},
        env=env,
        state_base=state,
    )

    # Simulate compaction on sib-1 -> MUST reload ONLY BODY_A, NEVER BODY_B!
    re1 = handle_agy_hook("PreInvocation", {"conversationId": "sib-1", "rootConversationId": "sib-1", "transcript_text": "compacted"}, env=env, state_base=state)
    re1_txt = re1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "BODY_A" in re1_txt
    assert "BODY_B" not in re1_txt


def test_atomic_promote_evidence_gate_and_rollback(tmp_path: Path) -> None:
    state = tmp_path / "state"
    dst = _make_store(tmp_path / "xpu", "xpu-arch", entries=[], profiles=[{"id": "arch", "title": "Arch", "scopes": ["**"]}])
    src = _make_store(
        tmp_path / "cb",
        "cannbench",
        entries=[
            {"scope": "draft", "slug": "unbacked", "title": "Unbacked", "authority": "reference", "when": "When U", "body": "Just a guess."},
            {"scope": "draft", "slug": "backed", "title": "Backed", "authority": "reference", "when": "When B", "body": "- **Provenance**: `silicon-verified` on 950DT: 503 B/cyc."},
        ],
        profiles=[],
    )

    # Blocked without evidence/provenance
    with pytest.raises(ValidationError, match="Evidence gate"):
        promote_entry(src_root=src, dst_root=dst, entry_key="cannbench://draft/unbacked", dst_scope="dav3510/hw", state_base=state)

    # Succeeds with provenance and removes source ONLY after destination publish succeeds
    res = promote_entry(
        src_root=src,
        dst_root=dst,
        entry_key="cannbench://draft/backed",
        dst_scope="dav3510/hw",
        dst_profile="arch",
        dst_binding="preload",
        remove_source=True,
        state_base=state,
    )
    assert res["ok"] is True
    assert res["source_removed"] is True
    assert not (src / ".memory" / "entries" / "draft" / "backed.md").exists()
    assert (dst / ".memory" / "entries" / "dav3510" / "hw" / "backed.md").is_file()


def test_migrate_real_xpu_v3_and_refuse_symlink_target(tmp_path: Path) -> None:
    real_xpu = Path("/home/songjx/workspace/xpu-arch-factory")
    if not (real_xpu / ".memory" / "records").is_dir():
        pytest.skip("Real xpu-arch-factory v3 bank not present")

    # 1. Must refuse symlink destination .memory (P0-3)
    sym_dst = tmp_path / "sym_dst"
    sym_dst.mkdir()
    os.symlink(real_xpu / ".memory", sym_dst / ".memory")
    with pytest.raises(MigrationError, match="symlink"):
        migrate_v3_to_v4(real_xpu, sym_dst)

    # 2. Full lossless deterministic migration of real 38+1 bank
    dst = tmp_path / "migrated_xpu"
    bak = tmp_path / "local_backup"
    res = migrate_v3_to_v4(real_xpu, dst, store_id="xpu-arch", backup_local_dir=bak)
    assert res["ok"] is True
    assert res["records_shared"] == 38
    assert res["records_local"] == 1
    assert res["profiles"]["arch-explore"] == {"shared_eager": 21, "shared_lazy": 17, "local_eager": 1, "local_lazy": 0}
    assert res["profiles"]["op-dev-ascendc"] == {"shared_eager": 15, "shared_lazy": 23, "local_eager": 1, "local_lazy": 0}
    assert res["profiles"]["op-dev-cannbot-dsl"] == {"shared_eager": 12, "shared_lazy": 26, "local_eager": 1, "local_lazy": 0}
    assert (bak / "records" / "policy" / "local" / "host-a5-slurm-and-cann-env.md").is_file()
    assert (dst / ".memory" / "entries.local" / "local" / "host" / "host-a5-slurm-and-cann-env.md").is_file()
