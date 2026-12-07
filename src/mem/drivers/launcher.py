"""Interactive & non-interactive v4 client launchers (`magy`, `mcodex`, `mclaude`)."""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import sys
import termios
import time
import tomllib
import tty
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, TextIO

from mem.core.errors import FrozenPolicyError, MemError
from mem.drivers.claude_hooks import prepare_claude_plugin_dir
from mem.drivers.codex_hooks import (
    CodexHooksDisabledError,
    CodexHooksUnsupportedError,
    are_codex_hooks_trusted,
    install_codex_hooks,
)
from mem.drivers.shared import prepare_session_payload
from mem.store.io import atomic_write_json, atomic_write_text
from mem.store.loader import (
    FrozenManifest,
    active_frozen_manifest,
    load_store_graph,
    load_workspace_manifest,
)
from mem.store.publish import load_published_manifest
from mem.store.runtime import state_root

AGY_UTILITY_SUBCOMMANDS = {
    "acp", "agent", "agents", "changelog", "conversations", "help", "install",
    "mcp", "mic-serve", "models", "plugin", "plugins", "remote-control",
    "update", "usage",
}
AGY_VALUE_OPTIONS = {
    "--add-dir", "--agent", "--conversation", "--effort", "--input-format",
    "--json-schema", "--log-file", "--mode", "--model", "--new-project",
    "--output-format", "--print", "-p", "--print-timeout", "--project",
    "--prompt", "--prompt-interactive", "-i", "--resume", "-r", "--settings",
}
CODEX_UTILITY_SUBCOMMANDS = {
    "login", "logout", "mcp", "plugin", "mcp-server", "app-server",
    "remote-control", "completion", "update", "doctor", "sandbox", "debug",
    "apply", "archive", "delete", "unarchive", "exec-server", "features",
    "help", "queue", "migrate-rollouts", "migrate-nfs-db",
}
CODEX_VALUE_OPTIONS = {
    "-c", "--config", "--enable", "--disable", "--remote",
    "--remote-auth-token-env", "-i", "--image", "-m", "--model",
    "--local-provider", "-p", "--profile", "-s", "--sandbox",
    "-a", "--ask-for-approval", "-C", "--cd", "--add-dir",
}
CLAUDE_UTILITY_SUBCOMMANDS = {
    "auth", "config", "doctor", "install", "mcp", "migrate-installer",
    "plugin", "setup-token", "update", "upgrade", "help",
}
CLAUDE_VALUE_OPTIONS = {
    "--add-dir", "--agent", "--agents", "--allowedTools", "--append-system-prompt",
    "--append-system-prompt-file", "--betas", "--debug-file", "--disallowedTools",
    "--effort", "--fallback-model", "--file", "--from-pr", "--input-format",
    "--json-schema", "--max-budget-usd", "--mcp-config", "--model", "--name",
    "--output-format", "--permission-mode", "--plugin-dir", "-r", "--resume",
    "--session-id", "--setting-sources", "--settings", "--system-prompt",
    "--system-prompt-file", "--tools",
}
STALE_SESSION_ENV_KEYS = (
    "MEM_API_VERSION",
    "MEM_CLIENT",
    "MEM_PROFILE",
    "MEM_MODE",
    "MEM_SNAPSHOT",
    "MEM_SESSION_ID",
    "MEM_GENERATION_ID",
    "MEM_WORKSPACE",
    "MEM_AGY_HOOKS",
    "MEM_CODEX_HOOKS",
    "MEM_CLAUDE_HOOKS",
    "MEM_CONVERSATION_ID",
    "MEM_LAUNCH_NONCE",
    "MEM_EXPLICIT_PROFILE",
    "MEM_OWNER_PID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_SESSION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
    "MEMORY_AGY_HOOKS",
    "MEMORY_FRAMEWORK_ROOT",
    "MEMORY_WORKSPACE",
    "MEMORY_TASK",
    "MEMORY_MODE",
    "MEMORY_CLIENT",
    "MEMORY_MAIN_WORKSPACE",
)
BUILTIN_SPECS = (
    ("all-lazy", "All entries on-demand (lightweight)"),
    ("all-eager", "All entries preloaded"),
    ("none", "No memory injected"),
)
STALE_ARTIFACT_TTL_SECS = 24 * 3600


class LaunchCancelled(MemError):
    """User cancelled interactive profile selection before launching client."""


@dataclass(frozen=True)
class ChoiceItem:
    store: str
    workspace: Path | None
    profile: str
    title: str
    group: str
    built_in: bool = False


def _user_config_path() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(cfg_home).expanduser() if cfg_home else (Path.home() / ".config")
    return base / "mem" / "config.toml"


def _read_default_workspace_from_config() -> str:
    env_def = os.environ.get("MEM_DEFAULT_WORKSPACE", "").strip()
    if env_def:
        return env_def
    cfg_path = _user_config_path()
    if not cfg_path.is_file():
        return ""
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        val = data.get("default_workspace")
        return str(val).strip() if isinstance(val, str) else ""
    except Exception:
        return ""


def _members_from_workspace_toml(root: Path) -> list[Path]:
    wdata = load_workspace_manifest(root)
    out: list[Path] = []
    seen: set[Path] = set()
    root_res = root.resolve()
    if (root_res / ".memory" / "memory.toml").is_file():
        out.append(root_res)
        seen.add(root_res)
    for rel in wdata.get("members") or []:
        m = (root / str(rel)).resolve()
        if m in seen:
            continue
        if (m / ".memory" / "memory.toml").is_file():
            out.append(m)
            seen.add(m)
    return out


def _try_workspace_toml_members(root: Path) -> list[Path]:
    """Resolve `workspace.toml` members (+ optional root store); fall back to healthy root store if manifest is corrupt."""
    has_root_store = (root / ".memory" / "memory.toml").is_file()
    try:
        members = _members_from_workspace_toml(root)
    except (MemError, OSError, ValueError, RuntimeError) as exc:
        if has_root_store:
            sys.stderr.write(
                f"[mem] warning: ignoring corrupt workspace.toml at {root / 'workspace.toml'} ({exc}); "
                f"falling back to root store {root}\n"
            )
            return [root.resolve()]
        raise
    if members:
        return members
    return [root.resolve()] if has_root_store else []


def _has_declared_workspace_members(ws: Path) -> bool:
    """True if `ws` is a `workspace.toml` root declaring at least one distinct member path."""
    if not (ws / "workspace.toml").is_file():
        return False
    try:
        wdata = load_workspace_manifest(ws)
    except (MemError, OSError, ValueError, RuntimeError):
        return False
    root_res = ws.resolve()
    for rel in wdata.get("members") or []:
        try:
            if (ws / str(rel)).resolve() != root_res:
                return True
        except (OSError, ValueError, RuntimeError):
            return True
    return False


