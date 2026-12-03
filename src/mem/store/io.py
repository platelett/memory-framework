"""Safe file I/O, TOML frontmatter parsing/writing, and path-confinement helpers."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from mem.core.errors import SchemaError, ValidationError


def has_symlink_component(root: Path, target: Path) -> bool:
    """Return True if target or any intermediate component between root and target is a symlink."""
    root_res = root.resolve()
    try:
        rel = target.relative_to(root)
    except ValueError:
        try:
            rel = target.resolve().relative_to(root_res)
        except ValueError:
            return True
    cur = root
    if cur.is_symlink():
        return True
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def resolve_confined_path(root: Path, rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `root`, rejecting `..`, absolute paths, and symlink escapes (P1-8)."""
    if not rel_path or rel_path.startswith("/") or "\x00" in rel_path:
        raise ValidationError(f"Invalid relative citation path: {rel_path!r}")
    parts = Path(rel_path).parts
    if any(p in ("..", "") for p in parts):
        raise ValidationError(f"Path traversal rejected in citation: {rel_path!r}")
    root_res = root.resolve()
    candidate = root / rel_path
    if has_symlink_component(root, candidate):
        raise ValidationError(f"Symlink component rejected in citation: {rel_path!r}")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise ValidationError(f"Citation escapes store root {root_res}: {rel_path!r}") from exc
    return resolved


def atomic_write_text(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o644) -> None:
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, mode=mode)


def load_toml_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SchemaError(f"Failed to parse TOML {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SchemaError(f"TOML root must be a table: {path}")
    return data


def parse_frontmatter_markdown(path: Path) -> tuple[dict[str, Any], str]:
    """Parse TOML frontmatter delimited by `+++` lines and return `(metadata, body)`."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SchemaError(f"Cannot read markdown entry {path}: {exc}") from exc
    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != "+++":
        raise SchemaError(f"Entry missing opening +++ frontmatter fence: {path}")
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "+++":
            end_idx = i
            break
    if end_idx is None:
        raise SchemaError(f"Entry missing closing +++ frontmatter fence: {path}")
    fm_text = "".join(lines[1:end_idx])
    try:
        meta = tomllib.loads(fm_text)
    except tomllib.TOMLDecodeError as exc:
        raise SchemaError(f"Invalid TOML frontmatter in {path}: {exc}") from exc
    body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
    return meta, body


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in ("_", "-") for ch in key):
        return key
    return _toml_str(key)


def format_frontmatter_markdown(meta: dict[str, Any], body: str) -> str:
    """Deterministically serialize an entry with TOML `+++` frontmatter."""
    ordered_keys = ["title", "authority", "when", "legacy_id", "cites", "promoted_from"]
    lines = ["+++"]
    emitted: set[str] = set()
    for k in ordered_keys:
        if k in meta and meta[k] is not None:
            v = meta[k]
            if isinstance(v, list):
                if v:
                    arr = ", ".join(_toml_str(str(item)) for item in v)
                    lines.append(f"{k} = [{arr}]")
            elif isinstance(v, bool):
                lines.append(f"{k} = {'true' if v else 'false'}")
            else:
                lines.append(f"{k} = {_toml_str(str(v))}")
            emitted.add(k)
    for k in sorted(meta):
        if k in emitted or meta[k] is None:
            continue
        v = meta[k]
        if isinstance(v, list):
            arr = ", ".join(_toml_str(str(item)) for item in v)
            lines.append(f"{_toml_key(k)} = [{arr}]")
        elif isinstance(v, bool):
            lines.append(f"{_toml_key(k)} = {'true' if v else 'false'}")
        elif isinstance(v, int):
            lines.append(f"{_toml_key(k)} = {v}")
        else:
            lines.append(f"{_toml_key(k)} = {_toml_str(str(v))}")
    lines.append("+++")
    lines.append("")
    lines.append(body.rstrip() + "\n")
    return "\n".join(lines)


def format_bindings_toml(
    *,
    profile: str,
    profile_digest: str,
    entries: dict[str, tuple[str, str]],
) -> str:
    """Serialize `.memory/bindings/<profile>.toml` deterministically."""
    lines = [
        "schema = 4",
        f"profile = {_toml_str(profile)}",
        f"profile_digest = {_toml_str(profile_digest)}",
        "",
    ]
    for uri in sorted(entries):
        binding, digest = entries[uri]
        lines.append(f"[entries.{_toml_str(uri)}]")
        lines.append(f"binding = {_toml_str(binding)}")
        lines.append(f"digest = {_toml_str(digest)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_pins_toml(pins: dict[str, tuple[str, str]]) -> str:
    """Serialize `.memory/bindings/_pins.toml` deterministically."""
    lines = ["schema = 4", ""]
    for uri in sorted(pins):
        binding, digest = pins[uri]
        lines.append(f"[entries.{_toml_str(uri)}]")
        lines.append(f"binding = {_toml_str(binding)}")
        lines.append(f"digest = {_toml_str(digest)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_profile_toml(
    *,
    profile_id: str,
    title: str,
    description: str,
    scopes: list[str],
    positive_examples: list[str] | None = None,
    negative_examples: list[str] | None = None,
) -> str:
    lines = [
        "schema = 4",
        f"id = {_toml_str(profile_id)}",
        f"title = {_toml_str(title)}",
        f"description = {_toml_str(description)}",
        "scopes = [" + ", ".join(_toml_str(s) for s in scopes) + "]",
    ]
    if positive_examples:
        lines.append("positive_examples = [" + ", ".join(_toml_str(s) for s in positive_examples) + "]")
    if negative_examples:
        lines.append("negative_examples = [" + ", ".join(_toml_str(s) for s in negative_examples) + "]")
    return "\n".join(lines) + "\n"


def format_store_toml(
    *,
    store: str,
    write_confirmation: str = "confirm-structural",
    description: str = "",
    imports: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        "schema = 4",
        f"store = {_toml_str(store)}",
        f"write_confirmation = {_toml_str(write_confirmation)}",
    ]
    if description:
        lines.append(f"description = {_toml_str(description)}")
    lines.append("")
    for imp in imports or []:
        lines.append(f"[imports.{_toml_key(imp['store'])}]")
        lines.append(f"source = {_toml_str(imp['source'])}")
        scopes = imp.get("scopes") or ["**"]
        lines.append("scopes = [" + ", ".join(_toml_str(s) for s in scopes) + "]")
        if imp.get("commit"):
            lines.append(f"commit = {_toml_str(imp['commit'])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
