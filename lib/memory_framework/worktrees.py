"""Isolated Git-backed practice worktrees for concurrent memory evolution and agent distillation."""
from __future__ import annotations

import difflib
import fcntl
import json
import os
import shutil
import subprocess
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .annotations import coverage_issues, load_annotation_snapshot
from .config import WRITE_CONFIRMATION_MODES, resolve_write_confirmation, set_write_confirmation
from .errors import ValidationError
from .modes import MEMORY_MAIN_WORKSPACE_ENV, validate_worktree_id
from .parsing import load_categories, load_records, load_task_types
from .workspace import Workspace, atomic_write_json, discover_workspace


WORKTREE_BRANCH_PREFIX = "mem/practice-"
WORKTREE_META_FILENAME = "worktree-meta.json"


def generate_worktree_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"p-{stamp}-{uuid.uuid4().hex[:6]}"


def resolve_main_workspace(explicit: Path | str | None = None, *, framework_root: Path | None = None) -> Workspace:
    """Resolve the parent/mainline workspace even when invoked inside a practice worktree session."""
    if explicit is not None:
        ws = Workspace(discover_workspace(explicit), framework_root=framework_root)
    elif os.environ.get(MEMORY_MAIN_WORKSPACE_ENV):
        ws = Workspace(discover_workspace(os.environ[MEMORY_MAIN_WORKSPACE_ENV]), framework_root=framework_root)
    else:
        ws = Workspace(discover_workspace(None), framework_root=framework_root)
    _assert_not_practice_worktree(ws)
    return ws


def _assert_not_practice_worktree(workspace: Workspace) -> None:
    meta_path = workspace.state_dir / WORKTREE_META_FILENAME
    parts = workspace.root.parts
    if meta_path.exists() or (".memory" in parts and "worktrees" in parts):
        raise ValidationError(
            f"refusing nested practice worktree operation inside {workspace.root}; "
            "pass --workspace <mainline-root> or unset MEMORY_WORKSPACE"
        )


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ValidationError(f"cannot execute git in {cwd}: {exc}") from exc
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ValidationError(f"git {' '.join(args)} failed in {cwd}: {detail}")
    return completed


