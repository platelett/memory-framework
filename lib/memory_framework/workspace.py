from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import ValidationError
from .modes import SessionMode, active_session_mode, parse_session_mode
from memory_protocol import DATA_PROTOCOL, bank_manifest, framework_manifest
from memory_protocol import discover_workspace as _discover_workspace


FRAMEWORK_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_BANK_GITIGNORE = """# Machine-local knowledge and annotations
/records/policy/local/
/annotations/matrix.local.json
/config.local.json

# Generated views, client profiles, and runtime state
/generated/
/state/
/clients/*/profiles/

# Python caches
__pycache__/
*.py[cod]
"""


def discover_workspace(explicit: Path | str | None = None, *, allow_missing: bool = False) -> Path:
    try:
        return _discover_workspace(explicit, framework_root=FRAMEWORK_ROOT, allow_missing=allow_missing)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def is_practice_path(workspace_root: Path) -> bool:
    return workspace_root.parent.parts[-3:] == (".memory", "state", "worktrees")


def external_temp_root(workspace_root: Path, *, stable: bool = False) -> Path:
    bank = (workspace_root / ".memory").resolve()
    # gettempdir() tests candidates by creating a file. Reject bank paths before any writes.
    preferred = () if stable else (os.getenv("TMPDIR"), os.getenv("TEMP"), os.getenv("TMP"))
    banks = [bank]
    if is_practice_path(workspace_root):
        banks.append(workspace_root.parents[2].resolve())
    for candidate in (*preferred, "/tmp", "/var/tmp"):
        if candidate:
            root = Path(candidate).resolve()
            if all(not root.is_relative_to(b) for b in banks) and root.is_dir() and os.access(root, os.W_OK | os.X_OK):
                return root
    raise ValidationError(f"cannot allocate readonly runtime directory outside {bank}")


