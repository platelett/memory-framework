"""Unified `mem` CLI entry point for memory-framework v4 (strict frozen boundaries & P0/P1 hardened)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from mem import API_VERSION, __version__
from mem.core.errors import FrozenPolicyError, MemError
from mem.core.search import bm25_search
from mem.drivers.agy import handle_agy_hook
from mem.drivers.claude_hooks import CLAUDE_HOOK_EVENTS, handle_claude_hook
from mem.drivers.codex_hooks import CODEX_HOOK_SPECS, handle_codex_hook, install_codex_hooks

CODEX_HOOK_EVENTS = tuple(spec.event_key for spec in CODEX_HOOK_SPECS)
from mem.drivers.shared import (
    execute_get,
    prepare_session_payload,
    render_profile_payload,
    visible_entries_for_profile,
)
from mem.engine.promote import promote_entry
from mem.engine.sync import publish_bindings
from mem.engine.validate import check_store
from mem.store.io import atomic_write_json, atomic_write_text
from mem.store.loader import (
    active_frozen_manifest,
    compute_engine_digest,
    load_store_graph,
    load_workspace_manifest,
    verify_frozen_manifest,
)
from mem.store.publish import (
    load_published_manifest,
    materialize_frozen_bundle,
)
from mem.store.runtime import (
    active_conversation_identity_from_env,
    find_conv_state_any_client,
    refresh_session_pin,
)


def _active_session_store() -> Path | None:
    """Resolve active agy/codex conversation's preserved store or launcher MEM_WORKSPACE if valid."""
    pref_client, cid = active_conversation_identity_from_env()
    if cid:
        cobj = find_conv_state_any_client(cid, preferred_client=pref_client)
        cws = cobj.get("workspace") if cobj else None
        if isinstance(cws, str) and cws.strip() and (Path(cws) / ".memory" / "memory.toml").is_file():
            return Path(cws).expanduser().resolve()
    env_ws = os.environ.get("MEM_WORKSPACE", "").strip()
    if env_ws and (Path(env_ws) / ".memory" / "memory.toml").is_file():
        return Path(env_ws).expanduser().resolve()
    return None


def _workspace_member_stores(root: Path) -> set[Path]:
    """Return resolved store roots belonging to `root`'s workspace.toml (including `root` itself if a store)."""
    out: set[Path] = set()
    root_res = root.resolve()
    if (root_res / ".memory" / "memory.toml").is_file():
        out.add(root_res)
    try:
        wdata = load_workspace_manifest(root_res)
    except (MemError, OSError, ValueError, RuntimeError):
        return out
    for rel in wdata.get("members") or []:
        try:
            m = (root_res / str(rel)).resolve()
            if (m / ".memory" / "memory.toml").is_file():
                out.add(m)
        except (OSError, ValueError, RuntimeError):
            continue
    return out


def _default_workspace(arg_ws: str | None, *, allow_workspace_toml: bool = False) -> Path:
    if arg_ws:
        return Path(arg_ws).expanduser().resolve()
    cur = Path.cwd().resolve()
    if allow_workspace_toml:
        for cand in (cur, *cur.parents):
            if (cand / "workspace.toml").is_file():
                return cand
        env_ws = os.environ.get("MEM_WORKSPACE", "").strip()
        if env_ws:
            return Path(env_ws).expanduser().resolve()
        return cur

    root_store_candidate: Path | None = None
    for cand in (cur, *cur.parents):
        if (cand / ".memory" / "memory.toml").is_file():
            # A concrete member/standalone repo (no workspace.toml) takes immediate cwd precedence.
            # When cwd sits at (or under a non-store subdir of) a multi-member workspace root that
            # also hosts a root `.memory/` store, prefer an active session's preserved/env workspace
            # ONLY when that session store is actually a member of this workspace (prevents both
            # member-to-root mis-publishing and unrelated cross-workspace hijacking).
            if not (cand / "workspace.toml").is_file():
                return cand
            root_store_candidate = cand
            break

    session_ws = _active_session_store()
    if root_store_candidate is not None:
        if session_ws is not None and session_ws in _workspace_member_stores(root_store_candidate):
            return session_ws
        return root_store_candidate
    if session_ws is not None:
        return session_ws
    env_ws = os.environ.get("MEM_WORKSPACE", "").strip()
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    return cur


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _active_frozen(args: argparse.Namespace):
    return active_frozen_manifest(
        args.frozen_manifest,
        expected_outer_sha256=getattr(args, "frozen_sha256", None),
    )


