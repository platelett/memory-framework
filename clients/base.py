from __future__ import annotations

import json
import os
import stat
import sys
import uuid
from pathlib import Path
from typing import Protocol

from memory_framework.errors import ValidationError
from memory_framework.modes import SessionMode, active_session_mode
from memory_framework.workspace import Workspace, discover_workspace


class ClientAdapter(Protocol):
    def render_task_artifact(self, task_id: str) -> Path: ...

    def launch_task(self, task_id: str, arguments: list[str]) -> None: ...


HANDOFF_VERSION = 2
NATIVE_AGY_MODES = frozenset({"accept-edits", "auto", "plan"})


def load_handoff(
    path: Path,
    *,
    expected_nonce: str,
    expected_kind: str | None = None,
    expected_request: str | None = None,
) -> dict[str, object]:
    """Load and authenticate one client-routing handoff."""
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ValidationError(
            f"routing session did not create handoff: {path}"
        ) from exc
    except OSError as exc:
        raise ValidationError(f"cannot inspect routing handoff {path}: {exc}") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or path.is_symlink()
        or metadata.st_nlink != 1
    ):
        raise ValidationError(
            "routing handoff must be one ordinary regular file, not a symlink"
        )
    if metadata.st_uid != os.getuid():
        raise ValidationError("routing handoff must be owned by the current user")
    if stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ValidationError("routing handoff mode must be 0600")
    if metadata.st_size > 65536:
        raise ValidationError("routing handoff is unreasonably large")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read routing handoff {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("routing handoff must be an object")
    common = {
        "version",
        "nonce",
        "mode",
        "kind",
        "task",
        "remember",
        "normalized_intent",
        "directory_hint",
        "memory_preference",
    }
    kind = value.get("kind")
    allowed = common | ({"request"} if kind == "new" else {"session_id"})
    if set(value) - allowed:
        raise ValidationError(
            f"routing handoff has unknown fields: {sorted(set(value) - allowed)}"
        )
    if value.get("version") != HANDOFF_VERSION:
        raise ValidationError(f"routing handoff version must be {HANDOFF_VERSION}")
    if value.get("nonce") != expected_nonce:
        raise ValidationError("routing handoff nonce does not match this launch")
    if value.get("mode") != "task":
        raise ValidationError("routing handoff mode must be task")
    if kind not in {"new", "continue"}:
        raise ValidationError("routing handoff kind must be new or continue")
    if expected_kind is not None and kind != expected_kind:
        raise ValidationError(f"routing handoff kind must be {expected_kind}")
    if not isinstance(value.get("task"), str):
        raise ValidationError("task routing handoff task must be a string")
    for key in ("normalized_intent", "directory_hint", "memory_preference"):
        if key in value and not isinstance(value[key], str):
            raise ValidationError(f"routing handoff {key} must be a string")
    if "remember" in value and not isinstance(value["remember"], bool):
        raise ValidationError("routing handoff remember must be a boolean")
    if kind == "new":
        if not isinstance(value.get("request"), str):
            raise ValidationError("new routing handoff request must be a string")
        if expected_request is not None and value["request"] != expected_request:
            raise ValidationError(
                "routing handoff did not preserve the original request verbatim"
            )
        if "session_id" in value:
            raise ValidationError("new routing handoff cannot contain session_id")
    else:
        session_id = value.get("session_id")
        if not isinstance(session_id, str):
            raise ValidationError(
                "continue routing handoff session_id must be a UUID string"
            )
        try:
            parsed = uuid.UUID(session_id)
        except ValueError as exc:
            raise ValidationError(
                "continue routing handoff session_id must be a canonical UUID"
            ) from exc
        if str(parsed) != session_id:
            raise ValidationError(
                "continue routing handoff session_id must be a canonical UUID"
            )
        if "request" in value:
            raise ValidationError("continue routing handoff cannot repeat the request")
    return value


def validate_session_mode_flags(
    *,
    explicit_mode: SessionMode | None,
    raw: bool,
    auto: bool,
    list_tasks: bool,
    snapshot: tuple[str, str] | None,
) -> SessionMode:
    if raw and explicit_mode is not None:
        raise ValidationError("--mode cannot be combined with --raw")
    if (list_tasks or snapshot is not None) and explicit_mode is not None and explicit_mode.is_worktree:
        raise ValidationError("--mode worktree applies to client sessions, not --list or --snapshot")
    effective = explicit_mode if explicit_mode is not None else active_session_mode()
    if effective.is_readonly and auto and not (list_tasks or snapshot is not None or raw):
        raise ValidationError("--auto is not available in readonly mode; select --task TASK")
    return effective


def reject_misplaced_memory_flags(
    arguments: list[str],
    *,
    value_options: set[str],
    allow_native_agy_modes: bool = False,
) -> None:
    index = 0
    while index < len(arguments):
        item = arguments[index]
        if item == "--":
            return
        if item.startswith("-"):
            name, equal, value = item.partition("=")
            if name == "--memory-mode":
                raise ValidationError("place --memory-mode before native client arguments")
            if name == "--mode":
                if not equal:
                    value = arguments[index + 1] if index + 1 < len(arguments) else ""
                if not allow_native_agy_modes or value not in NATIVE_AGY_MODES:
                    raise ValidationError("place --mode before native client arguments")
            if not equal and name in value_options:
                index += 2
                continue
        index += 1


def prepare_session_workspace(
    session_mode: SessionMode,
    *,
    framework_root: Path,
    list_tasks: bool = False,
    snapshot: tuple[str, str] | None = None,
) -> tuple[Workspace, SessionMode, dict[str, object], Path | None]:
    if list_tasks or snapshot is not None:
        ro_mode = SessionMode("readonly", None) if session_mode.is_readonly else SessionMode("mainline", None)
        ws = Workspace(discover_workspace(), framework_root=framework_root, session_mode=ro_mode)
        return ws, ro_mode, {}, None
    if session_mode.is_worktree:
        from memory_framework.worktrees import ensure_practice_worktree, resolve_main_workspace

        main_ws = resolve_main_workspace(None, framework_root=framework_root)
        wt_ws, meta = ensure_practice_worktree(main_ws, session_mode.worktree_id)
        resolved = SessionMode("worktree", str(meta["id"]))
        wt_ws.session_mode = resolved
        print(
            f"Practice memory worktree: {meta['id']} ({meta['branch']}) -> {wt_ws.root}",
            file=sys.stderr,
            flush=True,
        )
        return wt_ws, resolved, meta, main_ws.root
    ws = Workspace(discover_workspace(), framework_root=framework_root, session_mode=session_mode)
    return ws, session_mode, {}, None
