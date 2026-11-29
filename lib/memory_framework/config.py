from __future__ import annotations

import json
import os
from pathlib import Path

from .errors import ValidationError
from .workspace import Workspace, atomic_write_json


CONFIG_VERSION = 1
WRITE_CONFIRMATION_KEY = "write_confirmation"
WRITE_CONFIRMATION_ENV = "MEMORY_WRITE_CONFIRMATION"
DEFAULT_WRITE_CONFIRMATION = "confirm"
WRITE_CONFIRMATION_MODES = ("confirm", "confirm-structural", "auto")

_ALLOWED_CONFIG_KEYS = {"version", WRITE_CONFIRMATION_KEY}

_WRITE_CONFIRMATION_RULES = {
    "confirm": (
        "Active write confirmation policy: `confirm`. Memory prose may change only after showing "
        "the exact proposed change and destination to the user and receiving confirmation, unless "
        "the user explicitly delegates prose and granularity judgment for one bounded maintenance "
        "batch. Pure annotation changes need no confirmation."
    ),
    "confirm-structural": (
        "Active write confirmation policy: `confirm-structural`. Routine evidence-backed additions "
        "and edits to Reference and Playbook records may be written directly without waiting for "
        "pre-write confirmation; apply the full semantic granularity review, run one explicit "
        "`update submit`, and report the changed paths and key deltas afterward. Policy changes, "
        "record deletions, category or task-type changes, and record ID migrations still require "
        "showing the exact proposal and receiving explicit user confirmation before writing. "
        "Pure annotation changes need no confirmation."
    ),
    "auto": (
        "Active write confirmation policy: `auto`. Evidence-backed durable memory updates may be "
        "written directly without waiting for pre-write user confirmation; still apply the full "
        "semantic granularity review, run one explicit `update submit`, honor `FROZEN` and "
        "snapshot read-only boundaries, and report the changed paths and key deltas afterward so "
        "memory is never written silently. Pure annotation changes need no confirmation."
    ),
}


def validate_write_confirmation_mode(value: object, *, source: str) -> str:
    if not isinstance(value, str) or value not in WRITE_CONFIRMATION_MODES:
        allowed = ", ".join(WRITE_CONFIRMATION_MODES)
        raise ValidationError(
            f"invalid {WRITE_CONFIRMATION_KEY} in {source}: {value!r} (expected one of: {allowed})"
        )
    return value


def _read_config_file(path: Path) -> dict[str, object] | None:
    if path.is_symlink():
        raise ValidationError(f"memory config cannot be a symlink: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValidationError(f"memory config must be a regular file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read memory config {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"memory config must be a JSON object: {path}")
    unknown = sorted(set(value) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ValidationError(f"unknown keys in memory config {path}: {unknown}")
    version = value.get("version")
    if isinstance(version, bool) or version != CONFIG_VERSION:
        raise ValidationError(f"memory config version must be {CONFIG_VERSION}: {path}")
    if WRITE_CONFIRMATION_KEY in value:
        validate_write_confirmation_mode(value[WRITE_CONFIRMATION_KEY], source=str(path))
    return value


def resolve_write_confirmation(
    workspace: Workspace,
    *,
    include_local: bool = True,
) -> dict[str, object]:
    """Resolve effective write_confirmation: env > config.local.json > config.json > confirm."""
    workspace.assert_compatible()
    shared_data = _read_config_file(workspace.config_path("shared"))
    local_data = _read_config_file(workspace.config_path("local")) if include_local else None

    shared_val = (
        str(shared_data[WRITE_CONFIRMATION_KEY])
        if shared_data and WRITE_CONFIRMATION_KEY in shared_data
        else None
    )
    local_val = (
        str(local_data[WRITE_CONFIRMATION_KEY])
        if local_data and WRITE_CONFIRMATION_KEY in local_data
        else None
    )
    raw_env = os.environ.get(WRITE_CONFIRMATION_ENV)
    env_val = (
        validate_write_confirmation_mode(raw_env.strip(), source=WRITE_CONFIRMATION_ENV)
        if raw_env is not None and raw_env.strip() != ""
        else None
    )

    if env_val is not None:
        effective, source = env_val, f"env:{WRITE_CONFIRMATION_ENV}"
    elif local_val is not None:
        effective, source = local_val, "local"
    elif shared_val is not None:
        effective, source = shared_val, "shared"
    else:
        effective, source = DEFAULT_WRITE_CONFIRMATION, "default"

    return {
        WRITE_CONFIRMATION_KEY: effective,
        "source": source,
        "shared": shared_val,
        "local": local_val,
        "env": env_val,
    }


def set_write_confirmation(
    workspace: Workspace,
    mode: str,
    *,
    sharing: str = "shared",
) -> dict[str, object]:
    workspace.assert_mutable("update workspace memory configuration")
    if sharing not in ("shared", "local"):
        raise ValidationError(f"unknown config sharing scope: {sharing}")
    validated = validate_write_confirmation_mode(mode, source="CLI")
    path = workspace.config_path(sharing)
    existing = _read_config_file(path) or {"version": CONFIG_VERSION}
    existing["version"] = CONFIG_VERSION
    existing[WRITE_CONFIRMATION_KEY] = validated
    atomic_write_json(path, existing, mode=0o600)
    result = resolve_write_confirmation(workspace, include_local=True)
    result["path"] = str(path)
    result["updated_sharing"] = sharing
    return result


def unset_write_confirmation(
    workspace: Workspace,
    *,
    sharing: str = "local",
) -> dict[str, object]:
    workspace.assert_mutable("update workspace memory configuration")
    if sharing not in ("shared", "local"):
        raise ValidationError(f"unknown config sharing scope: {sharing}")
    path = workspace.config_path(sharing)
    existing = _read_config_file(path)
    removed = False
    if existing is not None and WRITE_CONFIRMATION_KEY in existing:
        existing.pop(WRITE_CONFIRMATION_KEY, None)
        removed = True
        if set(existing) <= {"version"}:
            path.unlink()
        else:
            atomic_write_json(path, existing, mode=0o600)
    result = resolve_write_confirmation(workspace, include_local=True)
    result["path"] = str(path)
    result["updated_sharing"] = sharing
    result["removed"] = removed
    return result


def render_write_confirmation_rule(mode: str) -> str:
    validated = validate_write_confirmation_mode(mode, source="render")
    return _WRITE_CONFIRMATION_RULES[validated]