def _cmd_prepare(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    ws = None if (frozen is not None and not args.workspace) else _default_workspace(args.workspace)
    owner_pid = args.owner_pid if args.owner_pid is not None else os.getppid()
    res = prepare_session_payload(
        repo_root=ws,
        profile=args.profile,
        mode=args.mode,
        client=args.client,
        session_id=args.session_id,
        owner_pid=owner_pid,
        frozen=frozen,
    )
    if args.json:
        _print_json(res)
    else:
        print(res["instructions"])
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None and args.output:
        raise FrozenPolicyError("`mem render --output` is forbidden under --frozen-manifest (stdout only)")
    ws = None if (frozen is not None and not args.workspace) else _default_workspace(args.workspace)
    res = render_profile_payload(
        repo_root=ws,
        profile=args.profile,
        snapshot_sha=args.snapshot,
        shared_only=bool(args.shared_only or frozen is not None),
        frozen=frozen,
        require_fresh=not args.allow_stale,
    )
    if args.output:
        atomic_write_text(Path(args.output).expanduser().resolve(), res["markdown"])
    if args.json:
        _print_json(res)
    elif not args.output:
        print(res["markdown"], end="")
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    ws = None if (frozen is not None and not args.workspace) else _default_workspace(args.workspace)
    queries = list(args.queries)
    if args.stdin:
        stdin_text = sys.stdin.read().strip()
        if stdin_text:
            queries.append(stdin_text)
    if not queries:
        raise MemError("`mem get` requires at least one key, URI, legacy ID, or exact `when` condition")
    res = execute_get(
        queries=queries,
        repo_root=ws,
        profile=args.profile,
        snapshot_sha=args.snapshot,
        conversation_id=args.conversation_id,
        generation_id=args.generation_id,
        frozen=frozen,
    )
    if args.json:
        _print_json(res)
    else:
        print(res["text"], end="")
    return 0


def _cmd_find(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    ws = None if (frozen is not None and not args.workspace) else _default_workspace(args.workspace)
    manifest = load_published_manifest(
        repo_root=ws,
        snapshot_sha=args.snapshot,
        shared_only=(frozen is not None),
        frozen=frozen,
    )
    # Fail-closed visibility filter: never leaks omitted entries under frozen manifest (P0-3!)
    entries = visible_entries_for_profile(manifest, profile=args.profile, frozen=frozen)
    hits = bm25_search(entries, " ".join(args.query), limit=args.limit)
    out = {
        "api_version": API_VERSION,
        "query": " ".join(args.query),
        "hits": [
            {
                "score": round(score, 4),
                "short_key": e.short_key,
                "uri": e.uri,
                "authority": e.authority,
                "title": e.title,
                "when": e.when,
            }
            for score, e in hits
        ],
    }
    if args.json:
        _print_json(out)
    else:
        for h in out["hits"]:
            print(f"[{h['short_key']}] ({h['score']:.2f}) {h['authority']} | {h['title']}")
            print(f"  when: {h['when']}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None:
        raise FrozenPolicyError("`mem check` requires live store access and is forbidden under --frozen-manifest")
    ws = _default_workspace(args.workspace)
    rep = check_store(
        ws,
        include_local=not args.shared_only,
        validate_cites=not args.no_cites,
        require_fresh=args.require_fresh,
        frozen=None,
    )
    if args.json:
        _print_json(rep)
    else:
        status = "OK" if rep["ok"] else "STALE"
        print(
            f"[MEM CHECK] {status} store={rep['store']} entries={rep['entries_total']} "
            f"(shared={rep['entries_shared']}, local={rep['entries_local']}) stale={rep['stale_total']}"
        )
        for pid, pinfo in sorted(rep["profiles"].items()):
            print(
                f"  profile={pid}: pin={pinfo['pin']} preload={pinfo['preload']} "
                f"on_demand={pinfo['on_demand']} omit={pinfo['omit']} stale={pinfo['stale']}"
            )
    return 0 if rep["ok"] else 2


def _cmd_publish(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    ws = _default_workspace(args.workspace)
    res = publish_bindings(
        ws,
        profile=args.profile,
        bind_args=args.bind or [],
        unpin_args=args.unpin or [],
        submission_path=args.submission,
        validate_cites=not args.no_cites,
        frozen=frozen,
    )
    if args.json:
        _print_json(res)
    else:
        print(
            f"[MEM PUBLISH] store={res['store']} full={res['full_snapshot_sha'][:12]} "
            f"shared={res['shared_snapshot_sha'][:12]} fresh={res['profiles_fresh']}"
        )
    return 0


def _cmd_profiles(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    ws = None if (frozen is not None and not args.workspace) else _default_workspace(args.workspace)
    manifest = load_published_manifest(
        repo_root=ws,
        shared_only=(frozen is not None),
        frozen=frozen,
    )
    items = []
    for pid, pinfo in sorted((manifest.get("profiles") or {}).items()):
        if frozen is not None and pid not in frozen.allowed_profiles:
            continue
        items.append(
            {
                "id": pid,
                "title": str(pinfo["profile"]["title"]),
                "built_in": bool(pinfo["profile"].get("built_in", False)),
                "stale": len(pinfo.get("stale_entries") or []),
            }
        )
    out = {
        "api_version": API_VERSION,
        "workspace": str(ws) if ws else str(Path.cwd().resolve()),
        "store": manifest["store"],
        "profiles": items,
    }
    if args.json:
        _print_json(out)
    else:
        for it in items:
            print(f"{it['id']}\t{it['title']}")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None:
        # Under frozen manifest, serve STRICTLY from verified frozen snapshot (never reopen live repos! P0-3)
        manifest = load_published_manifest(frozen=frozen)
        entries = [
            e.to_export_dict()
            for e in visible_entries_for_profile(manifest, profile=args.profile, frozen=frozen)
        ]
        payload = {
            "api_version": API_VERSION,
            "store": manifest["store"],
            "stores": manifest.get("stores") or [manifest["store"]],
            "snapshot_sha": frozen.snapshot_sha,
            "profile": args.profile or frozen.profile,
            "count": len(entries),
            "entries": entries,
        }
        _print_json(payload)
        return 0

    ws = _default_workspace(args.workspace)
    graph = load_store_graph(
        ws,
        include_local=bool(args.include_local),
        validate_cites=False,
        frozen=None,
    )
    entries = [e.to_export_dict() for e in sorted(graph.effective_entries.values(), key=lambda x: x.uri)]
    payload = {
        "api_version": API_VERSION,
        "store": graph.primary.config.store,
        "stores": graph.topo_order,
        "count": len(entries),
        "entries": entries,
    }
    _print_json(payload)
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    res = promote_entry(
        src_root=args.src,
        dst_root=args.dst,
        entry_key=args.entry,
        dst_scope=args.dst_scope,
        dst_slug=args.dst_slug,
        dst_profile=args.dst_profile,
        dst_binding=args.dst_binding,
        evidence_path=args.evidence,
        remove_source=args.remove_source,
        frozen=frozen,
    )
    _print_json(res)
    return 0


def _cmd_freeze(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None:
        raise FrozenPolicyError("`mem freeze` is forbidden under an existing --frozen-manifest")
    ws = _default_workspace(args.workspace)
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_sha, snap_dir = materialize_frozen_bundle(
        ws,
        bundle_dir=out_dir / "snapshots",
        profile=args.profile,
        validate_cites=not args.no_cites,
    )
    graph = load_store_graph(
        ws,
        include_local=False,
        allow_ambient_remaps=False,
        validate_cites=not args.no_cites,
    )
    allowed_stores = {
        sid: {"root": str(st.root), "store": sid}
        for sid, st in sorted(graph.stores.items())
    }
    # Authorize ONLY the selected profile + `none` (never auto-authorize `all-lazy`! P0-3)
    allowed_profiles = sorted({args.profile, "none"})
    engine_digest = compute_engine_digest()
    manifest: dict[str, Any] = {
        "schema": 4,
        "profile": args.profile,
        "snapshot_sha": snap_sha,
        "snapshot_dir": str(snap_dir),
        "allowed_stores": allowed_stores,
        "allowed_profiles": allowed_profiles,
        "writable": False,
        "allow_imports_override": False,
        "allow_remote_fetch": False,
        "allow_local_overlay": False,
        "engine_digest": engine_digest,
    }
    manifest["manifest_sha256"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True).encode("utf-8")
    ).hexdigest()
    manifest_path = out_dir / "frozen_manifest.json"
    atomic_write_json(manifest_path, manifest, mode=0o444)
    res = {
        "ok": True,
        "frozen_manifest": str(manifest_path),
        "snapshot_sha": snap_sha,
        "snapshot_dir": str(snap_dir),
        "engine_digest": engine_digest,
    }
    _print_json(res)
    return 0


def _cmd_workspace_status(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None:
        raise FrozenPolicyError("`mem workspace status` is forbidden under --frozen-manifest")
    root = _default_workspace(args.workspace, allow_workspace_toml=True)
    wdata = load_workspace_manifest(root)
    members_report: list[dict[str, Any]] = []
    seen_roots: set[Path] = set()
    root_res = root.resolve()
    if (root_res / ".memory" / "memory.toml").is_file():
        rep = check_store(root_res, include_local=True, validate_cites=False)
        members_report.append(rep)
        seen_roots.add(root_res)
    for rel in wdata["members"]:
        mroot = (root / rel).resolve()
        if mroot in seen_roots:
            continue
        rep = check_store(mroot, include_local=True, validate_cites=False)
        members_report.append(rep)
        seen_roots.add(mroot)
    out = {
        "api_version": API_VERSION,
        "workspace": wdata.get("workspace") or root.name,
        "leader": wdata.get("leader") or "workspace-leader",
        "members": members_report,
    }
    if args.json:
        _print_json(out)
    else:
        cwd = Path.cwd().resolve()
        print(f"[WORKSPACE] {out['workspace']} (leader={out['leader']})")
        for m in members_report:
            try:
                rel_p = os.path.relpath(str(m["repo_root"]), str(cwd))
                disp_p = rel_p if not rel_p.startswith(f"..{os.sep}..{os.sep}..") else str(m["repo_root"])
            except ValueError:
                disp_p = str(m["repo_root"])
            print(
                f"  - {m['store']} ({disp_p}): entries={m['entries_total']} "
                f"stale={m['stale_total']} dag={m['stores_in_dag']}"
            )
    return 0


def _cmd_verify_frozen(args: argparse.Namespace) -> int:
    fm = verify_frozen_manifest(
        args.manifest,
        expected_outer_sha256=args.expected_sha256 or None,
        verify_engine=True,
    )
    out = {
        "ok": True,
        "api_version": API_VERSION,
        "manifest": str(fm.path),
        "outer_file_sha256": fm.outer_file_sha256,
        "manifest_sha256": fm.manifest_sha256,
        "snapshot_sha": fm.snapshot_sha,
        "engine_digest": fm.engine_digest,
        "profile": fm.profile,
        "allowed_profiles": sorted(fm.allowed_profiles),
    }
    if args.json:
        _print_json(out)
    else:
        print(f"[MEM VERIFY-FROZEN] OK profile={fm.profile} snapshot={fm.snapshot_sha[:12]} engine={fm.engine_digest[:12]}")
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    ok = refresh_session_pin(args.session_id)
    if args.json:
        _print_json({"ok": ok, "session_id": args.session_id})
    return 0 if ok else 2


def _cmd_hook(args: argparse.Namespace) -> int:
    if args.client == "agy":
        if args.event not in ("PreInvocation", "PreToolUse", "PostToolUse"):
            raise MemError(f"Unsupported agy hook event: {args.event}")
        frozen = _active_frozen(args)
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        resp = handle_agy_hook(args.event, payload, frozen_override=frozen)
        print(json.dumps(resp, ensure_ascii=False))
        return 0
    if args.client in ("codex", "claude"):
        events = CODEX_HOOK_EVENTS if args.client == "codex" else CLAUDE_HOOK_EVENTS
        if args.event not in events:
            raise MemError(f"Unsupported {args.client} hook event: {args.event}")
        handler = handle_codex_hook if args.client == "codex" else handle_claude_hook
        # P0-1: Codex 0.172 ONLY blocks UserPromptSubmit on exit code 2 + non-empty stderr (exit 3 fails open!).
        # Claude Code treats exit 2 the same way (block the prompt / the tool call, show stderr).
        # Translate frozen-verification, policy, and required-state errors into exit 2 + stderr at the CLI boundary.
        hooks_active = os.environ.get(f"MEM_{args.client.upper()}_HOOKS") == "1"
        frozen_env = bool(os.environ.get("MEM_FROZEN_MANIFEST") or args.frozen_manifest)
        try:
            frozen = _active_frozen(args)
            raw = sys.stdin.read().strip()
            payload = json.loads(raw) if raw else {}
            resp = handler(args.event, payload, frozen_override=frozen)
            print(json.dumps(resp, ensure_ascii=False))
            return 0
        except Exception as exc:
            if (hooks_active or frozen_env) and args.event in ("UserPromptSubmit", "SessionStart", "PreToolUse", "SubagentStart"):
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            raise
    raise MemError(f"Unsupported hook client: {args.client}")


def _cmd_install_hooks(args: argparse.Namespace) -> int:
    frozen = _active_frozen(args)
    if frozen is not None:
        raise FrozenPolicyError("`mem install-hooks` is forbidden under --frozen-manifest")
    if args.client == "codex":
        codex_home = Path(args.codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()
        codex_bin = args.codex_bin or os.environ.get("MEM_CODEX_BIN", "codex")
        res = install_codex_hooks(codex_home, codex_bin=codex_bin)
        if args.json:
            _print_json(res)
        else:
            print(
                f"[MEM INSTALL-HOOKS] codex home={res['codex_home']} hooks={len(res['trusted'])} trusted"
            )
        return 0
    raise MemError(f"Unsupported install-hooks client: {args.client}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mem", description="memory-framework v4 CLI")
    p.add_argument("--version", action="version", version=f"mem {__version__} (api v{API_VERSION})")
    p.add_argument("--frozen-manifest", default=None, help="Path to grader-owned frozen_manifest.json")
    p.add_argument("--frozen-sha256", default=None, help="Expected outer SHA-256 of frozen_manifest.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Prepare a client session (versioned --json API)")
    p_prep.add_argument("--workspace", default=None)
    p_prep.add_argument("--profile", required=True)
    p_prep.add_argument("--mode", default="mainline", choices=["mainline", "readonly"])
    p_prep.add_argument("--client", default="codex", choices=["codex", "claude", "agy"])
    p_prep.add_argument("--session-id", default=None)
    p_prep.add_argument("--owner-pid", type=int, default=None)
    p_prep.add_argument("--json", action="store_true")
    p_prep.set_defaults(func=_cmd_prepare)

    p_ren = sub.add_parser("render", help="Render a profile view from published snapshot")
    p_ren.add_argument("--workspace", default=None)
    p_ren.add_argument("--profile", required=True)
    p_ren.add_argument("--snapshot", default=None)
    p_ren.add_argument("--shared-only", action="store_true")
    p_ren.add_argument("--allow-stale", action="store_true")
    p_ren.add_argument("--output", default=None)
    p_ren.add_argument("--json", action="store_true")
    p_ren.set_defaults(func=_cmd_render)

    p_get = sub.add_parser("get", help="Load full entries by 12-hex key, URI, legacy ID, or exact `when`")
    p_get.add_argument("queries", nargs="*")
    p_get.add_argument("--workspace", default=None)
    p_get.add_argument("--profile", default=None)
    p_get.add_argument("--snapshot", default=None)
    p_get.add_argument("--conversation-id", default=None)
    p_get.add_argument("--generation-id", default=None)
    p_get.add_argument("--stdin", action="store_true")
    p_get.add_argument("--json", action="store_true")
    p_get.set_defaults(func=_cmd_get)

    p_find = sub.add_parser("find", help="BM25 search across entries in active snapshot")
    p_find.add_argument("query", nargs="+")
    p_find.add_argument("--workspace", default=None)
    p_find.add_argument("--profile", default=None)
    p_find.add_argument("--snapshot", default=None)
    p_find.add_argument("--limit", type=int, default=8)
    p_find.add_argument("--json", action="store_true")
    p_find.set_defaults(func=_cmd_find)

    p_chk = sub.add_parser("check", help="Validate store schema, DAG, cites, short keys, and freshness")
    p_chk.add_argument("--workspace", default=None)
    p_chk.add_argument("--shared-only", action="store_true")
    p_chk.add_argument("--no-cites", action="store_true")
    p_chk.add_argument("--require-fresh", action="store_true")
    p_chk.add_argument("--json", action="store_true")
    p_chk.set_defaults(func=_cmd_check)

    p_pub = sub.add_parser("publish", help="Submit author bindings (Option A strict digest) and publish snapshot")
    p_pub.add_argument("--workspace", default=None)
    p_pub.add_argument("--profile", default=None)
    p_pub.add_argument("--bind", action="append", default=[], help="<uri_or_key>=<pin|preload|on-demand|omit|unpinned>")
    p_pub.add_argument("--unpin", action="append", default=[], help="Explicitly mask/unpin <uri_or_key>")
    p_pub.add_argument("--submission", default=None, help="JSON file with {profile, bindings}")
    p_pub.add_argument("--no-cites", action="store_true")
    p_pub.add_argument("--json", action="store_true")
    p_pub.set_defaults(func=_cmd_publish)

    p_prof = sub.add_parser("profiles", help="List available profiles (versioned --json API)")
    p_prof.add_argument("--workspace", default=None)
    p_prof.add_argument("--json", action="store_true")
    p_prof.set_defaults(func=_cmd_profiles)

    p_exp = sub.add_parser("export", help="Structured JSON export for archdb and tooling")
    p_exp.add_argument("--workspace", default=None)
    p_exp.add_argument("--profile", default=None)
    p_exp.add_argument("--include-local", action="store_true")
    p_exp.set_defaults(func=_cmd_export)

    p_pro = sub.add_parser("promote", help="Atomic cross-repo entry promotion with evidence gate")
    p_pro.add_argument("--from", dest="src", required=True)
    p_pro.add_argument("--to", dest="dst", required=True)
    p_pro.add_argument("--entry", required=True)
    p_pro.add_argument("--dst-scope", required=True)
    p_pro.add_argument("--dst-slug", default=None)
    p_pro.add_argument("--dst-profile", default=None)
    p_pro.add_argument("--dst-binding", default="on-demand")
    p_pro.add_argument("--evidence", default=None)
    p_pro.add_argument("--remove-source", action="store_true")
    p_pro.set_defaults(func=_cmd_promote)

    p_frz = sub.add_parser("freeze", help="Materialize grader-owned frozen_manifest.json + minimal snapshot bundle")
    p_frz.add_argument("--workspace", default=None)
    p_frz.add_argument("--profile", required=True)
    p_frz.add_argument("--output-dir", required=True)
    p_frz.add_argument("--no-cites", action="store_true")
    p_frz.set_defaults(func=_cmd_freeze)

    p_ws = sub.add_parser("workspace", help="Explicit workspace.toml commands")
    ws_sub = p_ws.add_subparsers(dest="ws_cmd", required=True)
    p_ws_st = ws_sub.add_parser("status", help="Inspect explicit workspace members")
    p_ws_st.add_argument("--workspace", default=None)
    p_ws_st.add_argument("--json", action="store_true")
    p_ws_st.set_defaults(func=_cmd_workspace_status)

    p_vf = sub.add_parser("verify-frozen", help="Cryptographically verify frozen_manifest.json + inner snapshot + engine")
    p_vf.add_argument("manifest", help="Path to frozen_manifest.json")
    p_vf.add_argument("--expected-sha256", default=None)
    p_vf.add_argument("--json", action="store_true")
    p_vf.set_defaults(func=_cmd_verify_frozen)

    p_hb = sub.add_parser("heartbeat", help="Renew live session pin heartbeat (for remote NFS clients)")
    p_hb.add_argument("--session-id", required=True)
    p_hb.add_argument("--json", action="store_true")
    p_hb.set_defaults(func=_cmd_heartbeat)

    p_hk = sub.add_parser(
        "hook", help="Client hook runner (gated by MEM_AGY_HOOKS=1 / MEM_CODEX_HOOKS=1 / MEM_CLAUDE_HOOKS=1)"
    )
    p_hk.add_argument("client", choices=["agy", "codex", "claude"])
    p_hk.add_argument(
        "event",
        choices=[
            "PreInvocation",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "UserPromptSubmit",
            "SessionStart",
            "PostCompact",
            "SubagentStart",
        ],
    )
    p_hk.set_defaults(func=_cmd_hook)

    p_ih = sub.add_parser("install-hooks", help="Install and trust native client hooks (e.g. Codex hooks.json)")
    p_ih.add_argument("client", choices=["codex"])
    p_ih.add_argument("--codex-home", default=None, help="Target CODEX_HOME directory (default: $CODEX_HOME or ~/.codex)")
    p_ih.add_argument("--codex-bin", default=None, help="Codex CLI binary path (default: codex)")
    p_ih.add_argument("--json", action="store_true")
    p_ih.set_defaults(func=_cmd_install_hooks)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MemError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
