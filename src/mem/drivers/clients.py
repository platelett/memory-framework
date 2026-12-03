"""Claude & Codex thin composition wrappers over shared session primitives."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mem.store.loader import FrozenManifest

from .shared import prepare_session_payload


def prepare_codex_session(
    *,
    repo_root: Path | str | None,
    profile: str,
    mode: str = "mainline",
    session_id: str | None = None,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    return prepare_session_payload(
        repo_root=repo_root,
        profile=profile,
        mode=mode,
        client="codex",
        session_id=session_id,
        state_base=state_base,
        frozen=frozen,
    )


def prepare_claude_session(
    *,
    repo_root: Path | str | None,
    profile: str,
    mode: str = "mainline",
    session_id: str | None = None,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    return prepare_session_payload(
        repo_root=repo_root,
        profile=profile,
        mode=mode,
        client="claude",
        session_id=session_id,
        state_base=state_base,
        frozen=frozen,
    )