def _ensure_git_head(workspace: Workspace) -> str:
    top = _git(workspace.root, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0:
        raise ValidationError(
            f"practice worktrees require a Git-backed workspace with at least one commit: {workspace.root}"
        )
    if Path(top.stdout.strip()).resolve() != workspace.root.resolve():
        raise ValidationError(
            f"practice worktrees require workspace root ({workspace.root}) to match Git toplevel "
            f"({Path(top.stdout.strip()).resolve()})"
        )
    head = _git(workspace.root, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode != 0:
        raise ValidationError(
            f"practice worktrees require at least one Git commit in {workspace.root}"
        )
    return head.stdout.strip()


@contextmanager
def _worktrees_lock(main_workspace: Workspace) -> Iterator[None]:
    main_workspace.ensure_private_runtime_directory(main_workspace.state_dir)
    lock_path = main_workspace.state_dir / "worktrees.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        os.chmod(lock_path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _ensure_worktree_git_excludes(wt_workspace: Workspace) -> None:
    res = _git(wt_workspace.root, "rev-parse", "--git-path", "info/exclude", check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return
    exclude_path = Path(res.stdout.strip())
    if not exclude_path.is_absolute():
        exclude_path = (wt_workspace.root / exclude_path).resolve()
    required_patterns = (
        "/.memory/records/policy/local/",
        "/.memory/annotations/matrix.local.json",
        "/.memory/config.local.json",
        "/.memory/generated/",
        "/.memory/state/",
        "/.memory/clients/",
    )
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    existing_lines = set(existing.splitlines())
    missing = [pat for pat in required_patterns if pat not in existing_lines]
    if missing:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = existing if (not existing or existing.endswith("\n")) else (existing + "\n")
        exclude_path.write_text(prefix + "\n".join(missing) + "\n", encoding="utf-8")


def _seed_local_policy_and_annotations(main_workspace: Workspace, wt_workspace: Workspace) -> None:
    _ensure_worktree_git_excludes(wt_workspace)
    src_local_policy = main_workspace.records_dir / "policy" / "local"
    dst_local_policy = wt_workspace.records_dir / "policy" / "local"
    copied_any_local = False
    if src_local_policy.is_dir():
        dst_local_policy.mkdir(parents=True, exist_ok=True, mode=0o700)
        for item in sorted(src_local_policy.glob("*.md")):
            if item.is_file() and not item.is_symlink():
                target = dst_local_policy / item.name
                if not target.exists():
                    shutil.copyfile(item, target)
                    os.chmod(target, 0o600)
                    copied_any_local = True
    src_local_matrix = main_workspace.matrix_path("local")
    dst_local_matrix = wt_workspace.matrix_path("local")
    if src_local_matrix.is_file() and not src_local_matrix.is_symlink():
        if not dst_local_matrix.exists() or copied_any_local:
            dst_local_matrix.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(src_local_matrix, dst_local_matrix)
            os.chmod(dst_local_matrix, 0o600)


def ensure_practice_worktree(
    main_workspace: Workspace,
    worktree_id: str | None = None,
    *,
    write_confirmation: str = "confirm-structural",
) -> tuple[Workspace, dict[str, object]]:
    """Create or attach an isolated practice worktree under `<main_workspace>/.memory/state/worktrees/<id>`."""
    _assert_not_practice_worktree(main_workspace)
    main_workspace.assert_mutable("create or attach a practice worktree")
    if write_confirmation not in WRITE_CONFIRMATION_MODES:
        raise ValidationError(f"unsupported write_confirmation mode: {write_confirmation}")

    wt_id = validate_worktree_id(worktree_id) if worktree_id else generate_worktree_id()
    branch = f"{WORKTREE_BRANCH_PREFIX}{wt_id}"
    base_head = _ensure_git_head(main_workspace)

    with _worktrees_lock(main_workspace):
        worktrees_dir = main_workspace.state_dir / "worktrees"
        main_workspace.ensure_private_runtime_directory(worktrees_dir)
        wt_path = worktrees_dir / wt_id
        created = False

        if os.path.lexists(wt_path):
            if wt_path.is_symlink() or not wt_path.is_dir():
                raise ValidationError(f"practice worktree path is not a directory: {wt_path}")
            if not (wt_path / ".git").exists() or not (wt_path / ".memory" / "protocol.json").is_file():
                raise ValidationError(f"existing path is not a valid memory git worktree: {wt_path}")
            wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
            _seed_local_policy_and_annotations(main_workspace, wt_workspace)
            if not wt_workspace.config_path("local").exists():
                set_write_confirmation(wt_workspace, write_confirmation, sharing="local")
        else:
            ref_check = _git(
                main_workspace.root,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
                check=False,
            )
            if ref_check.returncode == 0:
                _git(main_workspace.root, "worktree", "add", str(wt_path), branch)
            else:
                _git(main_workspace.root, "worktree", "add", "-b", branch, str(wt_path), base_head)
            os.chmod(wt_path, 0o700)
            wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
            _seed_local_policy_and_annotations(main_workspace, wt_workspace)
            set_write_confirmation(wt_workspace, write_confirmation, sharing="local")
            created = True

        meta_path = wt_workspace.state_dir / WORKTREE_META_FILENAME
        wt_workspace.ensure_private_runtime_directory(wt_workspace.state_dir)
        existing_meta: dict[str, object] = {}
        if meta_path.is_file():
            try:
                existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_meta = {}
        head_sha = _git(wt_workspace.root, "rev-parse", "HEAD").stdout.strip()
        meta = {
            "version": 1,
            "id": wt_id,
            "path": str(wt_workspace.root),
            "branch": branch,
            "main_workspace": str(main_workspace.root),
            "base_commit": str(existing_meta.get("base_commit") or base_head),
            "head_commit": head_sha,
            "created_at": str(
                existing_meta.get("created_at")
                or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            ),
            "write_confirmation": str(
                resolve_write_confirmation(wt_workspace, include_local=True)["write_confirmation"]
            ),
            "created": created,
        }
        atomic_write_json(meta_path, {k: v for k, v in meta.items() if k != "created"}, mode=0o600)
        return wt_workspace, meta


def _shared_records_map(workspace: Workspace) -> tuple[dict[str, object], list[str]]:
    errors: list[str] = []
    try:
        loaded = load_records(workspace.records_dir)
    except ValidationError as exc:
        return {}, [str(exc)]
    shared = {rid: rec for rid, rec in loaded.items() if rec.sharing == "shared"}
    return shared, errors


def _compare_worktree_to_mainline(main_workspace: Workspace, wt_workspace: Workspace) -> dict[str, object]:
    main_records, main_errors = _shared_records_map(main_workspace)
    wt_records, wt_errors = _shared_records_map(wt_workspace)

    added_ids = sorted(set(wt_records) - set(main_records))
    deleted_ids = sorted(set(main_records) - set(wt_records))
    modified_ids = sorted(
        rid
        for rid in (set(wt_records) & set(main_records))
        if wt_records[rid].content_hash != main_records[rid].content_hash
    )

    # Check structural deltas (categories, task-types, tools)
    main_cats = set(load_categories(main_workspace.categories_dir))
    wt_cats = set(load_categories(wt_workspace.categories_dir))
    main_tasks = {k: v.content_hash for k, v in load_task_types(main_workspace.tasks_dir).items()}
    wt_tasks = {k: v.content_hash for k, v in load_task_types(wt_workspace.tasks_dir).items()}
    main_tools = {
        p.relative_to(main_workspace.tools_dir).as_posix(): p.read_bytes()
        for p in sorted(main_workspace.tools_dir.rglob("*"))
        if p.is_file()
    } if main_workspace.tools_dir.exists() else {}
    wt_tools = {
        p.relative_to(wt_workspace.tools_dir).as_posix(): p.read_bytes()
        for p in sorted(wt_workspace.tools_dir.rglob("*"))
        if p.is_file()
    } if wt_workspace.tools_dir.exists() else {}

    cov_issues: list[str] = []
    if not wt_errors:
        try:
            recs, tasks, mats = load_annotation_snapshot(wt_workspace)
            cov_issues = [issue.describe() for issue in coverage_issues(recs, tasks, mats)]
        except ValidationError as exc:
            wt_errors.append(str(exc))

    return {
        "main_records": main_records,
        "wt_records": wt_records,
        "errors": [*main_errors, *wt_errors],
        "added_ids": added_ids,
        "modified_ids": modified_ids,
        "deleted_ids": deleted_ids,
        "added_categories": sorted(wt_cats - main_cats),
        "deleted_categories": sorted(main_cats - wt_cats),
        "changed_tasks": sorted(
            tid for tid in (set(main_tasks) | set(wt_tasks)) if main_tasks.get(tid) != wt_tasks.get(tid)
        ),
        "changed_tools": sorted(
            rel for rel in (set(main_tools) | set(wt_tools)) if main_tools.get(rel) != wt_tools.get(rel)
        ),
        "coverage_issues": cov_issues,
    }


def _iter_worktree_dirs(main_workspace: Workspace, ids: list[str] | None = None) -> list[tuple[str, Path]]:
    worktrees_dir = main_workspace.state_dir / "worktrees"
    if not worktrees_dir.is_dir():
        if ids:
            raise ValidationError(f"unknown practice worktree: {ids[0]}")
        return []
    if ids:
        selected: list[tuple[str, Path]] = []
        for raw in ids:
            wt_id = validate_worktree_id(raw)
            path = worktrees_dir / wt_id
            if not path.is_dir() or path.is_symlink():
                raise ValidationError(f"unknown practice worktree: {wt_id}")
            selected.append((wt_id, path))
        return selected
    return [
        (child.name, child)
        for child in sorted(worktrees_dir.iterdir(), key=lambda p: p.name)
        if child.is_dir() and not child.is_symlink() and (child / ".memory" / "protocol.json").is_file()
    ]


def _worktree_summary(main_workspace: Workspace, wt_id: str, wt_path: Path) -> tuple[dict[str, object], dict[str, object]]:
    wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
    meta_path = wt_workspace.state_dir / WORKTREE_META_FILENAME
    meta: dict[str, object] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    branch_res = _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else str(meta.get("branch") or f"{WORKTREE_BRANCH_PREFIX}{wt_id}")
    head_res = _git(wt_path, "rev-parse", "HEAD", check=False)
    head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
    base_sha = str(meta.get("base_commit") or "")
    commits_ahead = 0
    if base_sha and head_sha:
        cnt = _git(wt_path, "rev-list", "--count", f"{base_sha}..{head_sha}", check=False)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            commits_ahead = int(cnt.stdout.strip())
    status_res = _git(wt_path, "status", "--porcelain", check=False)
    git_dirty = bool(status_res.stdout.strip()) if status_res.returncode == 0 else False

    cmp_data = _compare_worktree_to_mainline(main_workspace, wt_workspace)
    has_deltas = bool(
        cmp_data["added_ids"]
        or cmp_data["modified_ids"]
        or cmp_data["deleted_ids"]
        or cmp_data["added_categories"]
        or cmp_data["deleted_categories"]
        or cmp_data["changed_tasks"]
        or cmp_data["changed_tools"]
        or cmp_data["errors"]
    )
    summary = {
        "id": wt_id,
        "path": str(wt_path),
        "branch": branch,
        "base_commit": base_sha,
        "head_commit": head_sha,
        "commits_ahead": commits_ahead,
        "git_dirty": git_dirty,
        "created_at": meta.get("created_at"),
        "write_confirmation": resolve_write_confirmation(wt_workspace, include_local=True)["write_confirmation"],
        "has_deltas": has_deltas,
        "added_records": cmp_data["added_ids"],
        "modified_records": cmp_data["modified_ids"],
        "deleted_records": cmp_data["deleted_ids"],
        "added_categories": cmp_data["added_categories"],
        "deleted_categories": cmp_data["deleted_categories"],
        "changed_tasks": cmp_data["changed_tasks"],
        "changed_tools": cmp_data["changed_tools"],
        "coverage_issues": cmp_data["coverage_issues"],
        "validation_errors": cmp_data["errors"],
    }
    return summary, cmp_data


def list_practice_worktrees(main_workspace: Workspace) -> dict[str, object]:
    _assert_not_practice_worktree(main_workspace)
    items = [
        _worktree_summary(main_workspace, wt_id, wt_path)[0]
        for wt_id, wt_path in _iter_worktree_dirs(main_workspace)
    ]
    return {
        "main_workspace": str(main_workspace.root),
        "count": len(items),
        "worktrees": items,
    }


def inspect_practice_worktrees(
    main_workspace: Workspace,
    ids: list[str] | None = None,
) -> dict[str, object]:
    """Build a structured, zero-mutation distillation packet across one or more practice worktrees."""
    _assert_not_practice_worktree(main_workspace)
    worktrees_out: list[dict[str, object]] = []
    record_touch_index: dict[str, list[str]] = defaultdict(list)
    category_touch_index: dict[str, list[str]] = defaultdict(list)

    for wt_id, wt_path in _iter_worktree_dirs(main_workspace, ids):
        summary, cmp_data = _worktree_summary(main_workspace, wt_id, wt_path)
        main_records = cmp_data["main_records"]
        wt_records = cmp_data["wt_records"]
        deltas: list[dict[str, object]] = []

        for rid in cmp_data["added_ids"]:
            rec = wt_records[rid]
            src = rec.path.read_text(encoding="utf-8")
            record_touch_index[rid].append(wt_id)
            category_touch_index[f"{rec.layer}.{rec.category}"].append(f"{wt_id}:{rid}")
            deltas.append({
                "record_id": rid,
                "status": "added",
                "layer": rec.layer,
                "category": rec.category,
                "title": rec.title,
                "load_when": rec.load_when,
                "practice_path": str(rec.path),
                "mainline_path": None,
                "practice_source": src,
                "mainline_source": None,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        [],
                        src.splitlines(keepends=True),
                        fromfile="/dev/null",
                        tofile=f"worktree/{wt_id}/{rec.path.relative_to(wt_path).as_posix()}",
                    )
                ),
            })

        for rid in cmp_data["modified_ids"]:
            rec = wt_records[rid]
            base_rec = main_records[rid]
            wt_src = rec.path.read_text(encoding="utf-8")
            main_src = base_rec.path.read_text(encoding="utf-8")
            record_touch_index[rid].append(wt_id)
            category_touch_index[f"{rec.layer}.{rec.category}"].append(f"{wt_id}:{rid}")
            rel = rec.path.relative_to(wt_path).as_posix()
            deltas.append({
                "record_id": rid,
                "status": "modified",
                "layer": rec.layer,
                "category": rec.category,
                "title": rec.title,
                "load_when": rec.load_when,
                "practice_path": str(rec.path),
                "mainline_path": str(base_rec.path),
                "practice_source": wt_src,
                "mainline_source": main_src,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        main_src.splitlines(keepends=True),
                        wt_src.splitlines(keepends=True),
                        fromfile=f"mainline/{rel}",
                        tofile=f"worktree/{wt_id}/{rel}",
                    )
                ),
            })

        for rid in cmp_data["deleted_ids"]:
            base_rec = main_records[rid]
            main_src = base_rec.path.read_text(encoding="utf-8")
            record_touch_index[rid].append(wt_id)
            category_touch_index[f"{base_rec.layer}.{base_rec.category}"].append(f"{wt_id}:{rid}")
            rel = base_rec.path.relative_to(main_workspace.root).as_posix()
            deltas.append({
                "record_id": rid,
                "status": "deleted",
                "layer": base_rec.layer,
                "category": base_rec.category,
                "title": base_rec.title,
                "load_when": base_rec.load_when,
                "practice_path": None,
                "mainline_path": str(base_rec.path),
                "practice_source": None,
                "mainline_source": main_src,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        main_src.splitlines(keepends=True),
                        [],
                        fromfile=f"mainline/{rel}",
                        tofile="/dev/null",
                    )
                ),
            })

        worktrees_out.append({
            **summary,
            "record_deltas": deltas,
        })

    cross_record_overlaps = {
        rid: sorted(wts) for rid, wts in sorted(record_touch_index.items()) if len(set(wts)) > 1
    }
    cross_category_clusters = {
        cat: sorted(entries) for cat, entries in sorted(category_touch_index.items()) if len(entries) > 1
    }
    return {
        "main_workspace": str(main_workspace.root),
        "main_write_confirmation": resolve_write_confirmation(main_workspace, include_local=True)["write_confirmation"],
        "worktree_count": len(worktrees_out),
        "cross_worktree_record_overlaps": cross_record_overlaps,
        "category_clusters": cross_category_clusters,
        "worktrees": worktrees_out,
    }