def ensure_external_private_directory(path: Path, *, base_tmp: Path) -> Path:
    """Create and verify an owner-only, symlink-free runtime directory outside a frozen/readonly bank."""
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = (Path.cwd() / expanded).absolute()
    try:
        rel = expanded.relative_to(base_tmp)
    except ValueError as exc:
        raise ValidationError(f"external runtime path must reside under {base_tmp}: {expanded}") from exc
    current = base_tmp
    for part in rel.parts:
        if part in {"", ".", ".."}:
            raise ValidationError(f"unsafe external runtime path component in {expanded}")
        current = current / part
        if os.path.lexists(current):
            meta = current.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
                raise ValidationError(f"external runtime directory is a symlink or non-directory: {current}")
            if meta.st_uid != os.getuid():
                raise ValidationError(f"external runtime directory is owned by another user: {current}")
        else:
            current.mkdir(mode=0o700, exist_ok=True)
            meta = current.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
                raise ValidationError(f"external runtime directory must be an owned real directory: {current}")
        fd = os.open(str(current), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise ValidationError(f"unsafe external runtime directory ownership: {current}")
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    return current


def external_readonly_runtime_root(workspace_root: Path, *, stable: bool = False, create: bool = True) -> Path:
    resolved_ws = workspace_root.resolve()
    digest = hashlib.sha256(str(resolved_ws).encode("utf-8")).hexdigest()[:16]
    tmp_root = external_temp_root(resolved_ws, stable=stable)
    base = tmp_root / f"memory-framework-{os.getuid()}" / "readonly" / digest
    if base.resolve().is_relative_to((resolved_ws / ".memory").resolve()):
        raise ValidationError(f"readonly runtime directory would enter the memory bank: {base}")
    return ensure_external_private_directory(base, base_tmp=tmp_root) if create else base


def external_launch_root(workspace_root: Path, *, create: bool = True) -> Path:
    # Drop and stale-lease cleanup must find practice launches across caller TMPDIRs.
    return external_readonly_runtime_root(workspace_root, stable=is_practice_path(workspace_root), create=create)


class Workspace:
    def __init__(
        self,
        root: Path | str,
        *,
        framework_root: Path | str | None = None,
        session_mode: SessionMode | str | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.memory_dir = self.root / ".memory"
        self.framework_root = Path(framework_root or FRAMEWORK_ROOT).expanduser().resolve()
        if isinstance(session_mode, SessionMode):
            self.session_mode = session_mode
        elif session_mode is not None:
            self.session_mode = parse_session_mode(session_mode, explicit=True)
        else:
            self.session_mode = active_session_mode()
        self.assert_compatible()

    @property
    def is_readonly(self) -> bool:
        return self.session_mode.is_readonly or active_session_mode().is_readonly

    @property
    def is_frozen(self) -> bool:
        return any(s.exists() or s.is_symlink() for s in self.freeze_sentinels)

    def assert_compatible(self) -> None:
        try:
            self.framework_manifest = framework_manifest(self.framework_root)
            self.bank_manifest = bank_manifest(self.root)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    @property
    def records_dir(self) -> Path:
        return self.memory_dir / "records"

    @property
    def categories_dir(self) -> Path:
        return self.memory_dir / "categories"

    @property
    def tasks_dir(self) -> Path:
        return self.memory_dir / "task-types"

    @property
    def annotations_dir(self) -> Path:
        return self.memory_dir / "annotations"

    @property
    def generated_dir(self) -> Path:
        return self.memory_dir / "generated"

    @property
    def skills_dir(self) -> Path:
        return self.framework_root / "skills"

    @property
    def instructions_dir(self) -> Path:
        return self.framework_root / "instructions"

    @property
    def tools_dir(self) -> Path:
        return self.memory_dir / "tools"

    @property
    def state_dir(self) -> Path:
        return self.memory_dir / "state"

    def matrix_path(self, sharing: str) -> Path:
        if sharing == "shared":
            return self.annotations_dir / "matrix.json"
        if sharing == "local":
            return self.annotations_dir / "matrix.local.json"
        raise ValidationError(f"unknown sharing scope: {sharing}")

    def config_path(self, sharing: str) -> Path:
        if sharing == "shared":
            return self.memory_dir / "config.json"
        if sharing == "local":
            return self.memory_dir / "config.local.json"
        raise ValidationError(f"unknown sharing scope: {sharing}")

    @property
    def freeze_sentinels(self) -> tuple[Path, ...]:
        return (self.memory_dir / "FROZEN",)

    def assert_not_frozen(self, operation: str) -> None:
        self.assert_compatible()
        for sentinel in self.freeze_sentinels:
            if sentinel.exists() or sentinel.is_symlink():
                raise ValidationError(
                    f"workspace is frozen; refusing to {operation}: {sentinel}"
                )

    def assert_mutable(self, operation: str) -> None:
        self.assert_not_frozen(operation)
        if self.is_readonly:
            raise ValidationError(
                f"memory session is read-only (MEMORY_MODE=readonly); refusing to {operation}"
            )

    def permits_runtime_cleanup(self, *paths: Path, readonly: bool = False) -> bool:
        if not (self.is_frozen or self.is_readonly or readonly):
            return True
        bank = self.memory_dir.resolve()
        return all(not path.parent.resolve().is_relative_to(bank) and not path.resolve().is_relative_to(bank)
                   for path in paths)

    def _verify_no_symlink_dir(self, directory: Path, *, create: bool) -> None:
        if os.path.lexists(directory):
            meta = directory.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
                raise ValidationError(f"runtime directory must be a real directory, not a symlink: {directory}")
            if meta.st_uid != os.getuid():
                raise ValidationError(f"runtime directory is owned by another user: {directory}")
        elif create:
            directory.mkdir(mode=0o700, exist_ok=True)
            meta = directory.lstat()
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
                raise ValidationError(f"runtime directory must be an owned real directory: {directory}")
        else:
            return
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise ValidationError(f"runtime directory failed ownership check: {directory}")
            if directory != self.memory_dir:
                os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def ensure_private_runtime_directory(self, path: Path) -> None:
        expanded = path.expanduser()
        if not expanded.is_absolute():
            expanded = (Path.cwd() / expanded).absolute()
        if self.memory_dir.is_symlink() or not self.memory_dir.is_dir():
            raise ValidationError(f"workspace .memory must be a real directory: {self.memory_dir}")
        permitted_names = ("generated", "state", "clients")
        try:
            rel_to_mem = expanded.relative_to(self.memory_dir)
        except ValueError as exc:
            raise ValidationError(f"not a framework runtime directory: {expanded}") from exc
        if not rel_to_mem.parts or rel_to_mem.parts[0] not in permitted_names or any(p in {".", ".."} for p in rel_to_mem.parts):
            raise ValidationError(f"not a framework runtime directory: {expanded}")
        current = self.memory_dir
        for part in rel_to_mem.parts:
            current = current / part
            self._verify_no_symlink_dir(current, create=True)

    @contextmanager
    def annotation_lock(self, *, mutable: bool = False) -> Iterator[None]:
        self.assert_compatible()
        if mutable:
            self.assert_mutable("lock annotations for mutation")
        lock_path = self.state_dir / "annotations.lock"
        if not mutable and (not lock_path.exists() or self.is_frozen or self.is_readonly):
            if not lock_path.exists() or self.state_dir.is_symlink() or lock_path.is_symlink():
                yield
                return
        if mutable:
            self.ensure_private_runtime_directory(self.state_dir)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        open_flags = (os.O_CREAT | os.O_RDWR | nofollow) if mutable else (os.O_RDONLY | nofollow)
        try:
            fd = os.open(str(lock_path), open_flags, 0o600)
        except FileNotFoundError:
            if not mutable:
                yield
                return
            raise
        except OSError as exc:
            raise ValidationError(f"cannot open annotation lock safely ({lock_path}): {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise ValidationError(f"annotation lock is not an owned regular file: {lock_path}")
            if mutable:
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX if mutable else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def initialize_bank(root: Path | str) -> Workspace:
    """Create data only. Never replace or infer the format of an existing bank."""
    if active_session_mode().is_readonly:
        raise ValidationError(
            "memory session is read-only (MEMORY_MODE=readonly); refusing to initialize memory bank"
        )
    target = Path(root).expanduser().resolve()
    try:
        framework_manifest(FRAMEWORK_ROOT)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    memory = target / ".memory"
    embedded_only = (
        memory.is_dir() and not memory.is_symlink()
        and set(path.name for path in memory.iterdir()) == {"framework"}
        and (memory / "framework").resolve() == FRAMEWORK_ROOT
    )
    if (memory.exists() or memory.is_symlink()) and not embedded_only:
        raise ValidationError(f"refusing to initialize existing memory bank: {memory}")
    target.mkdir(parents=True, exist_ok=True)
    if not embedded_only:
        memory.mkdir(mode=0o700)
    for name in ("records", "categories", "task-types", "annotations", "tools"):
        (memory / name).mkdir(mode=0o700)
    atomic_write_text(memory / ".gitignore", DEFAULT_BANK_GITIGNORE, mode=0o600)
    atomic_write_json(memory / "annotations" / "matrix.json", {"version": 2, "always": {}, "tasks": {}}, mode=0o600)
    atomic_write_json(memory / "protocol.json", {"kind": "bank", "protocol": DATA_PROTOCOL}, mode=0o600)
    return Workspace(target)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def json_digest(value: object) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def atomic_write_json(path: Path, value: object, mode: int = 0o644) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", mode)
