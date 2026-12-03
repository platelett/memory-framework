"""XDG runtime state, NFS-safe host+PID leases, session GC pins, and per-conversation receipts."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from pathlib import Path
from typing import Any

from .io import atomic_write_json

# Remote NFS hosts cannot be probed via local /proc; keep leases alive for 24h unless refreshed.
REMOTE_LEASE_TTL_SECONDS = 24 * 3600


def state_root() -> Path:
    override = os.environ.get("MEM_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return (base / "mem").resolve()


def checkout_id_for(repo_root: Path) -> str:
    return hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:16]


def snapshots_dir(base: Path | None = None) -> Path:
    return (base or state_root()) / "snapshots"


def checkout_dir(repo_root: Path, base: Path | None = None) -> Path:
    return (base or state_root()) / "checkouts" / checkout_id_for(repo_root)


def pins_dir(base: Path | None = None) -> Path:
    return (base or state_root()) / "pins"


def leases_dir(repo_root: Path, base: Path | None = None) -> Path:
    return (base or state_root()) / "leases" / checkout_id_for(repo_root)


def receipts_dir(base: Path | None = None) -> Path:
    return (base or state_root()) / "receipts"


def _proc_start_time(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # Field 22 (1-indexed) after closing ')' of comm
        after = stat.rsplit(")", 1)[1].strip().split()
        return int(after[19])
    except Exception:
        return None


def _pid_alive_same_host(pid: int, expected_start_time: int | None) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if expected_start_time is not None:
        cur_start = _proc_start_time(pid)
        if cur_start is not None and cur_start != expected_start_time:
            return False
    return True


def is_lease_record_alive(record: dict[str, Any], *, now: float | None = None) -> bool:
    """NFS-safe liveness check (P1-4): verify PID+start_time on same host, TTL on remote NFS host."""
    now_ts = time.time() if now is None else now
    host = str(record.get("hostname") or "")
    local_host = socket.gethostname()
    if host and host != local_host:
        updated = float(record.get("updated_at") or record.get("created_at") or 0.0)
        return (now_ts - updated) < REMOTE_LEASE_TTL_SECONDS
    pid = int(record.get("pid") or 0)
    start_time = record.get("start_time")
    return _pid_alive_same_host(pid, int(start_time) if start_time is not None else None)


def pin_session_snapshot(
    *,
    session_id: str,
    snapshot_sha: str,
    repo_root: Path,
    profile: str,
    base: Path | None = None,
) -> Path:
    """Pin `snapshot_sha` for an active session so GC never deletes it while live (P1-4)."""
    pdir = pins_dir(base)
    pdir.mkdir(parents=True, exist_ok=True)
    safe_sid = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
    pin_path = pdir / f"{safe_sid}.json"
    now_ts = time.time()
    pid = os.getpid()
    payload = {
        "session_id": session_id,
        "snapshot_sha": snapshot_sha,
        "repo_root": str(repo_root.resolve()),
        "checkout_id": checkout_id_for(repo_root),
        "profile": profile,
        "hostname": socket.gethostname(),
        "pid": pid,
        "start_time": _proc_start_time(pid),
        "created_at": now_ts,
        "updated_at": now_ts,
    }
    atomic_write_json(pin_path, payload)
    # Also write checkout lease
    ldir = leases_dir(repo_root, base)
    ldir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(ldir / f"{safe_sid}.json", payload)
    return pin_path


def active_pinned_snapshots(base: Path | None = None) -> set[str]:
    """Return all snapshot SHAs currently pinned by live sessions (pruning dead local pins)."""
    pdir = pins_dir(base)
    if not pdir.is_dir():
        return set()
    alive: set[str] = set()
    now_ts = time.time()
    for p in sorted(pdir.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if is_lease_record_alive(rec, now=now_ts):
            sha = str(rec.get("snapshot_sha") or "")
            if sha:
                alive.add(sha)
        else:
            p.unlink(missing_ok=True)
    return alive


def record_get_receipt(
    *,
    conversation_id: str,
    generation_id: str,
    entries: list[dict[str, str]],
    base: Path | None = None,
) -> Path:
    """Record `mem get` retrievals keyed strictly by `(conversation_id, generation_id)` (P1-9)."""
    rdir = receipts_dir(base)
    rdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{conversation_id}\0{generation_id}".encode("utf-8")).hexdigest()[:24]
    rpath = rdir / f"{key}.json"
    existing: dict[str, Any] = {
        "conversation_id": conversation_id,
        "generation_id": generation_id,
        "loaded": [],
    }
    if rpath.is_file():
        try:
            existing = json.loads(rpath.read_text(encoding="utf-8"))
        except Exception:
            pass
    seen = {item.get("short_key") for item in existing.get("loaded", []) if isinstance(item, dict)}
    for item in entries:
        if item.get("short_key") not in seen:
            existing.setdefault("loaded", []).append(item)
            seen.add(item.get("short_key"))
    existing["updated_at"] = time.time()
    atomic_write_json(rpath, existing)
    return rpath


def read_get_receipt(
    *,
    conversation_id: str,
    generation_id: str,
    base: Path | None = None,
) -> list[dict[str, str]]:
    rdir = receipts_dir(base)
    key = hashlib.sha256(f"{conversation_id}\0{generation_id}".encode("utf-8")).hexdigest()[:24]
    rpath = rdir / f"{key}.json"
    if not rpath.is_file():
        return []
    try:
        data = json.loads(rpath.read_text(encoding="utf-8"))
        loaded = data.get("loaded", [])
        return [x for x in loaded if isinstance(x, dict)]
    except Exception:
        return []