def render_inspect_markdown(packet: dict[str, object]) -> str:
    lines = [
        "# Practice Memory Worktree Inspection",
        "",
        f"- Main workspace: `{packet['main_workspace']}`",
        f"- Mainline `write_confirmation`: `{packet['main_write_confirmation']}`",
        f"- Worktrees inspected: `{packet['worktree_count']}`",
    ]
    overlaps = packet.get("cross_worktree_record_overlaps") or {}
    if isinstance(overlaps, dict) and overlaps:
        lines.extend(["", "## Cross-Worktree Record Overlaps (Requires Semantic Synthesis)"])
        for rid, wts in overlaps.items():
            lines.append(f"- `{rid}` touched by: {', '.join(f'`{w}`' for w in wts)}")

    for wt in packet.get("worktrees", []):
        assert isinstance(wt, dict)
        lines.extend([
            "",
            f"## Worktree `{wt['id']}` (`{wt['branch']}`)",
            f"- Path: `{wt['path']}`",
            f"- Base → HEAD: `{str(wt['base_commit'])[:10]}` → `{str(wt['head_commit'])[:10]}` "
            f"(ahead={wt['commits_ahead']}, dirty={wt['git_dirty']})",
        ])
        if wt.get("validation_errors"):
            lines.append("- Validation errors:")
            for err in wt["validation_errors"]:
                lines.append(f"  - {err}")
        deltas = wt.get("record_deltas") or []
        if not deltas:
            lines.append("- Record deltas: *(none)*")
            continue
        for delta in deltas:
            lines.extend([
                "",
                f"### [{str(delta['status']).upper()}] `{delta['record_id']}` — {delta['title']}",
                f"- `load_when`: {delta['load_when']}",
                "```diff",
                str(delta["unified_diff"]).rstrip(),
                "```",
            ])
    return "\n".join(lines).rstrip() + "\n"


