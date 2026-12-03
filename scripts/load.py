#!/usr/bin/env python3
"""Read full memory records by exact load_when, full dotted record ID, or stable short ID."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

# Keep portable/snapshot invocations strictly write-free (never emit lib/__pycache__/*.pyc)
sys.dont_write_bytecode = True

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FRAMEWORK_ROOT / "lib"))
from memory_protocol import (  # noqa: E402
    bank_manifest, discover_workspace, framework_manifest, validate_record_metadata,
)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    off = 0
    while off < len(view):
        written = os.write(fd, view[off:])
        if written <= 0:
            raise OSError("short zero write to usage log")
        off += written


def _record_load_usage(
    workspace: Path,
    manifest: dict,
    *,
    mode: str,
    query: str,
    matched_ids: list[str],
    matched_keys: list[str],
    matched_bytes: int,
    matched_bytes_by_id: dict[str, int],
    matched_sharing_by_id: dict[str, str],
    hit: bool,
) -> None:
    """Best-effort passive load telemetry in `.memory/state/usage.jsonl` (banks only, symlink-safe, zero snapshot writes)."""
    if os.environ.get("MEMORY_STATS_DISABLE") == "1":
        return
    if (os.environ.get("MEMORY_MODE") or "").strip() == "readonly":
        return
    if manifest.get("kind") != "bank":
        return
    mem_dir = workspace / ".memory"
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return
    frozen = mem_dir / "FROZEN"
    if frozen.exists() or frozen.is_symlink():
        return
    try:
        import fcntl
    except ImportError:
        return
    try:
        state_dir = mem_dir / "state"
        if state_dir.is_symlink():
            return
        if not state_dir.exists():
            os.mkdir(state_dir, 0o700)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        state_fd = os.open(str(state_dir), dir_flags)
        try:
            if not stat.S_ISDIR(os.fstat(state_fd).st_mode):
                return
            sess = (os.environ.get("MEMORY_SESSION_ID") or "").strip()[:128]
            now = time.time()
            event: dict[str, object] = {
                "kind": "load",
                "ts": datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "epoch": round(now, 3),
                "mode": mode,
                "query_hash": hashlib.sha256(query.encode("utf-8", errors="replace")).hexdigest()[:12],
                "hit": bool(hit),
                "matched_ids": matched_ids,
                "matched_keys": matched_keys,
                "matched_bytes": int(matched_bytes),
                "matched_bytes_by_id": matched_bytes_by_id,
                "matched_sharing_by_id": matched_sharing_by_id,
                "client": (os.environ.get("MEMORY_CLIENT") or "").strip(),
                "task": (os.environ.get("MEMORY_TASK") or "").strip(),
                "session": sess,
            }
            if not hit:
                event["query_preview"] = query[:80]
            line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            fd_lock = os.open(".usage.lock", os.O_CREAT | os.O_RDWR | nofollow, 0o600, dir_fd=state_fd)
            try:
                if not stat.S_ISREG(os.fstat(fd_lock).st_mode):
                    return
                fcntl.flock(fd_lock, fcntl.LOCK_EX)
                try:
                    fd_log = os.open(
                        "usage.jsonl",
                        os.O_CREAT | os.O_APPEND | os.O_WRONLY | nofollow,
                        0o600,
                        dir_fd=state_fd,
                    )
                    try:
                        if not stat.S_ISREG(os.fstat(fd_log).st_mode):
                            return
                        _write_all_fd(fd_log, line)
                    finally:
                        os.close(fd_log)
                finally:
                    fcntl.flock(fd_lock, fcntl.LOCK_UN)
            finally:
                os.close(fd_lock)
        finally:
            os.close(state_fd)
    except OSError:
        return


def record_key(record_id: str) -> str:
    # Shared wire format with rendering.py: hash the immutable ID, not content.
    return hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:12]


def _owned_real_dir(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    try:
        meta = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(meta.st_mode) and stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()


def _records_digest(entries: list[tuple[Path, bool, bytes, str, dict[str, object]]]) -> str:
    scoped = {str(meta["id"]): hashlib.sha256(raw).hexdigest() for _, _, raw, _, meta in entries}
    canonical = json.dumps(scoped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
def _verified_published_dir(mem_dir: Path) -> Path | None:
    if not _owned_real_dir(mem_dir) or not _owned_real_dir(mem_dir / "state"):
        return None
    published_dir = mem_dir / "state" / "published"
    return published_dir if _owned_real_dir(published_dir) else None


def _resolve_published_gen(published_dir: Path, link_path: Path) -> Path | None:
    generations_dir = published_dir / "generations"
    if not _owned_real_dir(generations_dir) or not os.path.lexists(link_path):
        return None
    try:
        meta = link_path.lstat()
        if not stat.S_ISLNK(meta.st_mode) or meta.st_uid != os.getuid():
            return None
        resolved = link_path.resolve(strict=True)
        rel = resolved.relative_to(generations_dir.resolve(strict=True))
    except (OSError, ValueError):
        return None
    if len(rel.parts) != 1 or rel.parts[0].startswith("."):
        return None
    return resolved if _owned_real_dir(resolved) else None


def _resolve_named_generation(mem_dir: Path, generation: str, *, exclude_local: bool) -> Path | None:
    if not generation or "/" in generation or generation in {".", ".."} or generation.startswith("."):
        return None
    published_dir = _verified_published_dir(mem_dir)
    if published_dir is None:
        return None
    generations_dir = published_dir / "generations"
    if not _owned_real_dir(generations_dir):
        return None
    gen_dir = generations_dir / generation
    if not _owned_real_dir(gen_dir) or not _owned_real_dir(gen_dir / ".memory"):
        return None
    try:
        manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        return None
    if not exclude_local and not manifest.get("local_ready", False):
        return None
    return gen_dir / ".memory"


def _published_bank_dirs(mem_dir: Path, *, exclude_local: bool) -> list[Path]:
    published_dir = _verified_published_dir(mem_dir)
    if published_dir is None:
        return []
    candidates: list[Path] = []
    top_links = ("current-shared", "current") if exclude_local else ("current",)
    task_subdirs = ("tasks-shared", "tasks") if exclude_local else ("tasks",)
    for top_name in top_links:
        resolved = _resolve_published_gen(published_dir, published_dir / top_name)
        if resolved is not None and resolved not in candidates:
            candidates.append(resolved)
    for subdir in task_subdirs:
        tasks_dir = published_dir / subdir
        if _owned_real_dir(tasks_dir):
            for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
                pinned = _resolve_published_gen(published_dir, entry)
                if pinned is not None and pinned not in candidates:
                    candidates.append(pinned)
    valid: list[Path] = []
    for gen_dir in candidates:
        try:
            manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            continue
        if not exclude_local and not manifest.get("local_ready", False):
            continue
        if _owned_real_dir(gen_dir / ".memory"):
            valid.append(gen_dir / ".memory")
    return valid


def _parse_aliases(mem_dir: Path) -> dict[str, object]:
    aliases_path = mem_dir / "record-aliases.json"
    aliases = json.loads(aliases_path.read_text(encoding="utf-8")) if aliases_path.exists() else {
        "version": 1, "ids": {}, "conditions": {},
    }
    if not isinstance(aliases, dict) or set(aliases) != {"version", "ids", "conditions"} or aliases["version"] != 1:
        raise ValueError("invalid record aliases")
    if not isinstance(aliases["ids"], dict) or not isinstance(aliases["conditions"], dict):
        raise ValueError("invalid record alias mappings")
    for k, v in aliases["ids"].items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("invalid record alias entry")
    for k, vals in aliases["conditions"].items():
        if not isinstance(k, str) or not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise ValueError("invalid condition alias entry")
    return aliases


def _format_matches_from_entries(
    entries: list[tuple[Path, bool, bytes, str, dict[str, object]]],
    records_dir: Path,
    canonical_records_dir: Path,
    aliases: dict[str, object],
    condition: str | None,
    *,
    short_id: str | None,
) -> tuple[list[str], list[str], list[str], dict[str, int], dict[str, str]]:
    ids_map: dict[str, str] = aliases["ids"]  # type: ignore[assignment]
    cond_map: dict[str, list[str]] = aliases["conditions"]  # type: ignore[assignment]
    alias_target = ids_map.get(short_id) if short_id is not None else None
    condition_targets = (
        cond_map.get(hashlib.sha256(condition.encode()).hexdigest(), [])
        if condition is not None
        else []
    )
    matches: list[str] = []
    matched_ids: list[str] = []
    matched_keys: list[str] = []
    matched_bytes_by_id: dict[str, int] = {}
    matched_sharing_by_id: dict[str, str] = {}
    for path, is_local, raw, source, metadata in entries:
        record_id = str(metadata["id"])
        key = record_key(record_id)
        matched = (
            (key == short_id or record_id == short_id or record_id == alias_target)
            if short_id is not None
            else (metadata.get("load_when") == condition or record_id in condition_targets)
        )
        if matched:
            display_path = canonical_records_dir / path.relative_to(records_dir)
            block = (
                f"Short ID: {key}\n"
                f"Source: {display_path}\n"
                f"Content SHA-256: {hashlib.sha256(raw).hexdigest()}\n\n{source.rstrip()}"
            )
            matched_ids.append(record_id)
            matched_keys.append(key)
            matched_bytes_by_id[record_id] = len(block.encode("utf-8"))
            matched_sharing_by_id[record_id] = "local" if is_local else "shared"
            matches.append(block)
    return matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id


def _read_bank_entries(
    records: Path, *, exclude_local: bool,
) -> list[tuple[Path, bool, bytes, str, dict[str, object]]]:
    entries: list[tuple[Path, bool, bytes, str, dict[str, object]]] = []
    for path in sorted(records.rglob("*.md")):
        is_local = path.parent == records / "policy" / "local"
        if exclude_local and is_local:
            continue
        raw = path.read_bytes()
        source = raw.decode("utf-8")
        lines = source.splitlines()
        if not lines or lines[0] != "+++":
            raise ValueError(f"{path}: missing TOML frontmatter")
        try:
            end = lines.index("+++", 1)
        except ValueError as exc:
            raise ValueError(f"{path}: unclosed TOML frontmatter") from exc
        metadata = tomllib.loads("\n".join(lines[1:end]))
        validate_record_metadata(metadata, path, records)
        if not "\n".join(lines[end + 1:]).strip():
            raise ValueError(f"{path}: Markdown body is empty")
        record_id = metadata.get("id")
        if not isinstance(record_id, str) or not record_id:
            raise ValueError(f"{path}: missing record ID")
        entries.append((path, is_local, raw, source, metadata))
    return entries


def _scan_bank_matches(
    mem_dir: Path,
    canonical_records_dir: Path,
    condition: str | None,
    *,
    short_id: str | None,
    exclude_local: bool,
) -> tuple[list[str], list[str], list[str], dict[str, int], dict[str, str]]:
    records = mem_dir / "records"
    aliases = _parse_aliases(mem_dir)
    entries = _read_bank_entries(records, exclude_local=exclude_local)
    return _format_matches_from_entries(
        entries, records, canonical_records_dir, aliases, condition, short_id=short_id,
    )


def _try_scan_clean_live_bank(
    mem_dir: Path,
    canonical_records_dir: Path,
    condition: str | None,
    *,
    short_id: str | None,
    exclude_local: bool,
    has_published_dir: bool,
) -> tuple[str, tuple[list[str], list[str], list[str], dict[str, int], dict[str, str]] | None]:
    """Single-pass read + hash check on live bank (`'untracked'`, `'clean'`, or `'dirty'`)."""
    records = mem_dir / "records"
    if not records.is_dir():
        return "dirty", None
    try:
        shared_matrix = json.loads((mem_dir / "annotations" / "matrix.json").read_text(encoding="utf-8"))
        local_path = mem_dir / "annotations" / "matrix.local.json"
        local_matrix = (
            json.loads(local_path.read_text(encoding="utf-8"))
            if (not exclude_local and local_path.exists())
            else {"always": {}, "tasks": {}}
        )
    except (OSError, UnicodeDecodeError, ValueError):
        return "dirty", None
    if not isinstance(shared_matrix, dict) or not isinstance(local_matrix, dict):
        return "dirty", None
    shared_always = shared_matrix.get("always")
    local_always = local_matrix.get("always")
    shared_tasks = shared_matrix.get("tasks")
    local_tasks = local_matrix.get("tasks")
    if not all(isinstance(x, dict) for x in (shared_always, local_always, shared_tasks, local_tasks)):
        return "dirty", None

    unannotated_bank = (
        not has_published_dir
        and not shared_always
        and not local_always
        and not shared_tasks
        and not local_tasks
    )
    if unannotated_bank:
        return "untracked", None

    try:
        aliases = _parse_aliases(mem_dir)
        entries = _read_bank_entries(records, exclude_local=exclude_local)
    except (OSError, UnicodeDecodeError, ValueError):
        return "dirty", None

    seen_shared: set[str] = set()
    seen_local: set[str] = set()
    for _, is_local, raw, _, metadata in entries:
        record_id = str(metadata["id"])
        content_hash = hashlib.sha256(raw).hexdigest()
        table = local_always if is_local else shared_always
        assert isinstance(table, dict)
        cell = table.get(record_id)
        if not isinstance(cell, dict) or cell.get("record_hash") != content_hash:
            return "dirty", None
        (seen_local if is_local else seen_shared).add(record_id)

    assert isinstance(shared_always, dict) and isinstance(local_always, dict)
    if seen_shared != set(shared_always):
        return "dirty", None
    if not exclude_local and seen_local != set(local_always):
        return "dirty", None

    return "clean", _format_matches_from_entries(
        entries, records, canonical_records_dir, aliases, condition, short_id=short_id,
    )


def load_matches(
    workspace: Path, condition: str | None = None, *,
    short_id: str | None = None, exclude_local: bool = False,
    generation: str | None = None,
) -> str:
    if (condition is None) == (short_id is None):
        raise ValueError("provide exactly one condition or short ID")
    manifest = bank_manifest(workspace, snapshot_ok=True)
    live_mem = workspace / ".memory"
    canonical_records = live_mem / "records"
    if not live_mem.is_dir():
        raise ValueError(f"workspace has no .memory directory: {workspace}")

    matches: list[str] = []
    matched_ids: list[str] = []
    matched_keys: list[str] = []
    matched_bytes_by_id: dict[str, int] = {}
    matched_sharing_by_id: dict[str, str] = {}

    if manifest.get("kind") != "bank":
        matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = _scan_bank_matches(
            live_mem, canonical_records, condition, short_id=short_id, exclude_local=exclude_local,
        )
    elif generation is not None:
        if generation.startswith("live-"):
            expected_digest = generation.removeprefix("live-")
            live_state, _ = _try_scan_clean_live_bank(
                live_mem,
                canonical_records,
                condition,
                short_id=short_id,
                exclude_local=exclude_local,
                has_published_dir=_verified_published_dir(live_mem) is not None,
            )
            matched_source = False
            if live_state in {"clean", "untracked"}:
                entries = _read_bank_entries(canonical_records, exclude_local=exclude_local)
                if _records_digest(entries) == expected_digest:
                    aliases = _parse_aliases(live_mem)
                    matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = (
                        _format_matches_from_entries(
                            entries, canonical_records, canonical_records, aliases, condition, short_id=short_id,
                        )
                    )
                    matched_source = True
            if not matched_source:
                for candidate_mem in _published_bank_dirs(live_mem, exclude_local=exclude_local):
                    try:
                        entries = _read_bank_entries(candidate_mem / "records", exclude_local=exclude_local)
                        if _records_digest(entries) != expected_digest:
                            continue
                        aliases = _parse_aliases(candidate_mem)
                        matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = (
                            _format_matches_from_entries(
                                entries,
                                candidate_mem / "records",
                                canonical_records,
                                aliases,
                                condition,
                                short_id=short_id,
                            )
                        )
                        matched_source = True
                        break
                    except (OSError, UnicodeDecodeError, ValueError):
                        continue
            if not matched_source:
                raise ValueError(
                    f"bound memory snapshot {generation!r} is no longer available; refresh workspace memory"
                )
        else:
            named_mem = _resolve_named_generation(live_mem, generation, exclude_local=exclude_local)
            if named_mem is None:
                raise ValueError(
                    f"published generation {generation!r} is unavailable or ineligible; refresh workspace memory"
                )
            matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = _scan_bank_matches(
                named_mem, canonical_records, condition, short_id=short_id, exclude_local=exclude_local,
            )
    else:
        has_pub_dir = _verified_published_dir(live_mem) is not None
        published_mems = _published_bank_dirs(live_mem, exclude_local=exclude_local)
        live_state, live_result = _try_scan_clean_live_bank(
            live_mem,
            canonical_records,
            condition,
            short_id=short_id,
            exclude_local=exclude_local,
            has_published_dir=has_pub_dir,
        )
        if live_state == "untracked":
            matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = _scan_bank_matches(
                live_mem, canonical_records, condition, short_id=short_id, exclude_local=exclude_local,
            )
        elif live_state == "clean":
            assert live_result is not None
            matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = live_result
            if not matches:
                for candidate_mem in published_mems:
                    try:
                        cand_res = _scan_bank_matches(
                            candidate_mem,
                            canonical_records,
                            condition,
                            short_id=short_id,
                            exclude_local=exclude_local,
                        )
                    except (OSError, UnicodeDecodeError, ValueError):
                        continue
                    if cand_res[0]:
                        matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = cand_res
                        break
        else:
            if not published_mems:
                raise ValueError(
                    "workspace memory has unsubmitted changes and no eligible published snapshot; "
                    "run preflight or update submit first"
                )
            for candidate_mem in published_mems:
                try:
                    cand_res = _scan_bank_matches(
                        candidate_mem,
                        canonical_records,
                        condition,
                        short_id=short_id,
                        exclude_local=exclude_local,
                    )
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if cand_res[0]:
                    matches, matched_ids, matched_keys, matched_bytes_by_id, matched_sharing_by_id = cand_res
                    break
    mode = "id" if short_id is not None else "condition"
    query = short_id if short_id is not None else (condition or "")
    if short_id is not None and len(matches) > 1:
        raise ValueError(f"record ID collision {short_id}; refusing ambiguous lookup")
    if not matches:
        _record_load_usage(
            workspace,
            manifest,
            mode=mode,
            query=query,
            matched_ids=[],
            matched_keys=[],
            matched_bytes=0,
            matched_bytes_by_id={},
            matched_sharing_by_id={},
            hit=False,
        )
        if short_id is not None:
            raise ValueError(
                f"no record matches ID {short_id!r}; pass either its full dotted record ID "
                f"or the 12-char short ID from its heading"
            )
        raise ValueError(
            "no records match this exact load_when; copy the complete condition from "
            "the current catalog (without its bullet), including punctuation"
        )
    out = "\n\n---\n\n".join(matches) + "\n"
    _record_load_usage(
        workspace,
        manifest,
        mode=mode,
        query=query,
        matched_ids=matched_ids,
        matched_keys=matched_keys,
        matched_bytes=len(out.encode("utf-8")),
        matched_bytes_by_id=matched_bytes_by_id,
        matched_sharing_by_id=matched_sharing_by_id,
        hit=True,
    )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("condition", nargs="?", help="exact load_when text")
    parser.add_argument("--stdin", action="store_true", help="read the condition from stdin")
    parser.add_argument("--id", dest="short_id", help="full dotted record ID or 12-char stable short ID")
    parser.add_argument("--workspace", type=Path, help="data workspace root")
    parser.add_argument("--generation", default=None, help="pinned published generation ID")
    parser.add_argument("--exclude-local", action="store_true")
    args = parser.parse_args(argv)
    if sum((args.stdin, args.condition is not None, args.short_id is not None)) != 1:
        parser.error("provide exactly one of condition, --stdin or --id")
    condition = sys.stdin.read().removesuffix("\n").removesuffix("\r") if args.stdin else args.condition
    if args.short_id is None and (not condition or "\n" in condition or "\r" in condition):
        parser.error("condition must be one non-empty line")
    try:
        framework = framework_manifest(FRAMEWORK_ROOT, reader_ok=True)
        root = args.workspace
        if root is None and framework["kind"] == "memory-reader":
            root = FRAMEWORK_ROOT.parent
        root = discover_workspace(root, framework_root=FRAMEWORK_ROOT)
        output = load_matches(
            root, condition,
            short_id=args.short_id, exclude_local=args.exclude_local,
            generation=args.generation,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