def discover_launch_workspaces(
    *,
    explicit_workspace: str | None = None,
    cwd: Path | None = None,
) -> list[Path]:
    """Discover v4 `.memory/memory.toml` workspaces via `--mem-ws`, cwd walk-up, or `~/.config/mem/config.toml`.

    When a directory contains both `workspace.toml` and a root `.memory/memory.toml` (e.g. a
    `workspace-leader` store), `workspace.toml` is expanded into `[root, *members]` so both the root
    leader store (first) and every declared member store remain directly launchable with native local
    entries and mainline write targets. A corrupt `workspace.toml` falls back to a healthy root store.
    Use `<root-store>:<imported-store>:<profile>` for an explicit root-scoped shared-only view.
    """
    if explicit_workspace:
        p = Path(explicit_workspace).expanduser().resolve()
        if (p / "workspace.toml").is_file():
            members = _try_workspace_toml_members(p)
            if members:
                return members
        if (p / ".memory" / "memory.toml").is_file():
            return [p]
        raise MemError(f"No v4 `.memory/memory.toml` or `workspace.toml` found at {p}")

    cur = (cwd or Path.cwd()).expanduser().resolve()
    for cand in (cur, *cur.parents):
        if (cand / "workspace.toml").is_file():
            members = _try_workspace_toml_members(cand)
            if members:
                return members
        if (cand / ".memory" / "memory.toml").is_file():
            return [cand]

    fallback = _read_default_workspace_from_config()
    if fallback:
        fp = Path(fallback).expanduser().resolve()
        if (fp / "workspace.toml").is_file():
            members = _try_workspace_toml_members(fp)
            if members:
                return members
        if (fp / ".memory" / "memory.toml").is_file():
            return [fp]
    return []


def _published_profiles_for_workspace(ws: Path) -> tuple[str, dict[str, dict[str, Any]]]:
    """Load `(store_id, profiles_map)` from published snapshot when available, falling back to store graph."""
    try:
        manifest = load_published_manifest(repo_root=ws, shared_only=False)
        profs = manifest.get("profiles") or {}
        if isinstance(profs, dict) and profs:
            return str(manifest["store"]), profs
    except Exception:
        pass
    graph = load_store_graph(ws, include_local=True)
    store_id = graph.primary.config.store
    out: dict[str, dict[str, Any]] = {}
    for pid, prof in graph.primary.profiles.items():
        out[pid] = {"profile": {"id": pid, "title": prof.title, "built_in": prof.built_in}}
    for up_id, up_store in graph.stores.items():
        if up_id == store_id:
            continue
        for pid, prof in up_store.profiles.items():
            if not prof.built_in:
                out[f"{up_id}:{pid}"] = {"profile": {"id": f"{up_id}:{pid}", "title": prof.title, "built_in": False}}
    for pid, title in BUILTIN_SPECS:
        out.setdefault(pid, {"profile": {"id": pid, "title": title, "built_in": True}})
    return store_id, out


def collect_choices(
    workspaces: list[Path],
    *,
    frozen: FrozenManifest | None = None,
) -> list[ChoiceItem]:
    """Build ordered interactive choices from frozen manifest or published workspaces."""
    if frozen is not None:
        manifest = load_published_manifest(shared_only=True, frozen=frozen)
        store_id = str(manifest.get("store") or "frozen")
        profs = manifest.get("profiles") or {}
        items: list[ChoiceItem] = []
        for pid in sorted(frozen.allowed_profiles):
            pmeta = (profs.get(pid) or {}).get("profile") or {}
            is_builtin = bool(pmeta.get("built_in", pid in {"all-lazy", "all-eager", "none"}))
            items.append(
                ChoiceItem(
                    store=store_id,
                    workspace=None,
                    profile=pid,
                    title=str(pmeta.get("title") or pid),
                    group="frozen",
                    built_in=is_builtin,
                )
            )
        return items

    if not workspaces:
        return []

    multi = len(workspaces) > 1
    standard_items: list[ChoiceItem] = []
    imported_items: list[ChoiceItem] = []
    default_ws = workspaces[0]
    default_store = ""
    load_errors: list[tuple[Path, Exception]] = []

    for ws in workspaces:
        try:
            store_id, profs = _published_profiles_for_workspace(ws)
        except (MemError, OSError) as exc:
            if not multi:
                raise
            load_errors.append((ws, exc))
            sys.stderr.write(f"[mem] warning: skipping unreadable workspace member {ws}: {exc}\n")
            continue
        if not default_store:
            default_store = store_id
            default_ws = ws
        for pid in sorted(profs.keys()):
            pmeta = (profs[pid] or {}).get("profile") or {}
            if bool(pmeta.get("built_in", pid in {"all-lazy", "all-eager", "none"})):
                continue
            title = str(pmeta.get("title") or pid)
            if ":" in pid:
                if not multi:
                    imported_items.append(
                        ChoiceItem(
                            store=store_id,
                            workspace=ws,
                            profile=pid,
                            title=title,
                            group="imported",
                            built_in=False,
                        )
                    )
                continue
            standard_items.append(
                ChoiceItem(
                    store=store_id,
                    workspace=ws,
                    profile=pid,
                    title=title,
                    group=store_id,
                    built_in=False,
                )
            )

    if not default_store and load_errors:
        raise load_errors[0][1]

    builtin_items = [
        ChoiceItem(
            store=default_store,
            workspace=default_ws,
            profile=pid,
            title=title,
            group=f"built-in ({default_store})" if multi else "built-in",
            built_in=True,
        )
        for pid, title in BUILTIN_SPECS
    ]
    return [*standard_items, *builtin_items, *imported_items]