def drop_practice_worktrees(
    main_workspace: Workspace,
    ids: list[str],
    *,
    force: bool = False,
) -> dict[str, object]:
    """Remove consumed practice worktrees and their `mem/practice-<id>` branches safely."""
    _assert_not_practice_worktree(main_workspace)
    main_workspace.assert_mutable("drop a practice worktree")
    if not ids:
        raise ValidationError("provide at least one worktree ID to drop")

    dropped: list[dict[str, object]] = []
    with _worktrees_lock(main_workspace):
        worktrees_root = (main_workspace.state_dir / "worktrees").resolve()
        targets = _iter_worktree_dirs(main_workspace, ids)
        summaries: list[tuple[str, Path, dict[str, object]]] = []
        for wt_id, wt_path in targets:
            resolved = wt_path.resolve()
            if resolved.parent != worktrees_root:
                raise ValidationError(f"refusing to drop path outside practice worktrees root: {wt_path}")
            summary, _ = _worktree_summary(main_workspace, wt_id, wt_path)
            if not force and (summary["has_deltas"] or summary["git_dirty"]):
                raise ValidationError(
                    f"practice worktree {wt_id!r} still has unmerged memory deltas or dirty files; "
                    "distill into mainline first or pass --force to discard"
                )
            summaries.append((wt_id, resolved, summary))

        for wt_id, resolved, summary in summaries:
            branch = str(summary["branch"])
            remove_args = ["worktree", "remove", "--force", str(resolved)]
            res = _git(main_workspace.root, *remove_args, check=False)
            if res.returncode != 0:
                if resolved.exists():
                    shutil.rmtree(resolved)
                _git(main_workspace.root, "worktree", "prune", check=False)
            if branch.startswith(WORKTREE_BRANCH_PREFIX):
                _git(main_workspace.root, "branch", "-D", branch, check=False)
            dropped.append({"id": wt_id, "branch": branch, "path": str(resolved)})

    return {"main_workspace": str(main_workspace.root), "dropped": dropped}
