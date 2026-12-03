"""Immutable published bank snapshots for lock-free reads during working-tree edits."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import time
import uuid

from memory_protocol import DATA_PROTOCOL

from .annotations import coverage_issues, empty_matrix, load_annotation_snapshot, read_matrix
from .errors import ValidationError
from .models import CoverageIssue, MemoryRecord, TaskType
from .parsing import load_records, load_task_types
from .tasking import resolve_task
from .workspace import Workspace, atomic_write_json, atomic_write_text, json_digest, sha256_bytes


PUBLISHED_VERSION = 1
RETIRED_GRACE_GENERATIONS = 8
STALE_STAGE_SECONDS = 300
GLOBAL_ALWAYS_ISSUES = {"pending-always", "stale-always", "orphan-always", "orphan-task"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def matching_task_issues(
    issues: list[CoverageIssue], sharing: str, task: TaskType,
) -> list[CoverageIssue]:
    selected: list[CoverageIssue] = []
    for issue in issues:
        if issue.sharing != sharing:
            continue
        if issue.kind in {"pending-always", "stale-always", "orphan-always"}:
            selected.append(issue)
        elif not task.built_in and issue.task_id == task.id:
            selected.append(issue)
    return selected


def _owned_real_dir(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    try:
        meta = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(meta.st_mode) and stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()


def _verified_published_root(workspace: Workspace) -> Path | None:
    if not _owned_real_dir(workspace.memory_dir) or not _owned_real_dir(workspace.state_dir):
        return None
    published_dir = workspace.state_dir / "published"
    return published_dir if _owned_real_dir(published_dir) else None


def _resolve_generation_link(published_dir: Path, link_path: Path) -> Path | None:
    generations_dir = published_dir / "generations"
    if not _owned_real_dir(generations_dir) or not os.path.lexists(link_path):
        return None
    try:
        link_meta = link_path.lstat()
        if not stat.S_ISLNK(link_meta.st_mode) or link_meta.st_uid != os.getuid():
            return None
        resolved = link_path.resolve(strict=True)
        rel = resolved.relative_to(generations_dir.resolve(strict=True))
    except (OSError, ValueError):
        return None
    if len(rel.parts) != 1 or rel.parts[0].startswith("."):
        return None
    return resolved if _owned_real_dir(resolved) else None


def _atomic_symlink(target: str, link_path: Path, *, published_dir: Path) -> None:
    previous = _resolve_generation_link(published_dir, link_path)
    tmp = link_path.parent / f".link.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link_path)
    finally:
        if os.path.lexists(tmp):
            try:
                tmp.unlink()
            except OSError:
                pass
    current = _resolve_generation_link(published_dir, link_path)
    if previous is not None and previous != current:
        try:
            os.utime(previous, None)
        except OSError:
            pass


def _stage_readonly_bytes(dst: Path, raw: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = dst.parent / f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o400)
        os.replace(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            try:
                tmp.unlink()
            except OSError:
                pass


def _copy_tree_once(src_root: Path, dst_root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    dst_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not src_root.exists():
        return hashes
    for path in sorted(src_root.rglob("*.md")):
        raw = path.read_bytes()
        rel = path.relative_to(src_root)
        _stage_readonly_bytes(dst_root / rel, raw)
        hashes[rel.as_posix()] = sha256_bytes(raw)
    return hashes


def _validate_aliases_bytes(raw: bytes, where: Path) -> None:
    try:
        aliases = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot parse {where}: {exc}") from exc
    if not isinstance(aliases, dict) or set(aliases) != {"version", "ids", "conditions"} or aliases["version"] != 1:
        raise ValidationError(f"invalid record aliases in {where}")
    if not isinstance(aliases["ids"], dict) or not isinstance(aliases["conditions"], dict):
        raise ValidationError(f"invalid record alias mappings in {where}")
    for key, val in aliases["ids"].items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValidationError(f"invalid record alias entry in {where}")
    for key, vals in aliases["conditions"].items():
        if not isinstance(key, str) or not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise ValidationError(f"invalid condition alias entry in {where}")


def _records_always_digest(records: dict[str, MemoryRecord], *, include_local: bool) -> str:
    scoped = {
        rid: rec.content_hash
        for rid, rec in sorted(records.items())
        if include_local or rec.sharing != "local"
    }
    return json_digest(scoped)[:12]


def _compute_bank_source_digest(
    workspace: Workspace,
    records: dict[str, MemoryRecord],
    tasks: dict[str, TaskType],
    matrices: dict[str, dict[str, object]],
    *,
    local_ready: bool,
) -> str:
    category_hashes: dict[str, str] = {}
    if workspace.categories_dir.exists():
        for path in sorted(workspace.categories_dir.rglob("*.md")):
            category_hashes[path.relative_to(workspace.categories_dir).as_posix()] = sha256_bytes(path.read_bytes())
    aliases_path = workspace.memory_dir / "record-aliases.json"
    aliases_hash = sha256_bytes(aliases_path.read_bytes()) if aliases_path.is_file() else ""
    return json_digest({
        "records": {
            rid: rec.content_hash
            for rid, rec in sorted(records.items())
            if local_ready or rec.sharing != "local"
        },
        "tasks": {tid: t.content_hash for tid, t in sorted(tasks.items())},
        "categories": category_hashes,
        "shared_matrix": matrices["shared"],
        "local_matrix": matrices["local"] if local_ready else empty_matrix(),
        "local_ready": local_ready,
        "aliases": aliases_hash,
    })
def _read_generation_manifest(gen_dir: Path) -> dict[str, object] | None:
    manifest_path = gen_dir / "manifest.json"
    try:
        meta = manifest_path.lstat()
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid():
            return None
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or value.get("version") != PUBLISHED_VERSION:
        return None
    return value


def _prune_retired_generations(published_dir: Path) -> None:
    generations_dir = published_dir / "generations"
    if not _owned_real_dir(generations_dir):
        return
    pinned: set[str] = set()
    for top_link in ("current", "current-shared"):
        resolved = _resolve_generation_link(published_dir, published_dir / top_link)
        if resolved is not None:
            pinned.add(resolved.name)
    for subdir in ("tasks", "tasks-shared"):
        tasks_dir = published_dir / subdir
        if _owned_real_dir(tasks_dir):
            for entry in tasks_dir.iterdir():
                resolved = _resolve_generation_link(published_dir, entry)
                if resolved is not None:
                    pinned.add(resolved.name)

    now = time.time()
    retired: list[tuple[float, str, Path]] = []
    for entry in generations_dir.iterdir():
        try:
            meta = entry.lstat()
        except OSError:
            continue
        if meta.st_uid != os.getuid():
            continue
        if entry.name.startswith(".stage-"):
            if now - meta.st_mtime > STALE_STAGE_SECONDS and stat.S_ISDIR(meta.st_mode) and not stat.S_ISLNK(meta.st_mode):
                shutil.rmtree(entry, ignore_errors=True)
            continue
        if entry.name in pinned:
            continue
        if stat.S_ISDIR(meta.st_mode) and not stat.S_ISLNK(meta.st_mode):
            retired.append((meta.st_mtime, entry.name, entry))

    retired.sort(reverse=True)
    for _, _, obsolete in retired[RETIRED_GRACE_GENERATIONS:]:
        shutil.rmtree(obsolete, ignore_errors=True)


def publish_workspace_snapshot_unlocked(workspace: Workspace) -> dict[str, object] | None:
    """Stage exact bytes once, validate staged copy, and atomically publish when `shared` always is clean."""
    if workspace.is_readonly or workspace.is_frozen:
        return None
    if not _owned_real_dir(workspace.memory_dir):
        return None

    published_dir = workspace.state_dir / "published"
    generations_dir = published_dir / "generations"
    tasks_full_dir = published_dir / "tasks"
    tasks_shared_dir = published_dir / "tasks-shared"
    workspace.ensure_private_runtime_directory(generations_dir)
    workspace.ensure_private_runtime_directory(tasks_full_dir)
    workspace.ensure_private_runtime_directory(tasks_shared_dir)

    stage_dir = generations_dir / f".stage-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    stage_mem = stage_dir / ".memory"
    try:
        stage_mem.mkdir(parents=True, mode=0o700)
        (stage_mem / "annotations").mkdir(parents=True, exist_ok=True, mode=0o700)
        _copy_tree_once(workspace.records_dir, stage_mem / "records")
        category_hashes = _copy_tree_once(workspace.categories_dir, stage_mem / "categories")
        _copy_tree_once(workspace.tasks_dir, stage_mem / "task-types")

        shared_mat_src = workspace.matrix_path("shared")
        if not shared_mat_src.is_file():
            shutil.rmtree(stage_dir, ignore_errors=True)
            return None
        _stage_readonly_bytes(stage_mem / "annotations" / "matrix.json", shared_mat_src.read_bytes())

        local_mat_src = workspace.matrix_path("local")
        if local_mat_src.is_file():
            _stage_readonly_bytes(stage_mem / "annotations" / "matrix.local.json", local_mat_src.read_bytes())

        aliases_src = workspace.memory_dir / "record-aliases.json"
        aliases_hash = ""
        if aliases_src.exists():
            aliases_raw = aliases_src.read_bytes()
            _validate_aliases_bytes(aliases_raw, aliases_src)
            _stage_readonly_bytes(stage_mem / "record-aliases.json", aliases_raw)
            aliases_hash = sha256_bytes(aliases_raw)

        # Validate the private staged copy directly; isolate corrupt local files so shared can still publish.
        local_parse_ok = True
        try:
            records = load_records(stage_mem / "records", categories_dir=stage_mem / "categories")
        except ValidationError:
            shutil.rmtree(stage_mem / "records" / "policy" / "local", ignore_errors=True)
            local_parse_ok = False
            records = load_records(stage_mem / "records", categories_dir=stage_mem / "categories")
        tasks = load_task_types(stage_mem / "task-types")
        shared_mat = read_matrix(stage_mem / "annotations" / "matrix.json")
        try:
            local_mat = (
                read_matrix(stage_mem / "annotations" / "matrix.local.json", missing_ok=True)
                if local_parse_ok
                else empty_matrix()
            )
        except ValidationError:
            local_parse_ok = False
            local_mat = empty_matrix()
        matrices = {"shared": shared_mat, "local": local_mat}
        issues = coverage_issues(records, tasks, matrices)
        if any(i.sharing == "shared" and i.kind in GLOBAL_ALWAYS_ISSUES for i in issues):
            shutil.rmtree(stage_dir, ignore_errors=True)
            return None

        local_ready = local_parse_ok and not any(
            i.sharing == "local" and i.kind in GLOBAL_ALWAYS_ISSUES for i in issues
        )
        if not local_ready:
            shutil.rmtree(stage_mem / "records" / "policy" / "local", ignore_errors=True)
            local_mat_staged = stage_mem / "annotations" / "matrix.local.json"
            if local_mat_staged.exists():
                local_mat_staged.unlink()

        ready_shared_tasks: list[str] = []
        ready_full_tasks: list[str] = []
        for task_id, task in sorted(tasks.items()):
            if not matching_task_issues(issues, "shared", task):
                ready_shared_tasks.append(task_id)
                if local_ready and not matching_task_issues(issues, "local", task):
                    ready_full_tasks.append(task_id)

        digest = json_digest({
            "records": {
                rid: rec.content_hash
                for rid, rec in sorted(records.items())
                if local_ready or rec.sharing != "local"
            },
            "tasks": {tid: t.content_hash for tid, t in sorted(tasks.items())},
            "categories": category_hashes,
            "shared_matrix": matrices["shared"],
            "local_matrix": matrices["local"] if local_ready else empty_matrix(),
            "local_ready": local_ready,
            "aliases": aliases_hash,
        })

        active_link = published_dir / ("current" if local_ready else "current-shared")
        current_gen = _resolve_generation_link(published_dir, active_link)
        current_manifest = _read_generation_manifest(current_gen) if current_gen is not None else None
        if current_gen is not None and current_manifest is not None and current_manifest.get("source_digest") == digest:
            gen_id = current_gen.name
            shutil.rmtree(stage_dir, ignore_errors=True)
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            gen_id = f"{stamp}-{digest[:12]}"
            final_dir = generations_dir / gen_id
            if _owned_real_dir(final_dir):
                shutil.rmtree(stage_dir, ignore_errors=True)
            else:
                atomic_write_json(
                    stage_mem / "protocol.json",
                    {"kind": "snapshot", "protocol": DATA_PROTOCOL},
                    mode=0o400,
                )
                atomic_write_text(stage_mem / "FROZEN", "published snapshot\n", mode=0o400)
                manifest = {
                    "version": PUBLISHED_VERSION,
                    "id": gen_id,
                    "published_at": _now(),
                    "source_digest": digest,
                    "local_ready": local_ready,
                    "ready_tasks": ready_full_tasks if local_ready else ready_shared_tasks,
                    "ready_shared_tasks": ready_shared_tasks,
                }
                atomic_write_json(stage_dir / "manifest.json", manifest, mode=0o400)
                os.rename(stage_dir, final_dir)
    except (OSError, ValidationError):
        shutil.rmtree(stage_dir, ignore_errors=True)
        return None
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    _atomic_symlink(f"generations/{gen_id}", published_dir / "current-shared", published_dir=published_dir)
    for task_id in ready_shared_tasks:
        _atomic_symlink(
            f"../generations/{gen_id}",
            tasks_shared_dir / task_id,
            published_dir=published_dir,
        )
    if local_ready:
        _atomic_symlink(f"generations/{gen_id}", published_dir / "current", published_dir=published_dir)
        for task_id in ready_full_tasks:
            _atomic_symlink(
                f"../generations/{gen_id}",
                tasks_full_dir / task_id,
                published_dir=published_dir,
            )

    for links_dir in (tasks_full_dir, tasks_shared_dir):
        for existing in list(links_dir.iterdir()):
            if existing.name not in tasks and not existing.name.startswith(".link."):
                prev = _resolve_generation_link(published_dir, existing)
                try:
                    existing.unlink()
                except OSError:
                    pass
                if prev is not None:
                    try:
                        os.utime(prev, None)
                    except OSError:
                        pass

    _prune_retired_generations(published_dir)
    return {
        "id": gen_id,
        "source_digest": digest,
        "local_ready": local_ready,
        "ready_tasks": ready_full_tasks if local_ready else ready_shared_tasks,
    }


def publish_workspace_snapshot(workspace: Workspace) -> dict[str, object] | None:
    """Acquire `annotation_lock(mutable=True)` and publish a consistent bank snapshot."""
    if workspace.is_readonly or workspace.is_frozen:
        return None
    if not _owned_real_dir(workspace.memory_dir):
        return None
    with workspace.annotation_lock(mutable=True):
        return publish_workspace_snapshot_unlocked(workspace)


def candidate_published_generations(
    workspace: Workspace,
    task_id: str | None = None,
    *,
    include_local: bool = True,
) -> list[Path]:
    """Return verified published generation roots in priority order."""
    published_dir = _verified_published_root(workspace)
    if published_dir is None:
        return []
    candidates: list[Path] = []
    top_links = ("current",) if include_local else ("current-shared", "current")
    task_dirs = ("tasks",) if include_local else ("tasks-shared", "tasks")

    for top_name in top_links:
        resolved = _resolve_generation_link(published_dir, published_dir / top_name)
        if resolved is not None and resolved not in candidates:
            candidates.append(resolved)

    if task_id and "/" not in task_id and task_id not in {".", ".."}:
        for subdir in task_dirs:
            pinned = _resolve_generation_link(published_dir, published_dir / subdir / task_id)
            if pinned is not None and pinned not in candidates:
                candidates.append(pinned)
    elif task_id is None:
        for subdir in task_dirs:
            tdir = published_dir / subdir
            if _owned_real_dir(tdir):
                for entry in sorted(tdir.iterdir(), key=lambda p: p.name):
                    pinned = _resolve_generation_link(published_dir, entry)
                    if pinned is not None and pinned not in candidates:
                        candidates.append(pinned)
    return candidates


def _load_generation_data(
    gen_dir: Path,
) -> tuple[dict[str, MemoryRecord], dict[str, TaskType], dict[str, dict[str, object]]]:
    mem_dir = gen_dir / ".memory"
    records = load_records(mem_dir / "records", categories_dir=mem_dir / "categories")
    tasks = load_task_types(mem_dir / "task-types")
    matrices = {
        "shared": read_matrix(mem_dir / "annotations" / "matrix.json"),
        "local": read_matrix(mem_dir / "annotations" / "matrix.local.json", missing_ok=True),
    }
    return records, tasks, matrices


def load_task_types_with_published_fallback(workspace: Workspace) -> dict[str, TaskType]:
    """Load standard task definitions, filling in missing or mid-edit tasks from published snapshots."""
    merged: dict[str, TaskType] = {}
    live_err: ValidationError | None = None
    try:
        merged.update(load_task_types(workspace.tasks_dir))
    except ValidationError as exc:
        live_err = exc

    for gen_dir in candidate_published_generations(workspace, include_local=False):
        try:
            published_tasks = load_task_types(gen_dir / ".memory" / "task-types")
        except ValidationError:
            continue
        for tid, task in published_tasks.items():
            merged.setdefault(tid, task)
        if live_err is not None:
            live_err = None
            break

    if live_err is not None:
        raise live_err
    return merged


def resolve_snapshot_for_task(
    workspace: Workspace,
    task_id: str,
    *,
    include_local: bool = True,
    use_published: bool = False,
    allow_publish: bool = True,
) -> tuple[dict[str, MemoryRecord], dict[str, TaskType], dict[str, dict[str, object]], TaskType, str | None]:
    """Load clean working-tree state, or fall back to an immutable published snapshot when `use_published`."""
    live_error: ValidationError | None = None
    try:
        records, standard_tasks, matrices = load_annotation_snapshot(workspace)
        aliases_path = workspace.memory_dir / "record-aliases.json"
        if aliases_path.exists():
            _validate_aliases_bytes(aliases_path.read_bytes(), aliases_path)
        task = resolve_task(task_id, standard_tasks)
        issues = coverage_issues(records, standard_tasks, matrices)
        relevant: list[CoverageIssue] = []
        for sharing in ("shared", "local"):
            if sharing == "local" and not include_local:
                continue
            relevant.extend(matching_task_issues(issues, sharing, task))
        if not relevant:
            gen_id: str | None = None
            if allow_publish and not workspace.is_readonly and not workspace.is_frozen:
                try:
                    info = publish_workspace_snapshot(workspace)
                    if (
                        isinstance(info, dict)
                        and isinstance(info.get("id"), str)
                        and (not include_local or bool(info.get("local_ready", False)))
                    ):
                        gen_id = info["id"]
                except ValidationError:
                    pass
            if gen_id is None and use_published:
                local_global_ok = not any(
                    i.sharing == "local" and i.kind in GLOBAL_ALWAYS_ISSUES for i in issues
                )
                target_local_ready = local_global_ok if include_local else False
                live_digest = _compute_bank_source_digest(
                    workspace, records, standard_tasks, matrices, local_ready=local_global_ok,
                )
                live_shared_digest = _compute_bank_source_digest(
                    workspace, records, standard_tasks, matrices, local_ready=False,
                )
                for cand in candidate_published_generations(workspace, task_id, include_local=include_local):
                    manifest = _read_generation_manifest(cand)
                    if manifest is None or (include_local and not manifest.get("local_ready", False)):
                        continue
                    expected = live_digest if manifest.get("local_ready", False) else live_shared_digest
                    if not target_local_ready or manifest.get("local_ready", False):
                        if manifest.get("source_digest") == expected:
                            gen_id = cand.name
                            break
            if gen_id is not None and use_published:
                gen_dir = workspace.state_dir / "published" / "generations" / gen_id
                if _owned_real_dir(gen_dir):
                    try:
                        p_records, p_tasks, p_matrices = _load_generation_data(gen_dir)
                        p_task = resolve_task(task_id, p_tasks)
                        p_issues = coverage_issues(p_records, p_tasks, p_matrices)
                        p_rel: list[CoverageIssue] = []
                        for sharing in ("shared", "local"):
                            if sharing == "local" and not include_local:
                                continue
                            p_rel.extend(matching_task_issues(p_issues, sharing, p_task))
                        if not p_rel:
                            return p_records, p_tasks, p_matrices, p_task, gen_id
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
                        pass
                gen_id = None
            if gen_id is None and use_published:
                gen_id = f"live-{_records_always_digest(records, include_local=include_local)}"
            return records, standard_tasks, matrices, task, gen_id
        details = "\n".join(f"- {issue.describe()}" for issue in relevant)
        live_error = ValidationError(
            "task rendering requires complete fresh annotations; run the launch preflight:\n"
            + details
        )
    except (OSError, ValidationError) as exc:
        live_error = exc if isinstance(exc, ValidationError) else ValidationError(str(exc))

    if not use_published:
        assert live_error is not None
        raise live_error

    for gen_dir in candidate_published_generations(workspace, task_id, include_local=include_local):
        manifest = _read_generation_manifest(gen_dir)
        if manifest is None:
            continue
        if include_local and not manifest.get("local_ready", False):
            continue
        try:
            p_records, p_tasks, p_matrices = _load_generation_data(gen_dir)
            p_task = resolve_task(task_id, p_tasks)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
            continue
        p_issues = coverage_issues(p_records, p_tasks, p_matrices)
        p_relevant: list[CoverageIssue] = []
        for sharing in ("shared", "local"):
            if sharing == "local" and not include_local:
                continue
            p_relevant.extend(matching_task_issues(p_issues, sharing, p_task))
        if not p_relevant:
            return p_records, p_tasks, p_matrices, p_task, gen_dir.name

    assert live_error is not None
    raise live_error