def resolve_explicit_choice(
    spec: str,
    workspaces: list[Path],
    *,
    frozen: FrozenManifest | None = None,
) -> ChoiceItem:
    """Resolve explicit `--profile <id>` or `<store>:<profile>` across all discovered member stores."""
    if frozen is not None:
        if spec not in frozen.allowed_profiles:
            raise FrozenPolicyError(
                f"Profile {spec!r} is forbidden by frozen manifest (allowed: {sorted(frozen.allowed_profiles)})"
            )
        items = collect_choices([], frozen=frozen)
        for it in items:
            if it.profile == spec:
                return it
        return ChoiceItem(store="frozen", workspace=None, profile=spec, title=spec, group="frozen")

    if not workspaces:
        raise MemError(f"Cannot resolve --profile {spec!r}: no v4 `.memory/memory.toml` store found.")

    catalog_by_ws: list[tuple[Path, str, dict[str, dict[str, Any]]]] = []
    load_errors: list[tuple[Path, Exception]] = []
    for ws in workspaces:
        try:
            sid, profs = _published_profiles_for_workspace(ws)
        except (MemError, OSError) as exc:
            if len(workspaces) == 1:
                raise
            load_errors.append((ws, exc))
            sys.stderr.write(f"[mem] warning: skipping unreadable workspace member {ws}: {exc}\n")
            continue
        catalog_by_ws.append((ws, sid, profs))
    if not catalog_by_ws and load_errors:
        raise load_errors[0][1]

    # 1. Exact `<store>:<profile>` match against member store ID (supports `cannbench:all-eager` & `ws-root:cannbench:op-dev`).
    # Fail closed if multiple workspace members share the same store ID and both provide the target profile.
    if ":" in spec:
        head, tail = spec.split(":", 1)
        matches: list[ChoiceItem] = []
        for ws, sid, profs in catalog_by_ws:
            if sid == head and tail in profs:
                pmeta = (profs[tail] or {}).get("profile") or {}
                matches.append(
                    ChoiceItem(
                        store=sid,
                        workspace=ws,
                        profile=tail,
                        title=str(pmeta.get("title") or tail),
                        group=sid,
                        built_in=bool(pmeta.get("built_in", False)),
                    )
                )
        if len(matches) > 1:
            locs = ", ".join(str(m.workspace) for m in matches)
            raise MemError(
                f"Ambiguous qualified profile {spec!r}: duplicate store ID {head!r} found in [{locs}]. "
                "Use distinct store IDs or pass --mem-ws <member_dir>."
            )
        if len(matches) == 1:
            return matches[0]

    # 2. Direct profile key match across member stores (first matching member wins).
    # In multi-member workspaces (including a workspace.toml root whose declared member(s) are
    # missing/unreadable), NEVER fall back to an imported `<member>:<prof>` key inside another
    # store — callers wanting the root-scoped imported view must pass `<root-store>:<member>:<prof>`
    # (matched in Step 1 above).
    is_multi_context = len(workspaces) > 1 or (
        len(workspaces) == 1 and _has_declared_workspace_members(workspaces[0])
    )
    if not (":" in spec and is_multi_context):
        for ws, sid, profs in catalog_by_ws:
            if spec in profs:
                pmeta = (profs[spec] or {}).get("profile") or {}
                return ChoiceItem(
                    store=sid,
                    workspace=ws,
                    profile=spec,
                    title=str(pmeta.get("title") or spec),
                    group=sid,
                    built_in=bool(pmeta.get("built_in", False)),
                )

    avail = sorted({f"{sid}:{p}" if len(catalog_by_ws) > 1 else p for _, sid, profs in catalog_by_ws for p in profs})
    err_hint = ""
    if load_errors:
        bad = "; ".join(f"{w}: {e}" for w, e in load_errors)
        err_hint = f" (skipped unreadable member(s): {bad})"
    raise MemError(f"Unknown memory profile {spec!r}. Available: {', '.join(avail[:20])}{err_hint}")


def _last_choice_path(base: Path | None = None) -> Path:
    return (base or state_root()) / "launcher_last.json"


def _load_last_choice(cwd_key: str, base: Path | None = None) -> dict[str, str] | None:
    p = _last_choice_path(base)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        val = data.get(cwd_key)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def _save_last_choice(cwd_key: str, workspace: Path | None, profile: str, mode: str, base: Path | None = None) -> None:
    if workspace is None:
        return
    p = _last_choice_path(base)
    data: dict[str, Any] = {}
    if p.is_file():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data[cwd_key] = {
        "workspace": str(workspace),
        "profile": profile,
        "mode": mode,
    }
    try:
        atomic_write_json(p, data, mode=0o600)
    except OSError:
        pass


def _find_default_index(items: list[ChoiceItem], cwd_key: str) -> tuple[int, str | None]:
    last = _load_last_choice(cwd_key)
    if last:
        for idx, it in enumerate(items):
            if str(it.workspace) == last.get("workspace") and it.profile == last.get("profile"):
                return idx, last.get("mode")
    for idx, it in enumerate(items):
        if it.profile == "all-lazy":
            return idx, None
    return 0, None


@contextmanager
def _tty_streams() -> Iterator[tuple[TextIO, TextIO, bool]]:
    """Yield `(in_stream, out_stream, can_raw_tty)` ensuring redirected stdout/stderr never swallows picker output."""
    opened: list[TextIO] = []
    try:
        if sys.stdin.isatty():
            in_s: TextIO = sys.stdin
        else:
            in_s = open("/dev/tty", "r", encoding="utf-8", buffering=1)
            opened.append(in_s)

        if sys.stderr.isatty():
            out_s: TextIO = sys.stderr
        elif sys.stdout.isatty():
            out_s = sys.stdout
        else:
            out_s = open("/dev/tty", "w", encoding="utf-8", buffering=1)
            opened.append(out_s)
        yield in_s, out_s, True
    finally:
        for fh in opened:
            try:
                fh.close()
            except OSError:
                pass


def _sanitize_text(text: str) -> str:
    """Strip ANSI escapes and control chars before rendering into terminal UI."""
    return "".join(ch if (ch >= " " and ch != "\x7f") else " " for ch in text)


def _display_width(text: str) -> int:
    w = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _clip_display(text: str, max_cols: int) -> str:
    clean = _sanitize_text(text)
    if max_cols <= 1:
        return ""
    if _display_width(clean) <= max_cols:
        return clean
    out: list[str] = []
    used = 0
    limit = max_cols - 1
    for ch in clean:
        cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def _read_key(fd: int, wake_r: int | None = None) -> str:
    """Read one logical keystroke from raw TTY fd; consume complete CSI/SS3 sequences cleanly."""
    watch = [fd] if wake_r is None else [fd, wake_r]
    while True:
        try:
            rlist, _, _ = select.select(watch, [], [])
        except InterruptedError:
            return "RESIZE"
        if wake_r is not None and wake_r in rlist:
            try:
                os.read(wake_r, 64)
            except OSError:
                pass
            return "RESIZE"
        if fd in rlist:
            break

    b = os.read(fd, 1)
    if not b:
        return "EOF"
    raw0 = b[0]
    if raw0 == 0x03:
        return "CTRL_C"
    if raw0 == 0x04:
        return "EOF"
    if raw0 in (0x0D, 0x0A):
        return "ENTER"
    if raw0 == 0x09:
        return "TAB"
    if raw0 in (0x7F, 0x08):
        return "BACKSPACE"
    if raw0 == 0x1B:
        r1, _, _ = select.select([fd], [], [], 0.04)
        if not r1:
            return "ESC"
        nxt = os.read(fd, 1)
        if not nxt:
            return "ESC"
        if nxt == b"[":
            seq = bytearray()
            while len(seq) < 16:
                rn, _, _ = select.select([fd], [], [], 0.03)
                if not rn:
                    break
                c = os.read(fd, 1)
                if not c:
                    break
                seq.extend(c)
                # CSI final byte is in 0x40..0x7E
                if 0x40 <= c[0] <= 0x7E:
                    break
            if seq == b"A":
                return "UP"
            if seq == b"B":
                return "DOWN"
            return "IGNORE"
        if nxt == b"O":
            r2, _, _ = select.select([fd], [], [], 0.03)
            if r2:
                code = os.read(fd, 1)
                if code == b"A":
                    return "UP"
                if code == b"B":
                    return "DOWN"
            return "IGNORE"
        # Consume trailing bytes of any other escape sequence so it never cancels
        while True:
            rx, _, _ = select.select([fd], [], [], 0.01)
            if not rx:
                break
            if not os.read(fd, 1):
                break
        return "IGNORE"
    # Consume remaining UTF-8 continuation bytes cleanly without raising on non-ASCII chars
    if raw0 >= 0x80:
        extra = 1 if (raw0 & 0xE0) == 0xC0 else (2 if (raw0 & 0xF0) == 0xE0 else 3)
        for _ in range(extra):
            rx, _, _ = select.select([fd], [], [], 0.01)
            if not rx:
                break
            os.read(fd, 1)
        return "IGNORE"
    return chr(raw0)


