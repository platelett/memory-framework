"""Session mode parsing and environment helpers (`mainline`, `readonly`, `worktree`)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

from .errors import ValidationError


MEMORY_MODE_ENV = "MEMORY_MODE"
MEMORY_MAIN_WORKSPACE_ENV = "MEMORY_MAIN_WORKSPACE"
WORKTREE_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\Z")

SessionModeKind = Literal["mainline", "readonly", "worktree"]


def validate_worktree_id(raw: str) -> str:
    value = raw.strip()
    if (
        not value
        or value != raw
        or ".." in value
        or "@{" in value
        or value.endswith(".")
        or value.endswith(".lock")
        or ".lock/" in value
        or not WORKTREE_ID_RE.fullmatch(value)
    ):
        raise ValidationError(
            f"invalid worktree ID {raw!r}; expected a clean Git-ref-safe identifier (1-64 chars, "
            "matching [A-Za-z0-9][A-Za-z0-9._-]*, not ending in '.' or '.lock')"
        )
    return value


@dataclass(frozen=True, slots=True)
class SessionMode:
    kind: SessionModeKind = "mainline"
    worktree_id: str | None = None

    @property
    def is_readonly(self) -> bool:
        return self.kind == "readonly"

    @property
    def is_worktree(self) -> bool:
        return self.kind == "worktree"

    def env_value(self) -> str:
        if self.kind == "worktree":
            return f"worktree:{self.worktree_id}" if self.worktree_id else "worktree"
        return self.kind


def parse_session_mode(raw: str | None, *, explicit: bool = False) -> SessionMode:
    if raw is None:
        return SessionMode("mainline", None)
    value = raw.strip()
    if not value:
        if explicit:
            raise ValidationError("memory session mode cannot be empty; expected mainline, readonly, or worktree[=ID]")
        return SessionMode("mainline", None)
    if value == "mainline":
        return SessionMode("mainline", None)
    if value == "readonly":
        return SessionMode("readonly", None)
    if value == "worktree":
        return SessionMode("worktree", None)
    for sep in ("=", ":"):
        prefix = f"worktree{sep}"
        if value.startswith(prefix):
            wt_id = validate_worktree_id(value[len(prefix) :])
            return SessionMode("worktree", wt_id)
    raise ValidationError(
        f"invalid memory session mode {raw!r}; expected mainline, readonly, or worktree[=ID]"
    )


def active_session_mode() -> SessionMode:
    return parse_session_mode(os.environ.get(MEMORY_MODE_ENV), explicit=False)
