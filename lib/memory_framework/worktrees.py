"""Isolated Git-backed practice worktrees for concurrent memory evolution and agent distillation."""
from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .annotations import coverage_issues, read_matrix
from .config import WRITE_CONFIRMATION_MODES, resolve_write_confirmation, set_write_confirmation
from .errors import ValidationError
from .leases import active_process
from .models import MemoryRecord, RecordCategory, TaskType
from .modes import MEMORY_MAIN_WORKSPACE_ENV, validate_worktree_id
from .parsing import parse_category, parse_record, parse_task_type
from .workspace import (
    Workspace, atomic_write_json, discover_workspace, external_launch_root, external_readonly_runtime_root, sha256_bytes,
)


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


def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    no_optional_locks: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if no_optional_locks:
        cmd.append("--no-optional-locks")
    cmd.extend(["-C", str(cwd), *args])
    try:
        completed = subprocess.run(
            cmd,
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
    top = _git(workspace.root, "rev-parse", "--show-toplevel", check=False, no_optional_locks=True)
    if top.returncode != 0:
        raise ValidationError(
            f"practice worktrees require a Git-backed workspace with at least one commit: {workspace.root}"
        )
    if Path(top.stdout.strip()).resolve() != workspace.root.resolve():
        raise ValidationError(
            f"practice worktrees require workspace root ({workspace.root}) to match Git toplevel "
            f"({Path(top.stdout.strip()).resolve()})"
        )
    head = _git(workspace.root, "rev-parse", "--verify", "HEAD", check=False, no_optional_locks=True)
    if head.returncode != 0:
        raise ValidationError(
            f"practice worktrees require at least one Git commit in {workspace.root}"
        )
    return head.stdout.strip()


def _validate_branch_ref(repo_root: Path, branch: str) -> None:
    chk = _git(repo_root, "check-ref-format", "--branch", branch, check=False, no_optional_locks=True)
    if chk.returncode != 0:
        raise ValidationError(f"invalid Git branch name {branch!r} for practice worktree")


@contextmanager
def _worktrees_lock(main_workspace: Workspace) -> Iterator[None]:
    main_workspace.ensure_private_runtime_directory(main_workspace.state_dir)
    lock_path = main_workspace.state_dir / "worktrees.lock"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | nofollow, 0o600)
    except OSError as exc:
        raise ValidationError(f"cannot open worktrees lock safely ({lock_path}): {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValidationError(f"worktrees lock is not an owned regular file: {lock_path}")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _verify_real_owned_dir_chain(base: Path, target: Path) -> None:
    if base.is_symlink() or not base.is_dir() or base.lstat().st_uid != os.getuid():
        raise ValidationError(f"unsafe directory root: {base}")
    rel = target.relative_to(base)
    cur = base
    for part in rel.parts:
        if part in {"", ".", ".."}:
            raise ValidationError(f"unsafe path component in {target}")
        cur = cur / part
        if not os.path.lexists(cur):
            raise ValidationError(f"expected directory is missing: {cur}")
        meta = cur.lstat()
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
            raise ValidationError(f"path component is a symlink or non-directory: {cur}")
        if meta.st_uid != os.getuid():
            raise ValidationError(f"directory is owned by another user: {cur}")


def _ensure_real_owned_subdir(base: Path, rel_parts: tuple[str, ...]) -> Path:
    cur = base
    for part in rel_parts:
        cur = cur / part
        if os.path.lexists(cur):
            meta = cur.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
                raise ValidationError(f"destination path is a symlink, non-directory, or foreign-owned: {cur}")
        else:
            cur.mkdir(mode=0o700)
    return cur


def _git_common_dir(path: Path) -> Path:
    res = _git(path, "rev-parse", "--git-common-dir", no_optional_locks=True)
    raw = Path(res.stdout.strip())
    return (raw if raw.is_absolute() else (path / raw)).resolve()


def _registered_worktree_map(main_workspace: Workspace) -> dict[Path, dict[str, object]]:
    out = _git(main_workspace.root, "worktree", "list", "--porcelain", no_optional_locks=True)
    entries: dict[Path, dict[str, object]] = {}
    current: dict[str, object] | None = None
    for line in out.stdout.splitlines():
        if not line.strip():
            if current and "path" in current:
                entries[Path(str(current["path"])).resolve()] = current
            current = None
            continue
        if line.startswith("worktree "):
            if current and "path" in current:
                entries[Path(str(current["path"])).resolve()] = current
            current = {"path": line[len("worktree ") :].strip(), "locked": False, "detached": False, "branch": ""}
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                current["branch"] = line[len("branch ") :].strip()
            elif line == "detached":
                current["detached"] = True
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = True
    if current and "path" in current:
        entries[Path(str(current["path"])).resolve()] = current
    return entries


def _verify_managed_worktree(
    main_workspace: Workspace,
    wt_id: str,
    wt_path: Path,
    *,
    require_expected_branch: bool = True,
) -> tuple[dict[str, object], dict[str, object]]:
    _verify_real_owned_dir_chain(main_workspace.memory_dir, wt_path)
    reg_map = _registered_worktree_map(main_workspace)
    resolved_wt = wt_path.resolve()
    reg = reg_map.get(resolved_wt)
    if reg is None:
        raise ValidationError(f"path is not a registered Git worktree of {main_workspace.root}: {wt_path}")
    if _git_common_dir(resolved_wt) != _git_common_dir(main_workspace.root):
        raise ValidationError(f"worktree Git common directory mismatch for {wt_path}")
    if reg.get("locked"):
        raise ValidationError(f"Git worktree {wt_id!r} is locked; unlock it before modifying or dropping")

    expected_ref = f"refs/heads/{WORKTREE_BRANCH_PREFIX}{wt_id}"
    if require_expected_branch:
        if reg.get("detached") or reg.get("branch") != expected_ref:
            raise ValidationError(
                f"practice worktree {wt_id!r} is not on expected branch {WORKTREE_BRANCH_PREFIX}{wt_id} "
                f"(found branch={reg.get('branch')!r}, detached={reg.get('detached')})"
            )

    meta_path = wt_path / ".memory" / "state" / WORKTREE_META_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        raise ValidationError(f"missing or invalid practice worktree metadata: {meta_path}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"corrupt practice worktree metadata {meta_path}: {exc}") from exc
    if (
        not isinstance(meta, dict)
        or meta.get("id") != wt_id
        or Path(str(meta.get("main_workspace") or "")).resolve() != main_workspace.root.resolve()
    ):
        raise ValidationError(f"practice worktree metadata ownership mismatch: {meta_path}")
    return reg, meta


def _active_client_leases(wt_path: Path) -> list[str]:
    # Older readonly registrations used the caller's temp root, including for practice sessions.
    roots = (wt_path / ".memory", external_launch_root(wt_path, create=False),
             external_readonly_runtime_root(wt_path, create=False))
    active = []
    for root in dict.fromkeys(roots):
        active.extend(_registered_client_processes(root / "state" / "clients"))
    return active


def _registered_client_processes(clients_dir: Path) -> list[str]:
    if not os.path.lexists(clients_dir):
        return []
    if clients_dir.is_symlink() or not clients_dir.is_dir():
        return [f"unsafe-clients-dir:{clients_dir}"]
    active: list[str] = []
    for child in sorted(clients_dir.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or not child.is_dir():
            continue
        client_id = child.name
        reg_dir = child / "registrations"
        if not os.path.lexists(reg_dir):
            continue
        if reg_dir.is_symlink() or not reg_dir.is_dir():
            active.append(f"{client_id}:unsafe-registrations")
            continue
        for reg_file in sorted(reg_dir.glob("*.json")):
            try:
                if reg_file.is_symlink() or not reg_file.is_file():
                    continue
                data = json.loads(reg_file.read_text(encoding="utf-8"))
                process = active_process(reg_file, data)
                if process:
                    active.append(f"{client_id}:{process}")
            except (OSError, UnicodeError, ValueError, AttributeError):
                active.append(f"{client_id}:unreadable={reg_file.name}")
    return active


def _ensure_worktree_git_excludes(wt_workspace: Workspace) -> None:
    res = _git(wt_workspace.root, "rev-parse", "--git-path", "info/exclude", check=False, no_optional_locks=True)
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


def _compute_local_state_hashes(workspace: Workspace) -> dict[str, str]:
    hashes: dict[str, str] = {}
    local_pol = workspace.records_dir / "policy" / "local"
    if os.path.lexists(local_pol):
        if local_pol.is_symlink() or not local_pol.is_dir():
            hashes["SYMLINK:.memory/records/policy/local"] = "invalid"
        else:
            for item in sorted(local_pol.iterdir()):
                rel = f".memory/records/policy/local/{item.name}"
                if item.is_symlink():
                    hashes[rel] = "symlink"
                elif item.is_file():
                    hashes[rel] = sha256_bytes(item.read_bytes())
    local_mat = workspace.matrix_path("local")
    if os.path.lexists(local_mat):
        rel = ".memory/annotations/matrix.local.json"
        if local_mat.is_symlink():
            hashes[rel] = "symlink"
        elif local_mat.is_file():
            hashes[rel] = sha256_bytes(local_mat.read_bytes())
    return hashes


def _seed_initial_local_policy_and_annotations(main_workspace: Workspace, wt_workspace: Workspace) -> dict[str, str]:
    _ensure_worktree_git_excludes(wt_workspace)
    if wt_workspace.memory_dir.is_symlink() or not wt_workspace.memory_dir.is_dir():
        raise ValidationError(f"worktree .memory is not a real directory: {wt_workspace.memory_dir}")
    src_local_policy = main_workspace.records_dir / "policy" / "local"
    if src_local_policy.is_dir() and not src_local_policy.is_symlink():
        dst_local_policy = _ensure_real_owned_subdir(wt_workspace.memory_dir, ("records", "policy", "local"))
        for item in sorted(src_local_policy.glob("*.md")):
            meta = item.lstat()
            if stat.S_ISREG(meta.st_mode) and not stat.S_ISLNK(meta.st_mode):
                target = dst_local_policy / item.name
                atomic_write_bytes = item.read_bytes()
                if os.path.lexists(target):
                    tmeta = target.lstat()
                    if stat.S_ISLNK(tmeta.st_mode) or not stat.S_ISREG(tmeta.st_mode) or tmeta.st_uid != os.getuid():
                        raise ValidationError(f"unsafe pre-existing local policy in new worktree: {target}")
                    if target.read_bytes() == atomic_write_bytes:
                        continue
                    raise ValidationError(f"conflicting pre-existing local policy in new worktree: {target}")
                fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    os.write(fd, atomic_write_bytes)
                finally:
                    os.close(fd)
    src_local_matrix = main_workspace.matrix_path("local")
    if src_local_matrix.is_file() and not src_local_matrix.is_symlink():
        dst_ann = _ensure_real_owned_subdir(wt_workspace.memory_dir, ("annotations",))
        dst_mat = dst_ann / "matrix.local.json"
        if not os.path.lexists(dst_mat):
            fd = os.open(str(dst_mat), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.write(fd, src_local_matrix.read_bytes())
            finally:
                os.close(fd)
    return _compute_local_state_hashes(wt_workspace)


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
    _validate_branch_ref(main_workspace.root, branch)

    with _worktrees_lock(main_workspace):
        worktrees_dir = main_workspace.state_dir / "worktrees"
        main_workspace.ensure_private_runtime_directory(worktrees_dir)
        wt_path = worktrees_dir / wt_id
        created = False

        if os.path.lexists(wt_path):
            _, existing_meta = _verify_managed_worktree(
                main_workspace, wt_id, wt_path, require_expected_branch=True
            )
            wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
            _ensure_worktree_git_excludes(wt_workspace)
            if not wt_workspace.config_path("local").exists():
                set_write_confirmation(wt_workspace, write_confirmation, sharing="local")
            seed_local_hashes = dict(existing_meta.get("seed_local_hashes") or {})
        else:
            ref_check = _git(
                main_workspace.root,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
                check=False,
                no_optional_locks=True,
            )
            if ref_check.returncode == 0:
                raise ValidationError(
                    f"Git branch {branch!r} already exists without a managed practice worktree at {wt_path}; "
                    "choose a new worktree ID or remove the stale branch explicitly"
                )
            added_wt = False
            try:
                _git(main_workspace.root, "worktree", "add", "-b", branch, str(wt_path), base_head)
                added_wt = True
                os.chmod(wt_path, 0o700)
                wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
                seed_local_hashes = _seed_initial_local_policy_and_annotations(main_workspace, wt_workspace)
                set_write_confirmation(wt_workspace, write_confirmation, sharing="local")
                created = True
                existing_meta = {}
            except BaseException:
                if added_wt:
                    _git(main_workspace.root, "worktree", "remove", "--force", str(wt_path), check=False)
                    _git(main_workspace.root, "branch", "-D", branch, check=False)
                raise

        meta_path = wt_workspace.state_dir / WORKTREE_META_FILENAME
        wt_workspace.ensure_private_runtime_directory(wt_workspace.state_dir)
        head_sha = _git(wt_workspace.root, "rev-parse", "HEAD", no_optional_locks=True).stdout.strip()
        stored_meta = {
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
            "seed_local_hashes": seed_local_hashes,
        }
        atomic_write_json(meta_path, stored_meta, mode=0o600)
        return wt_workspace, {**stored_meta, "created": created}


def _scan_records_tolerant(records_dir: Path) -> tuple[dict[str, MemoryRecord], list[str]]:
    records: dict[str, MemoryRecord] = {}
    errors: list[str] = []
    if not os.path.lexists(records_dir):
        return records, errors
    if records_dir.is_symlink() or not records_dir.is_dir():
        return {}, [f"records directory is not a real directory: {records_dir}"]
    for path in sorted(records_dir.rglob("*")):
        meta = path.lstat()
        if stat.S_ISLNK(meta.st_mode):
            errors.append(f"symlink inside records directory: {path}")
            continue
        if not stat.S_ISREG(meta.st_mode):
            continue
        if path.suffix != ".md":
            errors.append(f"unexpected non-Markdown file in records directory: {path}")
            continue
        try:
            rec = parse_record(path, records_dir)
        except ValidationError as exc:
            errors.append(str(exc))
            continue
        if rec.sharing == "shared":
            if rec.id in records:
                errors.append(f"duplicate record ID {rec.id}: {path}")
            else:
                records[rec.id] = rec
    return records, errors


def _scan_categories_tolerant(categories_dir: Path) -> tuple[dict[str, RecordCategory], list[str]]:
    cats: dict[str, RecordCategory] = {}
    errors: list[str] = []
    if not os.path.lexists(categories_dir):
        return cats, errors
    if categories_dir.is_symlink() or not categories_dir.is_dir():
        return {}, [f"categories directory is not a real directory: {categories_dir}"]
    for path in sorted(categories_dir.rglob("*")):
        meta = path.lstat()
        if stat.S_ISLNK(meta.st_mode):
            errors.append(f"symlink inside categories directory: {path}")
            continue
        if not stat.S_ISREG(meta.st_mode):
            continue
        if path.suffix != ".md":
            errors.append(f"unexpected non-Markdown file in categories directory: {path}")
            continue
        try:
            cat = parse_category(path, categories_dir)
            cats[cat.id] = cat
        except ValidationError as exc:
            errors.append(str(exc))
    return cats, errors


def _scan_tasks_tolerant(tasks_dir: Path) -> tuple[dict[str, TaskType], list[str]]:
    tasks: dict[str, TaskType] = {}
    errors: list[str] = []
    if not os.path.lexists(tasks_dir):
        return tasks, errors
    if tasks_dir.is_symlink() or not tasks_dir.is_dir():
        return {}, [f"task-types directory is not a real directory: {tasks_dir}"]
    for path in sorted(tasks_dir.rglob("*")):
        meta = path.lstat()
        if stat.S_ISLNK(meta.st_mode):
            errors.append(f"symlink inside task-types directory: {path}")
            continue
        if not stat.S_ISREG(meta.st_mode):
            continue
        if path.suffix != ".md":
            errors.append(f"unexpected non-Markdown file in task-types directory: {path}")
            continue
        try:
            t = parse_task_type(path, tasks_dir)
            tasks[t.id] = t
        except ValidationError as exc:
            errors.append(str(exc))
    return tasks, errors


def _scan_tools_safe(tools_dir: Path) -> tuple[dict[str, str], list[str]]:
    digests: dict[str, str] = {}
    errors: list[str] = []
    if not os.path.lexists(tools_dir):
        return digests, errors
    if tools_dir.is_symlink() or not tools_dir.is_dir():
        return {}, [f"tools directory is not a real directory: {tools_dir}"]
    for path in sorted(tools_dir.rglob("*")):
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        meta = path.lstat()
        rel = path.relative_to(tools_dir).as_posix()
        if stat.S_ISLNK(meta.st_mode):
            errors.append(f"symlink inside tools directory: {path}")
        elif stat.S_ISREG(meta.st_mode):
            digests[rel] = sha256_bytes(path.read_bytes())
    return digests, errors


def _load_git_commit_memory_tree(repo_root: Path, commit_sha: str) -> dict[str, bytes] | None:
    if not commit_sha:
        return None
    ls = _git(repo_root, "ls-tree", "-r", "-z", commit_sha, "--", ".memory", check=False, no_optional_locks=True)
    if ls.returncode != 0:
        return None
    entries: list[tuple[str, str]] = []
    for item in ls.stdout.split("\0"):
        if not item:
            continue
        header, _, rel_path = item.partition("\t")
        parts = header.split()
        if len(parts) == 3 and parts[1] == "blob":
            entries.append((parts[2], rel_path))
    if not entries:
        return {}
    blob_input = "".join(f"{oid}\n" for oid, _ in entries).encode("utf-8")
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), "cat-file", "--batch"],
        input=blob_input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    buf = memoryview(proc.stdout)
    pos = 0
    files: dict[str, bytes] = {}
    for _, rel_path in entries:
        nl = proc.stdout.find(b"\n", pos)
        if nl < 0:
            return None
        hdr = bytes(buf[pos:nl]).decode("ascii", errors="replace").split()
        if len(hdr) < 3 or hdr[1] != "blob":
            return None
        size = int(hdr[2])
        start = nl + 1
        end = start + size
        files[rel_path] = bytes(buf[start:end])
        pos = end + 1
    return files


def _parse_base_snapshot(repo_root: Path, commit_sha: str) -> dict[str, object] | None:
    tree = _load_git_commit_memory_tree(repo_root, commit_sha)
    if tree is None:
        return None
    with tempfile.TemporaryDirectory(prefix="mem-base-") as tmp:
        mem_root = Path(tmp) / ".memory"
        for rel, content in tree.items():
            if rel.startswith(".memory/framework/"):
                continue
            dst = Path(tmp) / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
        recs, _ = _scan_records_tolerant(mem_root / "records")
        cats, _ = _scan_categories_tolerant(mem_root / "categories")
        tasks, _ = _scan_tasks_tolerant(mem_root / "task-types")
        tools, _ = _scan_tools_safe(mem_root / "tools")
        mat_bytes = tree.get(".memory/annotations/matrix.json", b"")
        cfg_bytes = tree.get(".memory/config.json", b"")
        rec_sources = {rid: r.source for rid, r in recs.items()}
        rec_hashes = {rid: r.content_hash for rid, r in recs.items()}
        rec_meta = {
            rid: {"layer": r.layer, "category": r.category, "title": r.title, "load_when": r.load_when, "rel": r.relative_path}
            for rid, r in recs.items()
        }
        return {
            "record_hashes": rec_hashes,
            "record_sources": rec_sources,
            "record_meta": rec_meta,
            "category_hashes": {cid: sha256_bytes(c.path.read_bytes()) for cid, c in cats.items()},
            "task_hashes": {tid: t.content_hash for tid, t in tasks.items()},
            "tool_hashes": tools,
            "matrix_sha": sha256_bytes(mat_bytes) if mat_bytes else "",
            "config_sha": sha256_bytes(cfg_bytes) if cfg_bytes else "",
        }


def _compare_worktree_three_way(
    main_workspace: Workspace,
    wt_workspace: Workspace,
    base_commit: str,
    seed_local_hashes: dict[str, str],
) -> dict[str, object]:
    main_records, main_rec_errs = _scan_records_tolerant(main_workspace.records_dir)
    wt_records, wt_rec_errs = _scan_records_tolerant(wt_workspace.records_dir)
    main_cats, main_cat_errs = _scan_categories_tolerant(main_workspace.categories_dir)
    wt_cats, wt_cat_errs = _scan_categories_tolerant(wt_workspace.categories_dir)
    main_tasks, main_task_errs = _scan_tasks_tolerant(main_workspace.tasks_dir)
    wt_tasks, wt_task_errs = _scan_tasks_tolerant(wt_workspace.tasks_dir)
    main_tools, main_tool_errs = _scan_tools_safe(main_workspace.tools_dir)
    wt_tools, wt_tool_errs = _scan_tools_safe(wt_workspace.tools_dir)

    errors = [
        *main_rec_errs, *wt_rec_errs, *main_cat_errs, *wt_cat_errs,
        *main_task_errs, *wt_task_errs, *main_tool_errs, *wt_tool_errs,
    ]
    base = _parse_base_snapshot(main_workspace.root, base_commit)
    if base is None:
        errors.append(f"cannot read base commit snapshot {base_commit!r}; comparison is incomplete")
    comparison_complete = (not errors) and (base is not None)

    base_rec_hashes: dict[str, str] = dict(base["record_hashes"]) if base is not None else {
        rid: r.content_hash for rid, r in main_records.items()
    }
    base_rec_sources: dict[str, str] = dict(base["record_sources"]) if base is not None else {
        rid: r.source for rid, r in main_records.items()
    }
    base_rec_meta: dict[str, dict[str, str]] = dict(base["record_meta"]) if base is not None else {
        rid: {"layer": r.layer, "category": r.category, "title": r.title, "load_when": r.load_when, "rel": r.relative_path}
        for rid, r in main_records.items()
    }

    added_ids = sorted(rid for rid in wt_records if rid not in base_rec_hashes)
    modified_ids = sorted(
        rid for rid in wt_records
        if rid in base_rec_hashes and wt_records[rid].content_hash != base_rec_hashes[rid]
    )
    # Never fabricate deletions when parsing is incomplete!
    deleted_ids = (
        sorted(rid for rid in base_rec_hashes if rid not in wt_records)
        if comparison_complete
        else []
    )

    mainline_diverged_ids = sorted(
        rid
        for rid in set(added_ids) | set(modified_ids) | set(deleted_ids)
        if (main_records[rid].content_hash if rid in main_records else None) != base_rec_hashes.get(rid)
    )

    wt_cat_hashes = {cid: sha256_bytes(c.path.read_bytes()) for cid, c in wt_cats.items()}
    base_cat_hashes = dict(base["category_hashes"]) if base is not None else {
        cid: sha256_bytes(c.path.read_bytes()) for cid, c in main_cats.items()
    }
    added_cats = sorted(cid for cid in wt_cat_hashes if cid not in base_cat_hashes)
    modified_cats = sorted(
        cid for cid in wt_cat_hashes
        if cid in base_cat_hashes and wt_cat_hashes[cid] != base_cat_hashes[cid]
    )
    deleted_cats = (
        sorted(cid for cid in base_cat_hashes if cid not in wt_cat_hashes)
        if comparison_complete
        else []
    )

    wt_task_hashes = {tid: t.content_hash for tid, t in wt_tasks.items()}
    base_task_hashes = dict(base["task_hashes"]) if base is not None else {
        tid: t.content_hash for tid, t in main_tasks.items()
    }
    changed_tasks = sorted(
        tid for tid in (set(base_task_hashes) | set(wt_task_hashes))
        if (comparison_complete or tid in wt_task_hashes) and base_task_hashes.get(tid) != wt_task_hashes.get(tid)
    )

    base_tools = dict(base["tool_hashes"]) if base is not None else main_tools
    changed_tools = sorted(
        rel for rel in (set(base_tools) | set(wt_tools))
        if (comparison_complete or rel in wt_tools) and base_tools.get(rel) != wt_tools.get(rel)
    )

    wt_mat_p = wt_workspace.matrix_path("shared")
    wt_mat_sha = sha256_bytes(wt_mat_p.read_bytes()) if wt_mat_p.is_file() and not wt_mat_p.is_symlink() else ""
    base_mat_sha = str(base["matrix_sha"]) if base is not None else ""
    shared_annotations_changed = bool(base is not None and wt_mat_sha != base_mat_sha)

    wt_cfg_p = wt_workspace.config_path("shared")
    wt_cfg_sha = sha256_bytes(wt_cfg_p.read_bytes()) if wt_cfg_p.is_file() and not wt_cfg_p.is_symlink() else ""
    base_cfg_sha = str(base["config_sha"]) if base is not None else ""
    shared_config_changed = bool(base is not None and wt_cfg_sha != base_cfg_sha)

    current_local_hashes = _compute_local_state_hashes(wt_workspace)
    local_files_changed = sorted(
        rel for rel in (set(seed_local_hashes) | set(current_local_hashes))
        if seed_local_hashes.get(rel) != current_local_hashes.get(rel)
    )

    # Write-free coverage check (never creates annotations.lock)
    cov_issues: list[str] = []
    if not wt_rec_errs and not wt_task_errs:
        try:
            all_wt_recs = dict(wt_records)
            local_pol = wt_workspace.records_dir / "policy" / "local"
            if local_pol.is_dir() and not local_pol.is_symlink():
                for lp in sorted(local_pol.glob("*.md")):
                    if lp.is_file() and not lp.is_symlink():
                        r = parse_record(lp, wt_workspace.records_dir)
                        all_wt_recs[r.id] = r
            mats = {
                sh: read_matrix(wt_workspace.matrix_path(sh), missing_ok=(sh == "local"))
                for sh in ("shared", "local")
            }
            cov_issues = [issue.describe() for issue in coverage_issues(all_wt_recs, wt_tasks, mats)]
        except ValidationError as exc:
            errors.append(str(exc))
            comparison_complete = False

    return {
        "comparison_complete": comparison_complete,
        "main_records": main_records,
        "wt_records": wt_records,
        "base_rec_sources": base_rec_sources,
        "base_rec_meta": base_rec_meta,
        "errors": errors,
        "added_ids": added_ids,
        "modified_ids": modified_ids,
        "deleted_ids": deleted_ids,
        "mainline_diverged_ids": mainline_diverged_ids,
        "added_categories": added_cats,
        "modified_categories": modified_cats,
        "deleted_categories": deleted_cats,
        "changed_tasks": changed_tasks,
        "changed_tools": changed_tools,
        "shared_annotations_changed": shared_annotations_changed,
        "shared_config_changed": shared_config_changed,
        "local_files_changed": local_files_changed,
        "coverage_issues": cov_issues,
    }


def _iter_worktree_dirs(main_workspace: Workspace, ids: list[str] | None = None) -> list[tuple[str, Path]]:
    worktrees_dir = main_workspace.state_dir / "worktrees"
    if not os.path.lexists(worktrees_dir):
        if ids:
            raise ValidationError(f"unknown practice worktree: {ids[0]}")
        return []
    _verify_real_owned_dir_chain(main_workspace.memory_dir, worktrees_dir)
    if ids:
        selected: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for raw in ids:
            wt_id = validate_worktree_id(raw)
            if wt_id in seen:
                continue
            seen.add(wt_id)
            path = worktrees_dir / wt_id
            if not os.path.lexists(path):
                raise ValidationError(f"unknown practice worktree: {wt_id}")
            selected.append((wt_id, path))
        return selected
    return [
        (child.name, child)
        for child in sorted(worktrees_dir.iterdir(), key=lambda p: p.name)
        if child.is_dir() and not child.is_symlink() and (child / ".memory" / "protocol.json").is_file()
    ]


def _worktree_summary(main_workspace: Workspace, wt_id: str, wt_path: Path) -> tuple[dict[str, object], dict[str, object]]:
    reg, meta = _verify_managed_worktree(main_workspace, wt_id, wt_path, require_expected_branch=False)
    wt_workspace = Workspace(wt_path, framework_root=main_workspace.framework_root)
    branch_ref = str(reg.get("branch") or "")
    branch = (
        branch_ref.removeprefix("refs/heads/")
        if branch_ref.startswith("refs/heads/")
        else ("HEAD (detached)" if reg.get("detached") else str(meta.get("branch") or f"{WORKTREE_BRANCH_PREFIX}{wt_id}"))
    )
    head_sha = str(reg.get("head") or _git(wt_path, "rev-parse", "HEAD", check=False, no_optional_locks=True).stdout.strip())
    base_sha = str(meta.get("base_commit") or "")
    commits_ahead = 0
    unpublished_commits = 0
    if base_sha and head_sha:
        cnt = _git(wt_path, "rev-list", "--count", f"{base_sha}..{head_sha}", check=False, no_optional_locks=True)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            commits_ahead = int(cnt.stdout.strip())
    if head_sha:
        unpub = _git(main_workspace.root, "rev-list", "--count", f"HEAD..{head_sha}", check=False, no_optional_locks=True)
        if unpub.returncode == 0 and unpub.stdout.strip().isdigit():
            unpublished_commits = int(unpub.stdout.strip())
        else:
            unpublished_commits = max(1, commits_ahead)

    status_res = _git(wt_path, "status", "--porcelain", "--untracked-files=all", check=False, no_optional_locks=True)
    status_ok = status_res.returncode == 0
    git_dirty = (not status_ok) or bool(status_res.stdout.strip())

    seed_local_hashes = dict(meta.get("seed_local_hashes") or {})
    cmp_data = _compare_worktree_three_way(main_workspace, wt_workspace, base_sha, seed_local_hashes)
    if not status_ok:
        cmp_data["errors"].append(f"git status failed in {wt_path}: {(status_res.stderr or status_res.stdout).strip()}")
        cmp_data["comparison_complete"] = False

    active_leases = _active_client_leases(wt_path)
    has_deltas = bool(
        not cmp_data["comparison_complete"]
        or cmp_data["added_ids"]
        or cmp_data["modified_ids"]
        or cmp_data["deleted_ids"]
        or cmp_data["added_categories"]
        or cmp_data["modified_categories"]
        or cmp_data["deleted_categories"]
        or cmp_data["changed_tasks"]
        or cmp_data["changed_tools"]
        or cmp_data["shared_annotations_changed"]
        or cmp_data["shared_config_changed"]
        or cmp_data["local_files_changed"]
        or cmp_data["errors"]
    )
    summary = {
        "id": wt_id,
        "path": str(wt_path),
        "branch": branch,
        "base_commit": base_sha,
        "head_commit": head_sha,
        "commits_ahead": commits_ahead,
        "unpublished_commits": unpublished_commits,
        "git_dirty": git_dirty,
        "active_leases": active_leases,
        "created_at": meta.get("created_at"),
        "write_confirmation": resolve_write_confirmation(wt_workspace, include_local=True)["write_confirmation"],
        "comparison_complete": cmp_data["comparison_complete"],
        "has_deltas": has_deltas,
        "added_records": cmp_data["added_ids"],
        "modified_records": cmp_data["modified_ids"],
        "deleted_records": cmp_data["deleted_ids"],
        "mainline_diverged_records": cmp_data["mainline_diverged_ids"],
        "added_categories": cmp_data["added_categories"],
        "modified_categories": cmp_data["modified_categories"],
        "deleted_categories": cmp_data["deleted_categories"],
        "changed_tasks": cmp_data["changed_tasks"],
        "changed_tools": cmp_data["changed_tools"],
        "shared_annotations_changed": cmp_data["shared_annotations_changed"],
        "shared_config_changed": cmp_data["shared_config_changed"],
        "local_files_changed": cmp_data["local_files_changed"],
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
    record_touch_index: dict[str, set[str]] = defaultdict(set)
    category_wt_index: dict[str, set[str]] = defaultdict(set)
    category_entry_index: dict[str, list[str]] = defaultdict(list)

    for wt_id, wt_path in _iter_worktree_dirs(main_workspace, ids):
        summary, cmp_data = _worktree_summary(main_workspace, wt_id, wt_path)
        main_records: dict[str, MemoryRecord] = cmp_data["main_records"]
        wt_records: dict[str, MemoryRecord] = cmp_data["wt_records"]
        base_sources: dict[str, str] = cmp_data["base_rec_sources"]
        base_meta: dict[str, dict[str, str]] = cmp_data["base_rec_meta"]
        diverged_set = set(cmp_data["mainline_diverged_ids"])
        deltas: list[dict[str, object]] = []

        for rid in cmp_data["added_ids"]:
            rec = wt_records[rid]
            src = rec.source
            main_rec = main_records.get(rid)
            main_src = main_rec.source if main_rec is not None else None
            if cmp_data["comparison_complete"]:
                record_touch_index[rid].add(wt_id)
                cat_key = f"{rec.layer}.{rec.category}"
                category_wt_index[cat_key].add(wt_id)
                category_entry_index[cat_key].append(f"{wt_id}:{rid}")
            from_lines = main_src.splitlines(keepends=True) if main_src is not None else []
            from_label = f"mainline/{rec.relative_path}" if main_src is not None else "/dev/null"
            deltas.append({
                "record_id": rid,
                "status": "added",
                "mainline_diverged": rid in diverged_set,
                "layer": rec.layer,
                "category": rec.category,
                "title": rec.title,
                "load_when": rec.load_when,
                "practice_path": str(rec.path),
                "mainline_path": str(main_rec.path) if main_rec is not None else None,
                "practice_source": src,
                "mainline_source": main_src,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        from_lines,
                        src.splitlines(keepends=True),
                        fromfile=from_label,
                        tofile=f"worktree/{wt_id}/{rec.relative_path}",
                    )
                ),
            })

        for rid in cmp_data["modified_ids"]:
            rec = wt_records[rid]
            wt_src = rec.source
            main_rec = main_records.get(rid)
            ref_src = main_rec.source if main_rec is not None else base_sources.get(rid, "")
            ref_label = (
                f"mainline/{rec.relative_path}"
                if main_rec is not None
                else f"base/{rec.relative_path}"
            )
            if cmp_data["comparison_complete"]:
                record_touch_index[rid].add(wt_id)
                cat_key = f"{rec.layer}.{rec.category}"
                category_wt_index[cat_key].add(wt_id)
                category_entry_index[cat_key].append(f"{wt_id}:{rid}")
            deltas.append({
                "record_id": rid,
                "status": "modified",
                "mainline_diverged": rid in diverged_set,
                "layer": rec.layer,
                "category": rec.category,
                "title": rec.title,
                "load_when": rec.load_when,
                "practice_path": str(rec.path),
                "mainline_path": str(main_rec.path) if main_rec is not None else None,
                "practice_source": wt_src,
                "mainline_source": main_rec.source if main_rec is not None else None,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        ref_src.splitlines(keepends=True),
                        wt_src.splitlines(keepends=True),
                        fromfile=ref_label,
                        tofile=f"worktree/{wt_id}/{rec.relative_path}",
                    )
                ),
            })

        for rid in cmp_data["deleted_ids"]:
            bmeta = base_meta[rid]
            main_rec = main_records.get(rid)
            ref_src = main_rec.source if main_rec is not None else base_sources.get(rid, "")
            ref_label = (
                f"mainline/{bmeta['rel']}" if main_rec is not None else f"base/{bmeta['rel']}"
            )
            if cmp_data["comparison_complete"]:
                record_touch_index[rid].add(wt_id)
                cat_key = f"{bmeta['layer']}.{bmeta['category']}"
                category_wt_index[cat_key].add(wt_id)
                category_entry_index[cat_key].append(f"{wt_id}:{rid}")
            deltas.append({
                "record_id": rid,
                "status": "deleted",
                "mainline_diverged": rid in diverged_set,
                "layer": bmeta["layer"],
                "category": bmeta["category"],
                "title": bmeta["title"],
                "load_when": bmeta["load_when"],
                "practice_path": None,
                "mainline_path": str(main_rec.path) if main_rec is not None else None,
                "practice_source": None,
                "mainline_source": main_rec.source if main_rec is not None else None,
                "unified_diff": "".join(
                    difflib.unified_diff(
                        ref_src.splitlines(keepends=True),
                        [],
                        fromfile=ref_label,
                        tofile="/dev/null",
                    )
                ),
            })

        worktrees_out.append({
            **summary,
            "record_deltas": deltas,
        })

    cross_record_overlaps = {
        rid: sorted(wts) for rid, wts in sorted(record_touch_index.items()) if len(wts) > 1
    }
    cross_category_clusters = {
        cat: sorted(set(category_entry_index[cat]))
        for cat, wts in sorted(category_wt_index.items())
        if len(wts) > 1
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

    clusters = packet.get("category_clusters") or {}
    if isinstance(clusters, dict) and clusters:
        lines.extend(["", "## Cross-Worktree Category Clusters"])
        for cat, entries in clusters.items():
            lines.append(f"- `{cat}`: {', '.join(f'`{e}`' for e in entries)}")

    for wt in packet.get("worktrees", []):
        assert isinstance(wt, dict)
        lines.extend([
            "",
            f"## Worktree `{wt['id']}` (`{wt['branch']}`)",
            f"- Path: `{wt['path']}`",
            f"- Base → HEAD: `{str(wt['base_commit'])[:10]}` → `{str(wt['head_commit'])[:10]}` "
            f"(ahead={wt['commits_ahead']}, unpublished={wt['unpublished_commits']}, "
            f"dirty={wt['git_dirty']}, comparison_complete={wt['comparison_complete']})",
        ])
        if wt.get("active_leases"):
            lines.append(f"- Active client leases: {', '.join(f'`{x}`' for x in wt['active_leases'])}")
        if wt.get("validation_errors"):
            lines.append("- Validation / comparison errors:")
            for err in wt["validation_errors"]:
                lines.append(f"  - {err}")
        for field_label, field_key in (
            ("Added categories", "added_categories"),
            ("Modified categories", "modified_categories"),
            ("Deleted categories", "deleted_categories"),
            ("Changed tasks", "changed_tasks"),
            ("Changed tools", "changed_tools"),
            ("Changed local files", "local_files_changed"),
            ("Mainline-diverged records", "mainline_diverged_records"),
        ):
            vals = wt.get(field_key) or []
            if vals:
                lines.append(f"- {field_label}: {', '.join(f'`{v}`' for v in vals)}")
        if wt.get("shared_annotations_changed"):
            lines.append("- Shared annotation matrix: modified")
        if wt.get("shared_config_changed"):
            lines.append("- Shared memory config: modified")
        if wt.get("coverage_issues"):
            lines.append("- Pending/stale annotation coverage issues:")
            for iss in wt["coverage_issues"]:
                lines.append(f"  - {iss}")

        deltas = wt.get("record_deltas") or []
        if not deltas:
            lines.append("- Record deltas: *(none)*")
            continue
        for delta in deltas:
            div_tag = " [MAINLINE DIVERGED]" if delta.get("mainline_diverged") else ""
            lines.extend([
                "",
                f"### [{str(delta['status']).upper()}]{div_tag} `{delta['record_id']}` — {delta['title']}",
                f"- `load_when`: {delta['load_when']}",
                "```diff",
                str(delta["unified_diff"]).rstrip(),
                "```",
            ])
    return "\n".join(lines).rstrip() + "\n"


def _assert_no_client_leases(wt_id: str, wt_path: Path) -> None:
    active_leases = _active_client_leases(wt_path)
    if active_leases:
        raise ValidationError(
            f"refusing to drop practice worktree {wt_id!r} while client session(s) are active: "
            f"{', '.join(active_leases)}"
        )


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
        targets = _iter_worktree_dirs(main_workspace, ids)
        verified_targets: list[tuple[str, Path, str]] = []
        for wt_id, wt_path in targets:
            reg, meta = _verify_managed_worktree(
                main_workspace, wt_id, wt_path, require_expected_branch=not force
            )
            _assert_no_client_leases(wt_id, wt_path)
            expected_branch = str(meta.get("branch") or f"{WORKTREE_BRANCH_PREFIX}{wt_id}")
            if not force:
                summary, _ = _worktree_summary(main_workspace, wt_id, wt_path)
                if (
                    not summary["comparison_complete"]
                    or summary["has_deltas"]
                    or summary["git_dirty"]
                    or int(summary["commits_ahead"]) > 0
                    or int(summary["unpublished_commits"]) > 0
                ):
                    raise ValidationError(
                        f"practice worktree {wt_id!r} has unmerged memory/local deltas, unpublished commits, "
                        "or dirty/unverified files; distill into mainline first or pass --force to discard"
                    )
            verified_targets.append((wt_id, wt_path.resolve(), expected_branch))

        for wt_id, resolved_wt, branch in verified_targets:
            _assert_no_client_leases(wt_id, resolved_wt)
            rm_args = ["worktree", "remove", *(["--force"] if force else []), str(resolved_wt)]
            _git(main_workspace.root, *rm_args, check=True)
            if branch.startswith(WORKTREE_BRANCH_PREFIX):
                ref_chk = _git(
                    main_workspace.root,
                    "show-ref",
                    "--verify",
                    "--quiet",
                    f"refs/heads/{branch}",
                    check=False,
                    no_optional_locks=True,
                )
                if ref_chk.returncode == 0:
                    br_flag = "-D" if force else "-d"
                    _git(main_workspace.root, "branch", br_flag, branch, check=True)
            dropped.append({"id": wt_id, "branch": branch, "path": str(resolved_wt)})

    return {"main_workspace": str(main_workspace.root), "dropped": dropped}