def _format_display_path(path: Path, cwd: Path | None = None) -> str:
    """Format a path relative to cwd when nearby, otherwise `~`-shortened."""
    base = (cwd or Path.cwd()).expanduser().resolve()
    target = path.expanduser().resolve()
    try:
        rel = os.path.relpath(str(target), str(base))
        if not rel.startswith(f"..{os.sep}..{os.sep}.."):
            return rel
    except ValueError:
        pass
    try:
        return "~/" + target.relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return str(target)


def _render_menu_lines(
    client: str,
    items: list[ChoiceItem],
    selected: int,
    mode: str,
    digit_buf: str,
    *,
    locked_readonly: bool = False,
    cols: int = 80,
    max_rows: int = 24,
) -> list[str]:
    width = max(4, cols - 1)
    mode_plain = f"[mode: {mode}{' (frozen)' if locked_readonly else ''}]"
    mode_ansi = f"\033[33m{mode}\033[0m" if mode == "readonly" else f"\033[32m{mode}\033[0m"
    hint = "↑/↓ or 1-N, Enter=launch, q=cancel" if locked_readonly else "↑/↓ or 1-N, Enter=launch, m=mode, q=cancel"
    if digit_buf:
        hint = f"jump={digit_buf} (Enter=launch, Backspace=clear)"
    header_plain = f"Memory v4 ({client})  {mode_plain}  {hint}"
    if _display_width(header_plain) <= width:
        header = f"\033[1mMemory v4 ({client})\033[0m  [mode: {mode_ansi}{' (frozen)' if locked_readonly else ''}]  \033[2m{hint}\033[0m"
    else:
        header = f"\033[1m{_clip_display(header_plain, width)}\033[0m"

    body_rows: list[tuple[int | None, str]] = []
    last_group: str | None = None
    multi_store = len({it.workspace for it in items if it.workspace is not None}) > 1
    sel_row_idx = 0

    for idx, item in enumerate(items):
        if item.group != last_group:
            if last_group is not None:
                body_rows.append((None, ""))
            g_text = (
                f"[{item.group}] {_format_display_path(item.workspace)}"
                if (multi_store and not item.built_in and item.workspace)
                else f"[{item.group}]"
            )
            body_rows.append((None, f"  \033[2m{_clip_display(g_text, max(1, width - 2))}\033[0m"))
            last_group = item.group
        num = idx + 1
        desc = item.title if item.title and item.title != item.profile else ""
        prefix = f"▸ {num:>2d}. " if idx == selected else f"  {num:>2d}. "
        raw_content = f"{item.profile:<22s} {desc}".rstrip() if desc else item.profile
        line_plain = _clip_display(prefix + raw_content, max(1, width - 2))
        if idx == selected:
            sel_row_idx = len(body_rows)
            body_rows.append((idx, f"  \033[1;36m{line_plain}\033[0m"))
        else:
            body_rows.append((idx, f"  {line_plain}"))

    # Height-limited viewport strictly bounded to `max(1, max_rows - 1)` total lines (audit P2)
    max_total = max(1, max_rows - 1)
    if max_total <= 1:
        return [header]
    avail_no_footer = max_total - 1
    if len(body_rows) <= avail_no_footer:
        return [header, *(ln for _, ln in body_rows)]
    if max_total <= 2:
        # 2 rows total: header + selected line only
        return [header, body_rows[sel_row_idx][1]]
    avail = max_total - 2  # reserve 1 row for header + 1 row for footer
    half = avail // 2
    start = max(0, min(sel_row_idx - half, len(body_rows) - avail))
    visible = [ln for _, ln in body_rows[start : start + avail]]
    footer = f"\033[2m{_clip_display(f'  ({selected + 1}/{len(items)} — scroll ↑/↓)', width)}\033[0m"
    return [header, *visible, footer]


def interactive_pick(
    *,
    client: str,
    items: list[ChoiceItem],
    default_index: int = 0,
    initial_mode: str = "mainline",
    locked_readonly: bool = False,
    in_stream: TextIO | None = None,
    out_stream: TextIO | None = None,
    allow_raw: bool = True,
) -> tuple[ChoiceItem, str]:
    """Interactive terminal menu with ↑/↓, j/k, ASCII 0-9 jump + Enter, m/Tab mode toggle, and line fallback."""
    if not items:
        raise MemError("No memory profiles available to select")
    idx = max(0, min(default_index, len(items) - 1))
    mode = "readonly" if locked_readonly else initial_mode

    if in_stream is not None and out_stream is not None:
        return _pick_with_streams(
            client=client,
            items=items,
            selected=idx,
            mode=mode,
            locked_readonly=locked_readonly,
            in_stream=in_stream,
            out_stream=out_stream,
            allow_raw=allow_raw,
        )

    try:
        with _tty_streams() as (tin, tout, can_raw):
            return _pick_with_streams(
                client=client,
                items=items,
                selected=idx,
                mode=mode,
                locked_readonly=locked_readonly,
                in_stream=tin,
                out_stream=tout,
                allow_raw=allow_raw and can_raw,
            )
    except OSError as exc:
        raise MemError(
            f"No interactive terminal available to select a memory profile for {client}.\n"
            f"Pass --profile <id>, or run with --list."
        ) from exc


