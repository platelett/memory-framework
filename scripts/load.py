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


def load_matches(
    workspace: Path, condition: str | None = None, *,
    short_id: str | None = None, exclude_local: bool = False,
) -> str:
    if (condition is None) == (short_id is None):
        raise ValueError("provide exactly one condition or short ID")
    manifest = bank_manifest(workspace, snapshot_ok=True)
    records = workspace / ".memory" / "records"
    if not (workspace / ".memory").is_dir():
        raise ValueError(f"workspace has no .memory directory: {workspace}")
    aliases_path = workspace / ".memory" / "record-aliases.json"
    aliases = json.loads(aliases_path.read_text()) if aliases_path.exists() else {"version": 1, "ids": {}, "conditions": {}}
    if not isinstance(aliases, dict) or set(aliases) != {"version", "ids", "conditions"} or aliases["version"] != 1:
        raise ValueError("invalid record aliases")
    if not isinstance(aliases["ids"], dict) or not isinstance(aliases["conditions"], dict):
        raise ValueError("invalid record alias mappings")
    alias_target = aliases["ids"].get(short_id) if short_id is not None else None
    condition_targets = aliases["conditions"].get(hashlib.sha256(condition.encode()).hexdigest(), []) if condition is not None else []
    matches: list[str] = []
    matched_ids: list[str] = []
    matched_keys: list[str] = []
    matched_bytes_by_id: dict[str, int] = {}
    matched_sharing_by_id: dict[str, str] = {}
    for path in sorted(records.glob("*/*/*.md")):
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
        key = record_key(record_id)
        matched = (
            (key == short_id or record_id == short_id or record_id == alias_target)
            if short_id is not None
            else (metadata.get("load_when") == condition or record_id in condition_targets)
        )
        if matched:
            block = (
                f"Short ID: {key}\n"
                f"Source: {path}\n"
                f"Content SHA-256: {hashlib.sha256(raw).hexdigest()}\n\n{source.rstrip()}"
            )
            matched_ids.append(record_id)
            matched_keys.append(key)
            matched_bytes_by_id[record_id] = len(block.encode("utf-8"))
            matched_sharing_by_id[record_id] = "local" if is_local else "shared"
            matches.append(block)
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
        )
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
