"""Lightweight passive usage telemetry and aggregation for workspace memory banks."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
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


def append_usage_event(workspace: Workspace, event: dict[str, Any]) -> None:
    """Best-effort, flock-serialized append to gitignored `.memory/state/usage.jsonl`."""
    if os.environ.get("MEMORY_STATS_DISABLE") == "1":
        return
    if workspace.bank_manifest.get("kind") != "bank":
        return
    if any(s.exists() or s.is_symlink() for s in workspace.freeze_sentinels):
        return
    try:
        state_dir = workspace.state_dir
        workspace.ensure_private_runtime_directory(state_dir)
        lock_path = state_dir / USAGE_LOCK_NAME
        log_path = state_dir / USAGE_LOG_NAME
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        fd_lock = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd_lock, fcntl.LOCK_EX)
            try:
                fd_log = os.open(str(log_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
                try:
                    os.write(fd_log, line.encode("utf-8"))
                finally:
                    os.close(fd_log)
            finally:
                fcntl.flock(fd_lock, fcntl.LOCK_UN)
        finally:
            os.close(fd_lock)
    except OSError:
        # Passive stats must never break memory loading or rendering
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


def _iter_usage_events(log_path: Path, *, min_epoch: float | None = None) -> list[dict[str, Any]]:
    if not log_path.is_file() or log_path.is_symlink():
        return []
    events: list[dict[str, Any]] = []
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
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
    events = _iter_usage_events(usage_log_path(workspace), min_epoch=min_epoch)
    records_map, dispositions = _task_dispositions(workspace, task_id, include_local=include_local)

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
    # Track per-(session, record_id) seen counts to detect repeat loads in one session (compaction reloads!)
    session_seen: Counter[tuple[str, str]] = Counter()

    for ev in events:
        kind = str(ev.get("kind") or "")
        sess = str(ev.get("session") or "").strip()
        if sess:
            all_sessions.add(sess)
        if kind == "render":
            ev_task = str(ev.get("task") or "")
            if task_id and ev_task and ev_task != task_id:
                continue
            total_renders += 1
            if ev_task:
                renders_by_task[ev_task] += 1
            continue
        if kind != "load":
            continue
        ev_task = str(ev.get("task") or "")
        if task_id and ev_task and ev_task != task_id:
            continue

        total_loads += 1
        mode = str(ev.get("mode") or "unknown")
        client = str(ev.get("client") or "unknown")
        loads_by_mode[mode] += 1
        loads_by_client[client] += 1

        if ev.get("hit") is True:
            hits += 1
            matched = [str(x) for x in (ev.get("matched_ids") or []) if x]
            mbytes = int(ev.get("matched_bytes") or 0)
            per_rec_bytes = (mbytes // len(matched)) if matched else 0
            ts_str = str(ev.get("ts") or "")
            for rid in matched:
                load_counts[rid] += 1
                bytes_by_record[rid] += per_rec_bytes
                if ts_str > last_loaded.get(rid, ""):
                    last_loaded[rid] = ts_str
                if sess:
                    sessions_by_record.setdefault(rid, set()).add(sess)
                    session_seen[(sess, rid)] += 1
                    if session_seen[(sess, rid)] > 1:
                        reload_counts[rid] += 1
        else:
            misses += 1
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
        is_lazy = (disp == "lazy") if task_id is not None else (rec is not None)
        if is_lazy and (cnt >= max(1, int(promote_threshold)) or rcnt >= 1):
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
        never_loaded_lazy = [
            {
                "id": rid,
                "short_id": _record_key(rid),
                "layer": records_map[rid].layer,
                "category": records_map[rid].category,
                "title": records_map[rid].title,
            }
            for rid in sorted(records_map.keys())
            if load_counts.get(rid, 0) == 0
        ]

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
    """Clear `.memory/state/usage.jsonl` safely under flock."""
    workspace.assert_mutable("reset usage stats")
    log_path = usage_log_path(workspace)
    existed = log_path.exists()
    state_dir = workspace.state_dir
    if state_dir.is_dir():
        lock_path = state_dir / USAGE_LOCK_NAME
        fd_lock = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd_lock, fcntl.LOCK_EX)
            try:
                log_path.unlink(missing_ok=True)
            finally:
                fcntl.flock(fd_lock, fcntl.LOCK_UN)
        finally:
            os.close(fd_lock)
    return {"reset": True, "had_log": existed, "log_path": str(log_path)}