def _pick_with_streams(
    *,
    client: str,
    items: list[ChoiceItem],
    selected: int,
    mode: str,
    locked_readonly: bool,
    in_stream: TextIO,
    out_stream: TextIO,
    allow_raw: bool,
) -> tuple[ChoiceItem, str]:
    use_raw = False
    fd = -1
    if allow_raw:
        try:
            fd = in_stream.fileno()
            if os.isatty(fd):
                termios.tcgetattr(fd)
                use_raw = True
        except Exception:
            use_raw = False

    if not use_raw:
        return _pick_line_mode(client, items, selected, mode, locked_readonly, in_stream, out_stream)

    old_attrs = termios.tcgetattr(fd)
    digit_buf = ""
    rendered_lines = 0
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    saved_handlers: dict[int, Any] = {}
    can_set_signals = False
    try:
        def _on_term(signum: int, _frame: Any) -> None:
            raise LaunchCancelled(f"Launch cancelled (signal {signum}).")

        def _on_winch(_signum: int, _frame: Any) -> None:
            try:
                os.write(wake_w, b"w")
            except OSError:
                pass

        for sig, fn in ((signal.SIGTERM, _on_term), (signal.SIGHUP, _on_term), (signal.SIGWINCH, _on_winch)):
            saved_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, fn)
        can_set_signals = True
    except ValueError:
        # Non-main thread (e.g., unit test thread) cannot install signal handlers
        can_set_signals = False

    try:
        tty.setraw(fd)
        out_stream.write("\033[?25l")
        while True:
            try:
                ts = os.get_terminal_size(out_stream.fileno())
                cols, rows = ts.columns, ts.lines
            except OSError:
                ts = shutil.get_terminal_size(fallback=(80, 24))
                cols, rows = ts.columns, ts.lines

            lines = _render_menu_lines(
                client,
                items,
                selected,
                mode,
                digit_buf,
                locked_readonly=locked_readonly,
                cols=cols,
                max_rows=rows,
            )
            if rendered_lines > 0:
                if rendered_lines > 1:
                    out_stream.write(f"\033[{rendered_lines - 1}A")
                out_stream.write("\r")
            for row_i, ln in enumerate(lines):
                suffix = "\r\n" if row_i < len(lines) - 1 else ""
                out_stream.write(f"\r\033[2K{ln}{suffix}")
            if rendered_lines > len(lines):
                extra = rendered_lines - len(lines)
                for _ in range(extra):
                    out_stream.write("\r\n\033[2K")
                out_stream.write(f"\033[{extra}A\r")
            out_stream.flush()
            rendered_lines = len(lines)

            key = _read_key(fd, wake_r if can_set_signals else None)
            if key in ("IGNORE", "RESIZE"):
                continue
            if key in ("CTRL_C", "EOF", "ESC", "q", "Q"):
                raise LaunchCancelled("Launch cancelled.")
            if key == "ENTER":
                return items[selected], mode
            if key in ("UP", "k", "K"):
                digit_buf = ""
                selected = (selected - 1) % len(items)
            elif key in ("DOWN", "j", "J"):
                digit_buf = ""
                selected = (selected + 1) % len(items)
            elif key in ("m", "M", "TAB") and not locked_readonly:
                digit_buf = ""
                mode = "readonly" if mode == "mainline" else "mainline"
            elif key == "BACKSPACE":
                digit_buf = digit_buf[:-1]
                if digit_buf:
                    n = int(digit_buf)
                    if 1 <= n <= len(items):
                        selected = n - 1
            elif len(key) == 1 and "0" <= key <= "9":
                cand_buf = digit_buf + key
                n = int(cand_buf)
                if 1 <= n <= len(items):
                    digit_buf = cand_buf
                    selected = n - 1
                else:
                    n1 = int(key)
                    if 1 <= n1 <= len(items):
                        digit_buf = key
                        selected = n1 - 1
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass
        try:
            if rendered_lines > 0:
                if rendered_lines > 1:
                    out_stream.write(f"\033[{rendered_lines - 1}A")
                out_stream.write("\r")
                for row_i in range(rendered_lines):
                    out_stream.write("\r\033[2K" + ("\r\n" if row_i < rendered_lines - 1 else ""))
                if rendered_lines > 1:
                    out_stream.write(f"\033[{rendered_lines - 1}A")
                out_stream.write("\r")
            out_stream.write("\033[?25h")
            out_stream.flush()
        except Exception:
            pass
        if can_set_signals:
            for sig, prev in saved_handlers.items():
                try:
                    signal.signal(sig, prev)
                except Exception:
                    pass
        for pfd in (wake_r, wake_w):
            try:
                os.close(pfd)
            except OSError:
                pass


def _pick_line_mode(
    client: str,
    items: list[ChoiceItem],
    selected: int,
    mode: str,
    locked_readonly: bool,
    in_stream: TextIO,
    out_stream: TextIO,
) -> tuple[ChoiceItem, str]:
    out_stream.write(f"Memory v4 ({client}) [mode: {mode}{' (frozen)' if locked_readonly else ''}]\n")
    last_group: str | None = None
    for idx, item in enumerate(items, start=1):
        if item.group != last_group:
            out_stream.write(f"  [{item.group}]\n")
            last_group = item.group
        mark = "*" if (idx - 1) == selected else " "
        desc = f" — {item.title}" if item.title and item.title != item.profile else ""
        out_stream.write(f" {mark}{idx:>2d}. {item.profile}{desc}\n")
    out_stream.write(f"Profile [1-{len(items)}, Enter={selected + 1}, q=cancel]: ")
    out_stream.flush()
    raw = in_stream.readline()
    if raw == "":
        raise LaunchCancelled("Launch cancelled.")
    choice = raw.strip()
    if not choice:
        return items[selected], mode
    if choice.lower() in ("q", "quit", "cancel"):
        raise LaunchCancelled("Launch cancelled.")
    if choice.isascii() and choice.isdigit():
        num = int(choice)
        if 1 <= num <= len(items):
            return items[num - 1], mode
        raise MemError(f"Selection out of range: {num} (expected 1..{len(items)})")
    for item in items:
        if item.profile == choice or f"{item.store}:{item.profile}" == choice:
            return item, mode
    raise MemError(f"Unknown profile selection: {choice!r}")


def _parse_launcher_args(argv: list[str]) -> dict[str, Any]:
    """Parse leading-prefix pure v4 launcher flags (`--profile`, `--mem-mode`, `--mem-ws`, `--list`, `--raw`, `--`).

    Stops immediately at the first non-launcher token so native client flags/prompts are never altered.
    """
    profile: str | None = None
    mode: str | None = None
    workspace: str | None = None
    raw = False
    list_only = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg == "--raw":
            raw = True
            i += 1
            break
        if arg == "--frozen-manifest" or arg.startswith("--frozen-manifest="):
            raise FrozenPolicyError(
                "Frozen mode is activated only via the grader-owned MEM_FROZEN_MANIFEST environment variable."
            )
        if arg == "--list":
            list_only = True
            i += 1
            continue
        if arg == "--mem-ws":
            if i + 1 >= len(argv):
                raise MemError("--mem-ws requires a path")
            workspace = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--mem-ws="):
            workspace = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--profile":
            if i + 1 >= len(argv):
                raise MemError("--profile requires a profile ID")
            profile = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--profile="):
            profile = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--mem-mode":
            if i + 1 >= len(argv):
                raise MemError("--mem-mode requires 'mainline' or 'readonly'")
            mode = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--mem-mode="):
            mode = arg.split("=", 1)[1]
            i += 1
            continue
        break

    return {
        "profile": profile,
        "mode": mode,
        "workspace": workspace,
        "raw": raw,
        "list_only": list_only,
        "remaining": argv[i:],
    }


def _is_passthrough_utility(client: str, remaining: list[str]) -> bool:
    """Detect help/version flags or utility subcommands across leading native client options."""
    if not remaining:
        return False
    val_opts = {
        "agy": AGY_VALUE_OPTIONS,
        "codex": CODEX_VALUE_OPTIONS,
        "claude": CLAUDE_VALUE_OPTIONS,
    }.get(client, set())
    util_cmds = {
        "agy": AGY_UTILITY_SUBCOMMANDS,
        "codex": CODEX_UTILITY_SUBCOMMANDS,
        "claude": CLAUDE_UTILITY_SUBCOMMANDS,
    }.get(client, set())

    i = 0
    first_positional: str | None = None
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--":
            break
        if tok in ("-h", "--help", "-V", "--version") or (client == "claude" and tok == "-v"):
            return True
        if tok.startswith("-"):
            name, eq, _ = tok.partition("=")
            if not eq and name in val_opts:
                i += 2
                continue
            i += 1
            continue
        if first_positional is None:
            first_positional = tok
            if tok in util_cmds:
                return True
        i += 1
    return False


