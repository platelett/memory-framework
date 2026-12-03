"""Client registration and native-process leases shared by launchers and worktree removal."""
from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import ValidationError
from .workspace import atomic_write_json, is_practice_path


def process_start_time(pid: int) -> str | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, UnicodeError, IndexError):
        return None


@contextmanager
def registration_guard(root: Path) -> Iterator[None]:
    """Share the main workspace's existing worktrees.lock while publishing a lease."""
    if not is_practice_path(root):
        yield
        return
    lock = root.parents[1] / "worktrees.lock"
    try:
        before = root.stat()
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValidationError(f"cannot register a session on practice worktree {root}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValidationError(f"unsafe worktrees lock: {lock}")
        fcntl.flock(fd, fcntl.LOCK_SH)
        if not root.is_dir() or not os.path.samestat(before, root.stat()):
            raise ValidationError(f"practice worktree was removed during startup: {root}")
        yield
    finally:
        os.close(fd)


def active_process(registry: Path, value: dict, *, include_wrapper: bool = True) -> str | None:
    for pid_key, start_key in (("session_pid", "session_start_time"), ("pid", "process_start_time")):
        if pid_key == "pid" and not include_wrapper:
            continue
        pid, start = value.get(pid_key), value.get(start_key)
        if isinstance(pid, int) and isinstance(start, str) and process_start_time(pid) == start:
            return f"pid={pid}"
    # A child inherits this lock before its PID is published. Its inode stays
    # linked when the JSON registration is atomically replaced (including on NFS).
    try:
        fd = os.open(registry.with_suffix(".lock"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "launching"
        # The caller may have read the old PID just before the publisher replaced it.
        if registry.exists() and json.loads(registry.read_text()) != value:
            return "registration changed"
    finally:
        os.close(fd)
    return None


def run_registered_session(registry: Path, command: list[str], **kwargs) -> int:
    lock = registry.with_suffix(".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ValidationError(f"unsafe session lease lock: {lock}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        value = json.loads(registry.read_text())
        with subprocess.Popen(command, pass_fds=(fd,), **kwargs) as child:
            start = process_start_time(child.pid)
            if start is not None:
                value.update(session_pid=child.pid, session_start_time=start)
                atomic_write_json(registry, value, mode=0o600)
            return child.wait()
    finally:
        os.close(fd)
