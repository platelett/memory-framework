"""Lightweight passive usage telemetry and aggregation for workspace memory banks."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .annotations import fresh_always_label, fresh_task_label, load_annotation_snapshot
from .tasking import resolve_task
from .workspace import Workspace


USAGE_LOG_NAME = "usage.jsonl"
USAGE_LOCK_NAME = ".usage.lock"


def _utc_iso(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_key(record_id: str) -> str:
    return hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:12]


def usage_log_path(workspace: Workspace) -> Path:
    return workspace.state_dir / USAGE_LOG_NAME


def _detect_session_id() -> str:
    return (os.environ.get("MEMORY_SESSION_ID") or "").strip()[:128]


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    off = 0
    while off < len(view):
        written = os.write(fd, view[off:])
        if written <= 0:
            raise OSError("short zero write to usage log")
        off += written


def _open_real_state_dir_fd(workspace: Workspace, *, create: bool) -> int | None:
    """Open `.memory/state` strictly without following symlinks on `.memory` or `state`."""
    mem_dir = workspace.memory_dir
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return None
    state_dir = workspace.state_dir
    if state_dir.is_symlink():
        return None
    if not state_dir.exists():
        if not create:
            return None
        os.mkdir(state_dir, 0o700)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(state_dir), flags)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def append_usage_event(workspace: Workspace, event: dict[str, Any]) -> None:
    """Best-effort, symlink-safe, flock-serialized append to gitignored `.memory/state/usage.jsonl`."""
    if os.environ.get("MEMORY_STATS_DISABLE") == "1":
        return
    if (os.environ.get("MEMORY_MODE") or "").strip() == "readonly":
        return
    if workspace.bank_manifest.get("kind") != "bank":
        return
    if any(s.exists() or s.is_symlink() for s in workspace.freeze_sentinels):
        return
    try:
        import fcntl
    except ImportError:
        return
    try:
        state_fd = _open_real_state_dir_fd(workspace, create=True)
        if state_fd is None:
            return
        try:
            line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            fd_lock = os.open(USAGE_LOCK_NAME, os.O_CREAT | os.O_RDWR | nofollow, 0o600, dir_fd=state_fd)
            try:
                if not stat.S_ISREG(os.fstat(fd_lock).st_mode):
                    return
                fcntl.flock(fd_lock, fcntl.LOCK_EX)
                try:
                    fd_log = os.open(
                        USAGE_LOG_NAME,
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


def record_render_event(
    workspace: Workspace,
    task_id: str,
    *,
    loaded_ids: list[str],
    lazy_ids: list[str],
    metrics: dict[str, Any],
) -> None:
    now = time.time()
    append_usage_event(
        workspace,
        {
            "kind": "render",
            "ts": _utc_iso(now),
            "epoch": round(now, 3),
            "task": task_id,
            "client": (os.environ.get("MEMORY_CLIENT") or "").strip(),
            "session": _detect_session_id(),
            "loaded_count": len(loaded_ids),
            "lazy_count": len(lazy_ids),
            "eager_bytes": int(metrics.get("eager_bytes") or 0),
            "lazy_bytes": int(metrics.get("lazy_bytes") or 0),
            "total_bytes": int(metrics.get("total_bytes") or 0),
        },
    )


def _iter_usage_events(workspace: Workspace, *, min_epoch: float | None = None) -> list[dict[str, Any]]:
    state_fd = _open_real_state_dir_fd(workspace, create=False)
    if state_fd is None:
        return []
    raw = ""
    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd_log = os.open(USAGE_LOG_NAME, os.O_RDONLY | nofollow, dir_fd=state_fd)
        except OSError:
            return []
        try:
            if not stat.S_ISREG(os.fstat(fd_log).st_mode):
                return []
            with os.fdopen(fd_log, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
        except OSError:
            return []
    finally:
        os.close(state_fd)

    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if min_epoch is not None:
            ep = ev.get("epoch")
            if not isinstance(ep, (int, float)) or float(ep) < min_epoch:
                continue
        events.append(ev)
    return events


def _load_id_aliases(workspace: Workspace) -> dict[str, str]:
    ap = workspace.memory_dir / "record-aliases.json"
    if not ap.is_file() or ap.is_symlink():
        return {}
    try:
        data = json.loads(ap.read_text(encoding="utf-8"))
        ids = data.get("ids") if isinstance(data, dict) else None
        if isinstance(ids, dict):
            return {str(k): str(v) for k, v in ids.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        pass
    return {}


def _task_dispositions(
    workspace: Workspace,
    task_id: str | None,
    *,
    include_local: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    records, standard_tasks, matrices = load_annotation_snapshot(workspace)
    filtered = {
        rid: rec
        for rid, rec in records.items()
        if include_local or rec.sharing == "shared"
    }
    dispositions: dict[str, str] = {}
    if task_id is None:
        return filtered, dispositions
    task = resolve_task(task_id, standard_tasks)
    for rid, rec in sorted(filtered.items()):
        matrix = matrices[rec.sharing]
        al = fresh_always_label(matrix, rec)
        if al == "always":
            dispositions[rid] = "always"
        elif task.id == "all-eager":
            dispositions[rid] = "eager"
        elif task.id == "all-lazy":
            dispositions[rid] = "lazy"
        else:
            tl = fresh_task_label(matrix, task, rec)
            dispositions[rid] = tl if tl in ("eager", "lazy") else "pending"
    return filtered, dispositions


def summarize_usage_stats(
    workspace: Workspace,
    *,
    task_id: str | None = None,
    since_days: float | None = None,
    promote_threshold: int = 3,
    include_local: bool = True,
) -> dict[str, Any]:
    """Aggregate load hits, misses, in-session reloads (compaction signal), renders, and promotion candidates."""
    min_epoch = (time.time() - float(since_days) * 86400.0) if (since_days is not None and since_days > 0) else None
    events = _iter_usage_events(workspace, min_epoch=min_epoch)
    records_map, dispositions = _task_dispositions(workspace, task_id, include_local=include_local)
    id_aliases = _load_id_aliases(workspace)

    def _canonical_id(raw_id: str) -> str:
        cur = raw_id
        for _ in range(8):
            nxt = id_aliases.get(cur) or id_aliases.get(_record_key(cur))
            if not nxt or nxt == cur:
                break
            cur = nxt
        return cur

    def _is_local_id(rid: str, sharing_map: dict[str, Any]) -> bool:
        if str(sharing_map.get(rid) or "") == "local":
            return True
        if rid.startswith("policy.local."):
            return True
        rec = records_map.get(rid)
        return bool(rec is not None and rec.sharing == "local")

    total_loads = 0
    hits = 0
    misses = 0
    total_renders = 0
    renders_by_task: Counter[str] = Counter()
    loads_by_mode: Counter[str] = Counter()
    loads_by_client: Counter[str] = Counter()
    miss_by_mode: Counter[str] = Counter()
    recent_misses: list[dict[str, Any]] = []
    all_sessions: set[str] = set()

    load_counts: Counter[str] = Counter()
    reload_counts: Counter[str] = Counter()
    bytes_by_record: Counter[str] = Counter()
    sessions_by_record: dict[str, set[str]] = {}
    last_loaded: dict[str, str] = {}
    session_seen: Counter[tuple[str, str]] = Counter()

    for ev in events:
        kind = str(ev.get("kind") or "")
        ev_task = str(ev.get("task") or "").strip()
        # Strict task filtering BEFORE counting sessions, renders, hits, or misses
        if task_id is not None and ev_task != task_id:
            continue
        sess = str(ev.get("session") or "").strip()
        if kind == "render":
            if sess:
                all_sessions.add(sess)
            total_renders += 1
            if ev_task:
                renders_by_task[ev_task] += 1
            continue
        if kind != "load":
            continue

        sharing_map = ev.get("matched_sharing_by_id") if isinstance(ev.get("matched_sharing_by_id"), dict) else {}
        per_id_bytes_raw = ev.get("matched_bytes_by_id") if isinstance(ev.get("matched_bytes_by_id"), dict) else {}

        if ev.get("hit") is True:
            raw_matched = [str(x) for x in (ev.get("matched_ids") or []) if x]
            kept_pairs: list[tuple[str, str]] = []
            for raw_id in raw_matched:
                canon = _canonical_id(raw_id)
                if not include_local and (_is_local_id(raw_id, sharing_map) or _is_local_id(canon, sharing_map)):
                    continue
                kept_pairs.append((raw_id, canon))
            if not include_local and raw_matched and not kept_pairs:
                continue
            if sess:
                all_sessions.add(sess)
            total_loads += 1
            hits += 1
            mode = str(ev.get("mode") or "unknown")
            client = str(ev.get("client") or "unknown")
            loads_by_mode[mode] += 1
            loads_by_client[client] += 1
            mbytes = int(ev.get("matched_bytes") or 0)
            fallback_per_rec = (mbytes // len(raw_matched)) if raw_matched else 0
            ts_str = str(ev.get("ts") or "")
            for raw_id, canon in kept_pairs:
                rec_b = int(per_id_bytes_raw.get(raw_id, fallback_per_rec))
                load_counts[canon] += 1
                bytes_by_record[canon] += rec_b
                if ts_str > last_loaded.get(canon, ""):
                    last_loaded[canon] = ts_str
                if sess:
                    sessions_by_record.setdefault(canon, set()).add(sess)
                    session_seen[(sess, canon)] += 1
                    if session_seen[(sess, canon)] > 1:
                        reload_counts[canon] += 1
        else:
            if sess:
                all_sessions.add(sess)
            total_loads += 1
            misses += 1
            mode = str(ev.get("mode") or "unknown")
            client = str(ev.get("client") or "unknown")
            loads_by_mode[mode] += 1
            loads_by_client[client] += 1
            miss_by_mode[mode] += 1
            recent_misses.append({
                "ts": str(ev.get("ts") or ""),
                "mode": mode,
                "query_hash": str(ev.get("query_hash") or ""),
                "query_preview": str(ev.get("query_preview") or ""),
            })

    top_loaded: list[dict[str, Any]] = []
    reloaded_in_session: list[dict[str, Any]] = []
    promote_candidates: list[dict[str, Any]] = []

    all_ids = sorted(set(records_map.keys()) | set(load_counts.keys()))
    for rid in all_ids:
        cnt = int(load_counts.get(rid, 0))
        rcnt = int(reload_counts.get(rid, 0))
        rec = records_map.get(rid)
        disp = dispositions.get(rid)
        row: dict[str, Any] = {
            "id": rid,
            "short_id": _record_key(rid),
            "layer": rec.layer if rec else "unknown",
            "category": rec.category if rec else "unknown",
            "title": rec.title if rec else "(removed)",
            "load_count": cnt,
            "reload_count": rcnt,
            "distinct_sessions": len(sessions_by_record.get(rid, set())),
            "matched_bytes_total": int(bytes_by_record.get(rid, 0)),
            "last_loaded_at": last_loaded.get(rid) or None,
        }
        if disp is not None:
            row["disposition"] = disp
        if cnt > 0:
            top_loaded.append(row)
        if rcnt > 0:
            reloaded_in_session.append(row)
        # Emit lazy-promotion recommendations ONLY when task disposition is explicitly known to be `lazy`
        if task_id is not None and disp == "lazy" and (cnt >= max(1, int(promote_threshold)) or rcnt >= 1):
            promote_candidates.append(row)

    top_loaded.sort(key=lambda r: (-r["load_count"], -r["reload_count"], r["id"]))
    reloaded_in_session.sort(key=lambda r: (-r["reload_count"], -r["load_count"], r["id"]))
    promote_candidates.sort(key=lambda r: (-r["load_count"], -r["reload_count"], r["id"]))

    if task_id is not None:
        never_loaded_lazy = [
            {
                "id": rid,
                "short_id": _record_key(rid),
                "layer": records_map[rid].layer,
                "category": records_map[rid].category,
                "title": records_map[rid].title,
            }
            for rid in sorted(records_map.keys())
            if dispositions.get(rid) == "lazy" and load_counts.get(rid, 0) == 0
        ]
    else:
        never_loaded_lazy = []

    return {
        "workspace": str(workspace.root),
        "log_path": str(usage_log_path(workspace)),
        "task": task_id,
        "since_days": since_days,
        "promote_threshold": int(promote_threshold),
        "total_loads": total_loads,
        "hits": hits,
        "misses": misses,
        "hit_rate": round(hits / total_loads, 4) if total_loads > 0 else None,
        "total_renders": total_renders,
        "renders_by_task": dict(sorted(renders_by_task.items())),
        "distinct_sessions": len(all_sessions),
        "loads_by_mode": dict(sorted(loads_by_mode.items())),
        "loads_by_client": dict(sorted(loads_by_client.items())),
        "top_loaded": top_loaded,
        "reloaded_in_session": reloaded_in_session,
        "promote_candidates": promote_candidates,
        "never_loaded_lazy": never_loaded_lazy,
        "miss_summary": {
            "total_misses": misses,
            "by_mode": dict(sorted(miss_by_mode.items())),
            "recent_misses": recent_misses[-10:],
        },
    }


def reset_usage_stats(workspace: Workspace) -> dict[str, Any]:
    """Clear `.memory/state/usage.jsonl` safely via dir_fd + O_NOFOLLOW + flock."""
    workspace.assert_mutable("reset usage stats")
    log_path = usage_log_path(workspace)
    had_log = False
    state_fd = _open_real_state_dir_fd(workspace, create=False)
    if state_fd is not None:
        try:
            try:
                import fcntl
            except ImportError:
                fcntl = None  # type: ignore[assignment]
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            fd_lock = os.open(USAGE_LOCK_NAME, os.O_CREAT | os.O_RDWR | nofollow, 0o600, dir_fd=state_fd)
            try:
                if fcntl is not None:
                    fcntl.flock(fd_lock, fcntl.LOCK_EX)
                try:
                    try:
                        os.unlink(USAGE_LOG_NAME, dir_fd=state_fd)
                        had_log = True
                    except FileNotFoundError:
                        had_log = False
                finally:
                    if fcntl is not None:
                        fcntl.flock(fd_lock, fcntl.LOCK_UN)
            finally:
                os.close(fd_lock)
        finally:
            os.close(state_fd)
    return {"reset": True, "had_log": had_log, "log_path": str(log_path)}