def _clean_child_env(base_env: dict[str, str], *, keep_frozen: bool = True) -> dict[str, str]:
    env = dict(base_env)
    for k in STALE_SESSION_ENV_KEYS:
        env.pop(k, None)
    if not keep_frozen:
        env.pop("MEM_FROZEN_MANIFEST", None)
        env.pop("MEM_FROZEN_SHA256", None)
    return env


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_launcher_artifact_name(name: str, suffix: str) -> int | None:
    """Return owner PID if filename strictly matches `mem-<pid>-<8hex><suffix>`, else None."""
    if not (name.startswith("mem-") and name.endswith(suffix)):
        return None
    stem = name[len("mem-") : -len(suffix)]
    parts = stem.split("-")
    if len(parts) != 2:
        return None
    pid_s, hex_s = parts
    if not (pid_s.isascii() and pid_s.isdigit() and len(hex_s) == 8 and all(c in "0123456789abcdef" for c in hex_s)):
        return None
    return int(pid_s)


def _reclaim_stale_files(
    directory: Path,
    *,
    suffix: str,
    require_symlink_into: Path | None = None,
) -> None:
    """Reclaim ONLY verified launcher-owned artifacts whose owning PID has exited (never touch live or user files)."""
    if not directory.is_dir():
        return
    managed_root = require_symlink_into.resolve() if require_symlink_into is not None else None
    for p in directory.iterdir():
        pid = _is_launcher_artifact_name(p.name, suffix)
        if pid is None:
            continue
        if managed_root is not None:
            if not p.is_symlink():
                continue
            try:
                target = p.resolve(strict=False)
                if managed_root not in target.parents:
                    continue
            except OSError:
                continue
        if _pid_is_alive(pid):
            continue
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _extract_codex_native_profile(remaining: list[str]) -> tuple[str | None, list[str]]:
    """Extract a native Codex `-p`/`--profile` option from `remaining` so memory composes cleanly without collision."""
    out: list[str] = []
    native_prof: str | None = None
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--":
            out.extend(remaining[i:])
            break
        if tok in ("-p", "--profile") and i + 1 < len(remaining):
            native_prof = remaining[i + 1]
            i += 2
            continue
        if tok.startswith("--profile="):
            native_prof = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-p") and len(tok) > 2:
            native_prof = tok[2:]
            i += 1
            continue
        out.append(tok)
        i += 1
    return native_prof, out


def _toml_literal(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_literal(x) for x in val) + "]"
    if isinstance(val, dict):
        inner = ", ".join(f"{json.dumps(str(k))} = {_toml_literal(v)}" for k, v in val.items())
        return "{" + inner + "}"
    return json.dumps(str(val), ensure_ascii=False)


