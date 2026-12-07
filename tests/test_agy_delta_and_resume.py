"""Tests for live Delta injection (mainline + readonly), self-author skip, /resume preservation, and frozen pinning."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mem.drivers.agy import handle_agy_hook
from mem.engine.sync import publish_bindings
from mem.store.loader import active_frozen_manifest
from mem.store.publish import publish_store_snapshots
from mem.store.runtime import snapshots_dir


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
    (mem / "entries" / "hw" / "dropme.md").write_text(
        '+++\ntitle = "Old Trap"\nauthority = "playbook"\nwhen = "When old trap applies"\n+++\n\nOLD_TRAP_BODY\n',
        encoding="utf-8",
    )
    (mem / "profiles" / "op-dev.toml").write_text(
        'schema = 4\nid = "op-dev"\ntitle = "Op Dev"\nscopes = ["**"]\n',
        encoding="utf-8",
    )
    publish_bindings(
        root,
        profile="op-dev",
        bind_args=[f"{store_id}://hw/base=preload", f"{store_id}://hw/dropme=preload"],
        state_base=state,
    )
    return root


def test_live_delta_for_mainline_and_readonly_plus_compaction_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("MEM_CONVERSATION_ID", raising=False)
    repo = _setup_store(tmp_path / "repo", "demo", state)

    for mode, conv_id in (("mainline", "conv-main"), ("readonly", "conv-ro")):
        env = {
            "MEM_AGY_HOOKS": "1",
            "MEM_WORKSPACE": str(repo),
            "MEM_PROFILE": "op-dev",
            "MEM_MODE": mode,
            "MEM_LAUNCH_NONCE": f"n1-{mode}",
        }
        r1 = handle_agy_hook("PreInvocation", {"conversationId": conv_id, "transcript_text": ""}, env=env, state_base=state)
        msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "BASE_STATIC_SENTINEL" in msg1
        assert "OLD_TRAP_BODY" in msg1

        # Same turn / unchanged snapshot -> 0 bytes!
        assert handle_agy_hook("PreInvocation", {"conversationId": conv_id, "transcript_text": msg1}, env=env, state_base=state) == {}

    # Another conversation (conv-author) adds a new preload entry, adds a new on-demand entry, and deletes dropme.md
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-author")
    (repo / ".memory" / "entries" / "hw" / "new_trap.md").write_text(
        '+++\ntitle = "New Silicon Trap"\nauthority = "reference"\nwhen = "When tuning L2"\n+++\n\nNEW_TRAP_SENTINEL\n',
        encoding="utf-8",
    )
    (repo / ".memory" / "entries" / "hw" / "lazy_note.md").write_text(
        '+++\ntitle = "Lazy Note"\nauthority = "playbook"\nwhen = "When reading lazy note"\n+++\n\nLAZY_BODY\n',
        encoding="utf-8",
    )
    (repo / ".memory" / "entries" / "hw" / "dropme.md").unlink()
    publish_bindings(
        repo,
        profile="op-dev",
        bind_args=["demo://hw/new_trap=preload", "demo://hw/lazy_note=on-demand"],
        state_base=state,
    )

    # BOTH mainline AND readonly sessions receive ONLY the compact Delta (NO unchanged BASE_STATIC_SENTINEL!)
    for mode, conv_id in (("mainline", "conv-main"), ("readonly", "conv-ro")):
        env = {
            "MEM_AGY_HOOKS": "1",
            "MEM_WORKSPACE": str(repo),
            "MEM_PROFILE": "op-dev",
            "MEM_MODE": mode,
            "MEM_LAUNCH_NONCE": f"n1-{mode}",
        }
        # Need previous header in transcript to show not compacted
        r_init = handle_agy_hook("PreInvocation", {"conversationId": f"probe-{mode}", "transcript_text": ""}, env=env, state_base=state)
        del r_init
        # Read saved injection_id to simulate uncompacted transcript
        cfile = next(
            p for p in (state / "agy_conversations").glob("*.json")
            if json.loads(p.read_text()).get("conversation_id") == conv_id
        )
        old_inj = json.loads(cfile.read_text())["injection_id"]
        transcript = f"# Workspace memory - profile `op-dev` (injection {old_inj})\n"

        r2 = handle_agy_hook("PreInvocation", {"conversationId": conv_id, "transcript_text": transcript}, env=env, state_base=state)
        delta = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "# Workspace memory delta - profile `op-dev`" in delta
        assert "NEW_TRAP_SENTINEL" in delta
        assert "When reading lazy note" in delta
        assert "Old Trap" in delta
        assert "BASE_STATIC_SENTINEL" not in delta

        # Next turn with delta in transcript -> 0 bytes (delta header recognized, no false compaction!)
        r3 = handle_agy_hook("PreInvocation", {"conversationId": conv_id, "transcript_text": transcript + "\n" + delta}, env=env, state_base=state)
        assert r3 == {}

        # After /compact (transcript missing injection header) -> FULL re-injection of LATEST snapshot!
        r4 = handle_agy_hook("PreInvocation", {"conversationId": conv_id, "transcript_text": "compacted summary"}, env=env, state_base=state)
        full = r4["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "# Workspace memory - profile `op-dev`" in full
        assert "BASE_STATIC_SENTINEL" in full
        assert "NEW_TRAP_SENTINEL" in full
        assert "OLD_TRAP_BODY" not in full


def test_self_authored_publish_skips_delta_but_mixed_chain_still_delivers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo = _setup_store(tmp_path / "repo", "demo", state)

    env = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev", "MEM_MODE": "mainline"}
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-self", "transcript_text": ""}, env=env, state_base=state)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]

    # conv-self publishes an entry itself -> MUST NOT inject delta back to conv-self!
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-self")
    (repo / ".memory" / "entries" / "hw" / "mine.md").write_text(
        '+++\ntitle = "Self Entry"\nauthority = "reference"\nwhen = "When self"\n+++\n\nSELF_WRITTEN_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/mine=preload"], state_base=state)
    assert handle_agy_hook("PreInvocation", {"conversationId": "conv-self", "transcript_text": msg1}, env=env, state_base=state) == {}

    # Now conv-other publishes S2, THEN conv-self publishes S3 before conv-self's next turn ->
    # mixed transition chain is NOT purely self-authored, so conv-self MUST receive Delta containing conv-other's entry!
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-other")
    (repo / ".memory" / "entries" / "hw" / "other.md").write_text(
        '+++\ntitle = "Other Entry"\nauthority = "reference"\nwhen = "When other"\n+++\n\nOTHER_WRITTEN_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/other=preload"], state_base=state)

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-self")
    (repo / ".memory" / "entries" / "hw" / "mine2.md").write_text(
        '+++\ntitle = "Self Entry 2"\nauthority = "reference"\nwhen = "When self 2"\n+++\n\nSELF2_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/mine2=preload"], state_base=state)

    r_mixed = handle_agy_hook("PreInvocation", {"conversationId": "conv-self", "transcript_text": msg1}, env=env, state_base=state)
    mixed_msg = r_mixed["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "OTHER_WRITTEN_BODY" in mixed_msg


def test_interactive_resume_preserves_workspace_profile_and_avoids_duplicate_reinjection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo_a = _setup_store(tmp_path / "repo_a", "store_a", state)
    repo_b = _setup_store(tmp_path / "repo_b", "store_b", state)

    # Original session ran in repo_b with `op-dev`
    env_orig = {
        "MEM_AGY_HOOKS": "1",
        "MEM_WORKSPACE": str(repo_b),
        "MEM_PROFILE": "op-dev",
        "MEM_LAUNCH_NONCE": "launch-1",
    }
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-res", "transcript_text": ""}, env=env_orig, state_base=state)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Store: `store_b`" in msg1

    # Later user opens `magy` interactively (picked repo_a / all-lazy, NO MEM_EXPLICIT_PROFILE) and runs `/resume conv-res`
    # -> MUST preserve `(repo_b, op-dev)` AND inject 0 bytes because snapshot is unchanged!
    env_res = {
        "MEM_AGY_HOOKS": "1",
        "MEM_WORKSPACE": str(repo_a),
        "MEM_PROFILE": "all-lazy",
        "MEM_LAUNCH_NONCE": "launch-2",
    }
    r2 = handle_agy_hook("PreInvocation", {"conversationId": "conv-res", "transcript_text": msg1}, env=env_res, state_base=state)
    assert r2 == {}

    # Now someone updates repo_b -> resumed session receives Delta from repo_b (`store_b`), NOT repo_a!
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    (repo_b / ".memory" / "entries" / "hw" / "extra.md").write_text(
        '+++\ntitle = "Extra B"\nauthority = "reference"\nwhen = "When B"\n+++\n\nEXTRA_B_SENTINEL\n',
        encoding="utf-8",
    )
    publish_bindings(repo_b, profile="op-dev", bind_args=["store_b://hw/extra=preload"], state_base=state)
    r3 = handle_agy_hook("PreInvocation", {"conversationId": "conv-res", "transcript_text": msg1}, env=env_res, state_base=state)
    delta = r3["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Store: `store_b`" in delta
    assert "EXTRA_B_SENTINEL" in delta


def test_frozen_never_injects_live_delta_and_compacts_to_pinned_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo = _setup_store(tmp_path / "repo", "demo", state)

    bundle = tmp_path / "frozen"
    r_frz = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    fm_path = json.loads(r_frz.stdout)["frozen_manifest"]
    frozen = active_frozen_manifest(fm_path)
    env = {"MEM_AGY_HOOKS": "1", "MEM_FROZEN_MANIFEST": fm_path, "MEM_PROFILE": "op-dev", "MEM_MODE": "readonly"}

    r1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-frz", "transcript_text": ""}, env=env, state_base=state, frozen_override=frozen)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "BASE_STATIC_SENTINEL" in msg1

    # Publish a new live entry -> frozen session MUST ignore it completely!
    (repo / ".memory" / "entries" / "hw" / "live_only.md").write_text(
        '+++\ntitle = "Live Only"\nauthority = "reference"\nwhen = "When live"\n+++\n\nLIVE_LEAK_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/live_only=preload"], state_base=state)

    assert handle_agy_hook("PreInvocation", {"conversationId": "conv-frz", "transcript_text": msg1}, env=env, state_base=state, frozen_override=frozen) == {}

    # Even after /compact, frozen session MUST re-inject ONLY the frozen snapshot (NEVER LIVE_LEAK_BODY)!
    r_cmp = handle_agy_hook("PreInvocation", {"conversationId": "conv-frz", "transcript_text": "compacted"}, env=env, state_base=state, frozen_override=frozen)
    cmp_msg = r_cmp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "BASE_STATIC_SENTINEL" in cmp_msg
    assert "LIVE_LEAK_BODY" not in cmp_msg


def test_gcd_old_snapshot_falls_back_to_full_reinjection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    repo = _setup_store(tmp_path / "repo", "demo", state)

    env = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev", "MEM_MODE": "mainline"}
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-gc", "transcript_text": ""}, env=env, state_base=state)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
    cfile = next(
        p for p in (state / "agy_conversations").glob("*.json")
        if json.loads(p.read_text()).get("conversation_id") == "conv-gc"
    )
    old_sha = json.loads(cfile.read_text())["snapshot_sha"]

    # Publish S2, then delete old_sha dir simulating GC!
    (repo / ".memory" / "entries" / "hw" / "later.md").write_text(
        '+++\ntitle = "Later"\nauthority = "reference"\nwhen = "When later"\n+++\n\nLATER_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/later=preload"], state_base=state)
    shutil.rmtree(snapshots_dir(state) / old_sha)

    r2 = handle_agy_hook("PreInvocation", {"conversationId": "conv-gc", "transcript_text": msg1}, env=env, state_base=state)
    full2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "# Workspace memory - profile `op-dev`" in full2
    assert "BASE_STATIC_SENTINEL" in full2
    assert "LATER_BODY" in full2


def test_delta_audit_p1_p2_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mem.core.errors import FrozenPolicyError, PublishError
    from mem.drivers.shared import execute_get
    from mem.store.publish import latest_profile_snapshot_sha
    from mem.store.runtime import checkout_dir, pins_dir

    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    repo = _setup_store(tmp_path / "repo", "demo", state)

    # 1. Surviving Delta header after base Full injection is truncated MUST trigger Full re-injection (P1!)
    env = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "op-dev", "MEM_MODE": "mainline"}
    r1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-trunc", "transcript_text": ""}, env=env, state_base=state)
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]

    (repo / ".memory" / "entries" / "hw" / "delta1.md").write_text(
        '+++\ntitle = "Delta 1"\nauthority = "reference"\nwhen = "When d1"\n+++\n\nDELTA1_BODY\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/delta1=preload"], state_base=state)
    r2 = handle_agy_hook("PreInvocation", {"conversationId": "conv-trunc", "transcript_text": msg1}, env=env, state_base=state)
    delta1 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "# Workspace memory delta" in delta1

    # Pass ONLY delta1 (base msg1 truncated away, checkpoints still 0!) -> MUST trigger Full re-injection!
    r3 = handle_agy_hook("PreInvocation", {"conversationId": "conv-trunc", "transcript_text": delta1}, env=env, state_base=state)
    full3 = r3["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "# Workspace memory - profile `op-dev`" in full3
    assert "BASE_STATIC_SENTINEL" in full3
    assert "DELTA1_BODY" in full3

    # 2. Write policy (`write_confirmation`) change emits a non-empty Delta (P1!)
    (repo / ".memory" / "config.local.toml").write_text('write_confirmation = "confirm"\n', encoding="utf-8")
    publish_store_snapshots(repo, state_base=state)
    r4 = handle_agy_hook("PreInvocation", {"conversationId": "conv-trunc", "transcript_text": full3}, env=env, state_base=state)
    wc_delta = r4["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Write policy changed" in wc_delta
    assert "`confirm`" in wc_delta

    # 3. Self-authored silent advance still allows `mem get --conversation-id` to read the NEW body! (P1!)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-trunc")
    (repo / ".memory" / "entries" / "hw" / "self_lazy.md").write_text(
        '+++\ntitle = "Self Lazy"\nauthority = "reference"\nwhen = "When self lazy"\n+++\n\nSELF_LAZY_V2\n',
        encoding="utf-8",
    )
    publish_bindings(repo, profile="op-dev", bind_args=["demo://hw/self_lazy=on-demand"], state_base=state)
    assert handle_agy_hook(
        "PreInvocation", {"conversationId": "conv-trunc", "transcript_text": full3 + "\n" + wc_delta}, env=env, state_base=state
    ) == {}
    got = execute_get(queries=["demo://hw/self_lazy"], repo_root=repo, conversation_id="conv-trunc", state_base=state)
    assert "SELF_LAZY_V2" in got["text"]
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    # 4. Frozen `/resume` of a live conversation with a forbidden profile MUST fail closed (P1!)
    bundle = tmp_path / "frozen"
    r_frz = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    fm_path = json.loads(r_frz.stdout)["frozen_manifest"]
    frozen = active_frozen_manifest(fm_path)

    # First run live `all-eager` in conv-live2frz, then try to resume under frozen manifest -> rejected immediately before any mutation!
    env_live = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "all-eager"}
    r_live = handle_agy_hook("PreInvocation", {"conversationId": "conv-live2frz", "transcript_text": ""}, env=env_live, state_base=state)
    msg_live = r_live["injectSteps"][0]["systemMessage"]["systemMessage"]
    env_frz = {"MEM_AGY_HOOKS": "1", "MEM_FROZEN_MANIFEST": fm_path, "MEM_PROFILE": "op-dev"}
    with pytest.raises(FrozenPolicyError, match="Refusing to resume"):
        handle_agy_hook("PreInvocation", {"conversationId": "conv-live2frz", "transcript_text": msg_live}, env=env_frz, state_base=state, frozen_override=frozen)
    # And a fresh frozen conversation with a forbidden profile (`all-eager`) is still rejected as forbidden!
    env_frz_bad = {"MEM_AGY_HOOKS": "1", "MEM_FROZEN_MANIFEST": fm_path, "MEM_PROFILE": "all-eager"}
    with pytest.raises(FrozenPolicyError, match="forbidden"):
        handle_agy_hook("PreInvocation", {"conversationId": "conv-frz-badprof", "transcript_text": ""}, env=env_frz_bad, state_base=state, frozen_override=frozen)

    # Even if live profile WAS allowed (`op-dev`), resuming a live conversation under frozen MUST fail closed (P1!)
    r_live_ok = handle_agy_hook("PreInvocation", {"conversationId": "conv-live2frz-ok", "transcript_text": ""}, env=env, state_base=state)
    msg_live_ok = r_live_ok["injectSteps"][0]["systemMessage"]["systemMessage"]
    with pytest.raises(FrozenPolicyError, match="Refusing to resume"):
        handle_agy_hook("PreInvocation", {"conversationId": "conv-live2frz-ok", "transcript_text": msg_live_ok}, env=env_frz, state_base=state, frozen_override=frozen)

    # 5. Explicit `--profile none` unpins conversation cleanly; deleted profile symlink is pruned on publish (P2!)
    env_none = {
        "MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "none",
        "MEM_LAUNCH_NONCE": "n-none", "MEM_EXPLICIT_PROFILE": "1",
    }
    assert handle_agy_hook("PreInvocation", {"conversationId": "conv-trunc", "transcript_text": full3}, env=env_none, state_base=state) == {}
    import hashlib as _hl
    pin_f = pins_dir(state) / f"{_hl.sha256(b'agy-conv-trunc').hexdigest()[:24]}.json"
    assert not pin_f.exists()

    (repo / ".memory" / "profiles" / "temp-prof.toml").write_text(
        'schema = 4\nid = "temp-prof"\ntitle = "Temp"\nscopes = ["hw/base"]\n', encoding="utf-8",
    )
    publish_bindings(repo, profile="temp-prof", bind_args=["demo://hw/base=preload"], state_base=state)
    prof_link = checkout_dir(repo, state) / "profiles" / "temp-prof"
    assert prof_link.is_symlink()
    (repo / ".memory" / "profiles" / "temp-prof.toml").unlink()
    (repo / ".memory" / "bindings" / "temp-prof.toml").unlink()
    publish_store_snapshots(repo, state_base=state)
    assert not prof_link.exists()

    # 6. Unavailable saved conversation workspace fails loudly instead of silently switching (P1!)
    repo_gone = _setup_store(tmp_path / "repo_gone", "gone", state)
    env_gone = {"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo_gone), "MEM_PROFILE": "op-dev"}
    r_g1 = handle_agy_hook("PreInvocation", {"conversationId": "conv-gone", "transcript_text": ""}, env=env_gone, state_base=state)
    shutil.rmtree(repo_gone)
    with pytest.raises(PublishError, match="unavailable"):
        handle_agy_hook(
            "PreInvocation",
            {"conversationId": "conv-gone", "transcript_text": r_g1["injectSteps"][0]["systemMessage"]["systemMessage"]},
            env={"MEM_AGY_HOOKS": "1", "MEM_WORKSPACE": str(repo), "MEM_PROFILE": "all-lazy"},
            state_base=state,
        )

    # 7. Background task SYSTEM_MESSAGE quoting another session's memory header must NOT trigger false re-injection!
    tpath = tmp_path / "agy_transcript.jsonl"
    r_t1 = handle_agy_hook(
        "PreInvocation", {"conversationId": "conv-bg", "transcriptPath": str(tpath)}, env=env, state_base=state
    )
    bg_msg1 = r_t1["injectSteps"][0]["systemMessage"]["systemMessage"]
    tpath.write_text(
        json.dumps(
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "content": (
                    "The following is a <SYSTEM_MESSAGE>\n\n<SYSTEM_MESSAGE>\n"
                    f"The following system message was injected by a PreInvocation hook:\n{bg_msg1}\n</SYSTEM_MESSAGE>"
                ),
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "content": (
                    "The following is a <SYSTEM_MESSAGE>\n\n<SYSTEM_MESSAGE>\n"
                    "[Message] sender=task-999 content=Output: # Workspace memory delta - profile `other` (injection 112233445566)\n"
                    "</SYSTEM_MESSAGE>"
                ),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        handle_agy_hook(
            "PreInvocation", {"conversationId": "conv-bg", "transcriptPath": str(tpath)}, env=env, state_base=state
        )
        == {}
    )


def test_frozen_subagent_chosen_by_parent_gets_frozen_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MEM_STATE_DIR", str(state))
    repo = _setup_store(tmp_path / "repo", "demo", state)
    bundle = tmp_path / "frozen"
    r_frz = subprocess.run(
        [sys.executable, "-m", "mem.cli.main", "freeze", "--workspace", str(repo), "--profile", "op-dev", "--output-dir", str(bundle)],
        env=dict(os.environ, MEM_STATE_DIR=str(state), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        capture_output=True, text=True, check=True,
    )
    fm_path = json.loads(r_frz.stdout)["frozen_manifest"]
    frozen = active_frozen_manifest(fm_path)
    env = {"MEM_AGY_HOOKS": "1", "MEM_FROZEN_MANIFEST": fm_path, "MEM_PROFILE": "op-dev", "MEM_MODE": "readonly"}
    parent = "conv-frz-parent"
    child = "0f0f0f0f-1111-2222-3333-444444444444"
    handle_agy_hook("PreInvocation", {"conversationId": parent, "transcript_text": ""}, env=env, state_base=state, frozen_override=frozen)
    call = {"name": "invoke_subagent", "id": "call-1", "args": {"Prompt": "Memory-Profile: inherit\nCheck the build"}}
    assert handle_agy_hook("PreToolUse", {"conversationId": parent, "toolCall": call}, env=env, state_base=state, frozen_override=frozen) == {"decision": "allow"}
    handle_agy_hook("PostToolUse", {"conversationId": parent, "toolCall": call, "result": f"Started subagent {child}"},
                    env=env, state_base=state, frozen_override=frozen)

    # The child's first invocation is a fresh frozen conversation, not a "live or mismatched" resume.
    r = handle_agy_hook("PreInvocation", {"conversationId": child, "rootConversationId": parent, "transcript_text": ""},
                        env=env, state_base=state, frozen_override=frozen)
    assert "BASE_STATIC_SENTINEL" in r["injectSteps"][0]["systemMessage"]["systemMessage"]
