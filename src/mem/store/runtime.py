"""XDG runtime state, flock serialization, NFS-safe host+PID leases, GC pins, and locked receipts (P1-1, P1-4)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import socket
import time
from collections.abc import Iterator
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


def locks_dir(base: Path | None = None) -> Path:
    return (base or state_root()) / "locks"


import threading

_HELD_LOCKS_LOCAL = threading.local()


@contextlib.contextmanager
def state_lock(name: str, *, base: Path | None = None) -> Iterator[None]:
    """Cross-process flock under $MEM_STATE_DIR/locks/ (re-entrant within the same thread; 0 bytes in `.memory/`)."""
    ldir = locks_dir(base)
    ldir.mkdir(parents=True, exist_ok=True)
    safe = hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]
    lpath = ldir / f"{safe}.lock"
    key = str(lpath.resolve())
    held: dict[str, int] = getattr(_HELD_LOCKS_LOCAL, "held", None)  # type: ignore[assignment]
    if held is None:
        held = {}
        _HELD_LOCKS_LOCAL.held = held
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    with open(lpath, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _proc_start_time(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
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


def store_writer_lock(repo_root: Path) -> contextlib.AbstractContextManager[None]:
    """Store-scoped writer lock independent of MEM_STATE_DIR (and 0 bytes written inside `.memory/`, P1-3)."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    lock_base = Path(f"/tmp/mem_store_locks_{uid}")
    return state_lock(f"writer:{checkout_id_for(repo_root)}", base=lock_base)


def pin_session_snapshot(
    *,
    session_id: str,
    snapshot_sha: str,
    repo_root: Path,
    profile: str,
    owner_pid: int | None = None,
    base: Path | None = None,
) -> Path:
    """Pin `snapshot_sha` for an active client process under shared GC lock, verifying snapshot still exists (P1-1)."""
    target_pid = int(owner_pid) if (owner_pid and owner_pid > 0) else os.getpid()
    target_start = _proc_start_time(target_pid)
    with state_lock("gc_snapshots", base=base):
        snap_manifest = snapshots_dir(base) / snapshot_sha / "manifest.json"
        if not snap_manifest.is_file():
            raise FileNotFoundError(f"Cannot pin missing or pruned snapshot {snapshot_sha}: {snap_manifest}")
        pdir = pins_dir(base)
        pdir.mkdir(parents=True, exist_ok=True)
        safe_sid = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
        pin_path = pdir / f"{safe_sid}.json"
        now_ts = time.time()
        payload = {
            "session_id": session_id,
            "snapshot_sha": snapshot_sha,
            "repo_root": str(repo_root.resolve()),
            "checkout_id": checkout_id_for(repo_root),
            "profile": profile,
            "hostname": socket.gethostname(),
            "pid": target_pid,
            "start_time": target_start,
            "created_at": now_ts,
            "updated_at": now_ts,
        }
        atomic_write_json(pin_path, payload)
        ldir = leases_dir(repo_root, base)
        ldir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(ldir / f"{safe_sid}.json", payload)
        return pin_path


def refresh_session_pin(session_id: str, *, base: Path | None = None) -> bool:
    """Refresh remote/local pin heartbeat timestamp under GC lock."""
    with state_lock("gc_snapshots", base=base):
        safe_sid = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
        pin_path = pins_dir(base) / f"{safe_sid}.json"
        if not pin_path.is_file():
            return False
        try:
            rec = json.loads(pin_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        rec["updated_at"] = time.time()
        atomic_write_json(pin_path, rec)
        return True


def active_pinned_snapshots(base: Path | None = None) -> set[str]:
    """Return all snapshot SHAs currently pinned by live sessions (caller should hold `gc_snapshots` lock)."""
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
    """Record `mem get` retrievals keyed strictly by `(conversation_id, generation_id)` under flock (P1-4)."""
    key = hashlib.sha256(f"{conversation_id}\0{generation_id}".encode("utf-8")).hexdigest()[:24]
    with state_lock(f"receipt:{key}", base=base):
        rdir = receipts_dir(base)
        rdir.mkdir(parents=True, exist_ok=True)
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