def _toml_key(key: str) -> str:
    if key and all(c.isascii() and (c.isalnum() or c in ("_", "-")) for c in key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _dump_toml_table(data: dict[str, Any], prefix: tuple[str, ...] = ()) -> list[str]:
    """Serialize a TOML dict strictly emitting all non-table keys BEFORE any `[table]` headers."""
    lines: list[str] = []
    subtables: list[tuple[str, dict[str, Any]]] = []
    for k, v in data.items():
        if isinstance(v, dict):
            subtables.append((str(k), v))
        else:
            lines.append(f"{_toml_key(str(k))} = {_toml_literal(v)}")
    for k, sub in subtables:
        header = ".".join(_toml_key(p) for p in (*prefix, k))
        lines.append("")
        lines.append(f"[{header}]")
        lines.extend(_dump_toml_table(sub, (*prefix, k)))
    return lines


def _load_codex_profile_overlay(codex_home: Path, native_prof: str | None) -> dict[str, Any]:
    """Load effective Codex settings & developer_instructions from `$CODEX_HOME/config.toml` and optional native profile."""
    overlay: dict[str, Any] = {}
    base_inst = ""
    found_native = native_prof is None
    cfg = codex_home / "config.toml"
    if cfg.is_file():
        try:
            parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except Exception as exc:
            if native_prof is not None:
                raise MemError(f"Failed to parse {cfg} while loading Codex profile {native_prof!r}: {exc}") from exc
            parsed = {}
        existing = parsed.get("developer_instructions")
        if isinstance(existing, str) and existing.strip():
            base_inst = existing.strip()
        if native_prof:
            profs = parsed.get("profiles")
            if isinstance(profs, dict) and native_prof in profs:
                if not isinstance(profs[native_prof], dict):
                    raise MemError(f"Malformed Codex profile {native_prof!r} in {cfg}")
                overlay.update(profs[native_prof])
                found_native = True
    if native_prof:
        standalone = codex_home / f"{native_prof}.config.toml"
        if standalone.is_file():
            try:
                sp = tomllib.loads(standalone.read_text(encoding="utf-8"))
            except Exception as exc:
                raise MemError(f"Failed to parse Codex profile file {standalone}: {exc}") from exc
            if not isinstance(sp, dict):
                raise MemError(f"Malformed Codex profile file {standalone}")
            overlay.update(sp)
            found_native = True
    if not found_native:
        raise MemError(f"Requested Codex profile {native_prof!r} not found in {codex_home}")
    if isinstance(overlay.get("developer_instructions"), str) and overlay["developer_instructions"].strip():
        base_inst = overlay["developer_instructions"].strip()
    overlay["_base_developer_instructions"] = base_inst
    return overlay


def _prepare_codex_profile_file(
    instructions: str,
    env: dict[str, str],
    *,
    native_profile: str | None = None,
    frozen_mode: bool = False,
) -> str:
    codex_home = Path(env.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()
    codex_home.mkdir(parents=True, exist_ok=True)
    profiles_dir = state_root() / "codex_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)

    if not frozen_mode:
        _reclaim_stale_files(profiles_dir, suffix=".config.toml")
        _reclaim_stale_files(codex_home, suffix=".config.toml", require_symlink_into=profiles_dir)

    overlay = _load_codex_profile_overlay(codex_home, native_profile)
    base_inst = "" if frozen_mode else str(overlay.pop("_base_developer_instructions", "") or "")
    overlay.pop("_base_developer_instructions", None)
    overlay.pop("developer_instructions", None)
    mem_clean = instructions.strip()
    composed = (base_inst + "\n\n" + mem_clean + "\n") if (base_inst and mem_clean) else ((mem_clean or base_inst) + "\n")

    merged: dict[str, Any] = {"developer_instructions": composed, **overlay}
    lines = _dump_toml_table(merged)

    profile_name = f"mem-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    profile_path = profiles_dir / f"{profile_name}.config.toml"
    atomic_write_text(profile_path, "\n".join(lines) + "\n", mode=0o600)

    reg_link = codex_home / f"{profile_name}.config.toml"
    if os.path.lexists(reg_link):
        reg_link.unlink()
    reg_link.symlink_to(profile_path.resolve())
    return profile_name


def _prepare_claude_prompt_file(instructions: str) -> Path:
    prompts_dir = state_root() / "claude_prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    _reclaim_stale_files(prompts_dir, suffix=".md")
    prompt_path = prompts_dir / f"mem-{os.getpid()}-{uuid.uuid4().hex[:8]}.md"
    atomic_write_text(prompt_path, instructions.strip() + "\n", mode=0o600)
    return prompt_path


def _claude_is_resuming(remaining: list[str]) -> bool:
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--":
            break
        if tok in ("-c", "--continue", "-r", "--resume") or tok.startswith("--resume="):
            return True
        if tok.startswith("-"):
            name, eq, _ = tok.partition("=")
            if not eq and name in CLAUDE_VALUE_OPTIONS:
                i += 2
                continue
        i += 1
    return False


def _codex_launch_inspection(remaining: list[str]) -> dict[str, Any]:
    """Inspect Codex CLI arguments for `-C`/`--cd`, native `-p`/`--profile`, `resume`/`fork`, and `features.hooks`."""
    eff_cwd: Path | None = None
    native_prof: str | None = None
    is_resume_or_fork = False
    hooks_disabled_flag = False
    i = 0
    positionals: list[str] = []
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--":
            break
        if tok in ("-C", "--cd") and i + 1 < len(remaining):
            eff_cwd = Path(remaining[i + 1]).expanduser().resolve()
            i += 2
            continue
        if tok.startswith("--cd="):
            eff_cwd = Path(tok.split("=", 1)[1]).expanduser().resolve()
            i += 1
            continue
        if tok in ("-p", "--profile") and i + 1 < len(remaining):
            native_prof = remaining[i + 1]
            i += 2
            continue
        if tok.startswith("--profile="):
            native_prof = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--disable" and i + 1 < len(remaining):
            if remaining[i + 1] == "hooks":
                hooks_disabled_flag = True
            i += 2
            continue
        if tok == "--disable=hooks":
            hooks_disabled_flag = True
            i += 1
            continue
        if tok in ("-c", "--config") and i + 1 < len(remaining):
            cfg_val = remaining[i + 1].replace(" ", "")
            if cfg_val in ("features.hooks=false", "hooks=false"):
                hooks_disabled_flag = True
            i += 2
            continue
        if tok.startswith("-"):
            name, eq, _ = tok.partition("=")
            if not eq and name in CODEX_VALUE_OPTIONS:
                i += 2
                continue
            i += 1
            continue
        positionals.append(tok)
        i += 1
    if positionals:
        if positionals[0] in ("resume", "fork"):
            is_resume_or_fork = True
        elif positionals[0] == "exec" and len(positionals) >= 2 and positionals[1] in ("resume", "fork"):
            is_resume_or_fork = True
    return {
        "cwd": eff_cwd,
        "native_profile": native_prof,
        "is_resume_or_fork": is_resume_or_fork,
        "hooks_disabled_flag": hooks_disabled_flag,
    }


def _agy_is_resuming(remaining: list[str]) -> bool:
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--":
            break
        if tok in ("-r", "--resume") or tok.startswith("--resume="):
            return True
        if tok.startswith("-"):
            name, eq, _ = tok.partition("=")
            if not eq and name in AGY_VALUE_OPTIONS:
                i += 2
                continue
        i += 1
    return False


def _ensure_mem_on_path(env: dict[str, str]) -> None:
    """PREPEND the directory containing this package's `mem` CLI onto `env['PATH']` (audit P1-6)."""
    bin_dir = ""
    if sys.argv and sys.argv[0]:
        cand = Path(os.path.abspath(sys.argv[0])).parent
        if (cand / "mem").is_file():
            bin_dir = str(cand)
    if not bin_dir:
        found = shutil.which("mem")
        if found:
            bin_dir = str(Path(os.path.abspath(found)).parent)
    if not bin_dir:
        return
    cur_path = env.get("PATH") or ""
    parts = [p for p in cur_path.split(os.pathsep) if p and p != bin_dir]
    env["PATH"] = os.pathsep.join([bin_dir, *parts])


def run_client_launcher(client: str, argv: list[str] | None = None) -> int:
    """Unified entry point for `magy`, `mcodex`, and `mclaude`."""
    args = _parse_launcher_args(list(sys.argv[1:] if argv is None else argv))
    remaining: list[str] = args["remaining"]
    client_bin = os.environ.get(f"MEM_{client.upper()}_BIN", client)

    # P0: Resolve and cryptographically verify active frozen manifest BEFORE any live discovery
    frozen = active_frozen_manifest()
    if frozen is not None:
        if args["raw"]:
            raise FrozenPolicyError("`--raw` is forbidden under MEM_FROZEN_MANIFEST")
        if args["workspace"]:
            raise FrozenPolicyError("`--mem-ws` is forbidden under MEM_FROZEN_MANIFEST")
        if args["mode"] and args["mode"] != "readonly":
            raise FrozenPolicyError("`--mem-mode` must be 'readonly' under MEM_FROZEN_MANIFEST")
        # P0-3: Block CLI resume/fork under frozen manifest before launching fallback or hook paths
        if client == "codex" and _codex_launch_inspection(remaining)["is_resume_or_fork"]:
            raise FrozenPolicyError("`codex resume`/`fork` is forbidden under MEM_FROZEN_MANIFEST; start a fresh frozen session.")
        if client == "agy" and _agy_is_resuming(remaining):
            raise FrozenPolicyError("`agy --resume` is forbidden under MEM_FROZEN_MANIFEST; start a fresh frozen session.")
        if client == "claude" and _claude_is_resuming(remaining):
            raise FrozenPolicyError("`claude --resume`/`--continue` is forbidden under MEM_FROZEN_MANIFEST.")

    # Utility subcommands / --help / --raw pass directly through with clean environment
    if args["raw"] or _is_passthrough_utility(client, remaining):
        env = _clean_child_env(os.environ, keep_frozen=(frozen is not None))
        os.execvpe(client_bin, [client_bin, *remaining], env)

    workspaces = [] if frozen is not None else discover_launch_workspaces(explicit_workspace=args["workspace"])
    items = collect_choices(workspaces, frozen=frozen)

    # Handle --list BEFORE no-workspace fallback (never launch client on --list!)
    if args["list_only"]:
        if not items:
            sys.stderr.write("[mem v4] No v4 `.memory/memory.toml` store found.\n")
            return 0
        for it in items:
            print(f"{it.store}\t{it.profile}\t{it.title}")
        return 0

    # Handle explicit --profile BEFORE no-workspace fallback (fail closed if unsatisfied!)
    explicit_profile = args["profile"]
    explicit_mode = args["mode"]
    if explicit_profile is not None:
        chosen = resolve_explicit_choice(explicit_profile, workspaces, frozen=frozen)
        eff_mode = "readonly" if frozen is not None else (explicit_mode or "mainline")
    else:
        if not items:
            sys.stderr.write(f"[mem v4] No `.memory/memory.toml` found; launching {client} without memory.\n")
            env = _clean_child_env(os.environ, keep_frozen=False)
            os.execvpe(client_bin, [client_bin, *remaining], env)
        cwd_key = str(Path.cwd().resolve())
        def_idx, last_mode = _find_default_index(items, cwd_key)
        init_mode = "readonly" if frozen is not None else (explicit_mode or last_mode or "mainline")
        chosen, eff_mode = interactive_pick(
            client=client,
            items=items,
            default_index=def_idx,
            initial_mode=init_mode,
            locked_readonly=(frozen is not None),
        )
        if frozen is None:
            _save_last_choice(cwd_key, chosen.workspace, chosen.profile, eff_mode)

    payload = prepare_session_payload(
        repo_root=chosen.workspace,
        profile=chosen.profile,
        mode=eff_mode,
        client=client,
        owner_pid=os.getpid(),
        frozen=frozen,
    )
    env = _clean_child_env(os.environ, keep_frozen=(frozen is not None))
    env.update({k: str(v) for k, v in (payload.get("env") or {}).items()})
    counts = payload.get("counts") or {}

    if client == "agy":
        _ensure_mem_on_path(env)
        sys.stderr.write(
            f"[mem v4] {client} | store={payload['store']} profile={chosen.profile} mode={eff_mode} "
            f"(pin={counts.get('pin', 0)} preload={counts.get('preload', 0)} on-demand={counts.get('on_demand', 0)})\n"
        )
        sys.stderr.flush()
        env["MEM_AGY_HOOKS"] = "1"
        env["MEM_OWNER_PID"] = str(os.getpid())
        env["MEM_LAUNCH_NONCE"] = uuid.uuid4().hex
        if explicit_profile is not None:
            env["MEM_EXPLICIT_PROFILE"] = "1"
        os.execvpe(client_bin, [client_bin, *remaining], env)

    instructions = str(payload.get("instructions") or "")
    if client == "codex":
        codex_home = Path(env.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()
        profiles_dir = state_root() / "codex_profiles"
        if frozen is None:
            _reclaim_stale_files(profiles_dir, suffix=".config.toml")
            _reclaim_stale_files(codex_home, suffix=".config.toml", require_symlink_into=profiles_dir)

        insp = _codex_launch_inspection(remaining)
        eff_cwd = insp["cwd"] or Path.cwd().resolve()
        native_prof_disabled_hooks = False
        if insp["native_profile"]:
            try:
                ov = _load_codex_profile_overlay(codex_home, insp["native_profile"])
                if isinstance(ov.get("features"), dict) and ov["features"].get("hooks") is False:
                    native_prof_disabled_hooks = True
            except MemError:
                pass

        use_hooks = False
        hooks_blocked_by_cfg = bool(
            env.get("MEM_CODEX_NO_HOOKS") == "1" or insp["hooks_disabled_flag"] or native_prof_disabled_hooks
        )
        fresh_none = bool(chosen.profile == "none" and not insp["is_resume_or_fork"] and frozen is None)
        if not hooks_blocked_by_cfg:
            if frozen is not None:
                use_hooks = are_codex_hooks_trusted(
                    codex_home,
                    codex_bin=client_bin,
                    cwd=eff_cwd,
                    use_cache=False,
                    strict_no_extra_hooks=True,
                )
            elif are_codex_hooks_trusted(codex_home, codex_bin=client_bin, cwd=eff_cwd, use_cache=True):
                use_hooks = True
            elif not fresh_none:
                try:
                    install_codex_hooks(
                        codex_home,
                        codex_bin=client_bin,
                        cwd=eff_cwd,
                        respect_disabled=True,
                    )
                    use_hooks = True
                except (CodexHooksUnsupportedError, CodexHooksDisabledError) as exc:
                    sys.stderr.write(f"[mem v4] codex hooks unavailable ({exc}); falling back to profile file.\n")
                    sys.stderr.flush()
                    use_hooks = False

        hook_label = "hooks=on" if use_hooks else ("hooks=none" if fresh_none else "hooks=fallback")
        sys.stderr.write(
            f"[mem v4] {client} | store={payload['store']} profile={chosen.profile} mode={eff_mode} {hook_label} "
            f"(pin={counts.get('pin', 0)} preload={counts.get('preload', 0)} on-demand={counts.get('on_demand', 0)})\n"
        )
        sys.stderr.flush()

        if use_hooks:
            _ensure_mem_on_path(env)
            env["MEM_CODEX_HOOKS"] = "1"
            env["MEM_OWNER_PID"] = str(os.getpid())
            env["MEM_LAUNCH_NONCE"] = uuid.uuid4().hex
            if explicit_profile is not None:
                env["MEM_EXPLICIT_PROFILE"] = "1"
            os.execvpe(client_bin, [client_bin, *remaining], env)

        if chosen.profile == "none" or not instructions.strip():
            os.execvpe(client_bin, [client_bin, *remaining], env)
        native_prof, fwd_remaining = _extract_codex_native_profile(remaining)
        codex_profile = _prepare_codex_profile_file(
            instructions,
            env,
            native_profile=native_prof,
            frozen_mode=(frozen is not None),
        )
        os.execvpe(client_bin, [client_bin, "--profile", codex_profile, *fwd_remaining], env)

    if client == "claude":
        use_hooks = env.get("MEM_CLAUDE_NO_HOOKS") != "1"
        sys.stderr.write(
            f"[mem v4] {client} | store={payload['store']} profile={chosen.profile} mode={eff_mode} "
            f"{'hooks=on' if use_hooks else 'hooks=fallback'} "
            f"(pin={counts.get('pin', 0)} preload={counts.get('preload', 0)} on-demand={counts.get('on_demand', 0)})\n"
        )
        sys.stderr.flush()
        if use_hooks:
            # Same engine as magy/mcodex: per-turn Full/Delta/compaction recovery through a session-only plugin,
            # so `--resume`/`--continue` keep (or explicitly switch) the conversation's profile.
            _ensure_mem_on_path(env)
            plugin_dir = prepare_claude_plugin_dir()
            env["MEM_CLAUDE_HOOKS"] = "1"
            env["MEM_OWNER_PID"] = str(os.getpid())
            env["MEM_LAUNCH_NONCE"] = uuid.uuid4().hex
            if explicit_profile is not None:
                env["MEM_EXPLICIT_PROFILE"] = "1"
            os.execvpe(client_bin, [client_bin, "--plugin-dir", str(plugin_dir), *remaining], env)
        if _claude_is_resuming(remaining):
            raise MemError(
                "Claude CLI reuses the original session's prompt snapshot on `--continue`/`--resume` "
                "and ignores newly injected memory profiles. Use `mclaude --raw ...` to resume unchanged, "
                "or start a new Claude session to bind a new memory profile."
            )
        if chosen.profile == "none" or not instructions.strip():
            os.execvpe(client_bin, [client_bin, *remaining], env)
        prompt_path = _prepare_claude_prompt_file(instructions)
        os.execvpe(client_bin, [client_bin, "--append-system-prompt-file", str(prompt_path), *remaining], env)

    raise MemError(f"Unsupported client: {client}")


def main_agy(argv: list[str] | None = None) -> int:
    try:
        return run_client_launcher("agy", argv)
    except LaunchCancelled:
        return 130
    except MemError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return exc.exit_code


def main_codex(argv: list[str] | None = None) -> int:
    try:
        return run_client_launcher("codex", argv)
    except LaunchCancelled:
        return 130
    except MemError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return exc.exit_code


def main_claude(argv: list[str] | None = None) -> int:
    try:
        return run_client_launcher("claude", argv)
    except LaunchCancelled:
        return 130
    except MemError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return exc.exit_code
