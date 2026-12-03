"""Atomic cross-repo entry promotion (`mem promote`) with confinement, structured evidence & full rollback (P1-5)."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError, ValidationError
from mem.core.model import BINDING_KINDS, SLUG_RE
from mem.store.io import atomic_write_text, format_frontmatter_markdown, resolve_confined_path
from mem.store.loader import FrozenManifest, load_store, validate_scope_path
from mem.store.publish import publish_store_snapshots
from mem.store.runtime import checkout_dir, checkout_id_for, store_writer_lock

from .sync import publish_bindings

_STRUCTURED_PROVENANCE_RE = re.compile(
    r"(?im)^[-*\s]*\*{0,2}provenance\*{0,2}\s*:\s*.*(?:silicon-verified|真机实测|npusim|binary re|verified_graph)"
)


def _git_head_sha(repo_root: Path) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip() if r.returncode == 0 else None
    except OSError:
        return None


def _snapshot_checkout_pointers(repo_root: Path, state_base: Path | None) -> dict[Path, str]:
    cdir = checkout_dir(repo_root, state_base)
    if not cdir.is_dir():
        return {}
    out: dict[Path, str] = {}
    for link in sorted(cdir.rglob("*")):
        if link.is_symlink():
            out[link] = os.readlink(link)
    return out


def _restore_checkout_pointers(repo_root: Path, state_base: Path | None, before: dict[Path, str]) -> None:
    cdir = checkout_dir(repo_root, state_base)
    if cdir.is_dir():
        for link in list(cdir.rglob("*")):
            if link.is_symlink() and link not in before:
                link.unlink(missing_ok=True)
    for link, target in before.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        tmp = link.parent / f".{link.name}.rb.{os.getpid()}"
        tmp.unlink(missing_ok=True)
        os.symlink(target, tmp)
        os.replace(tmp, link)


def _snapshot_bindings_dir(bdir: Path) -> dict[Path, bytes]:
    if not bdir.is_dir():
        return {}
    return {p: p.read_bytes() for p in sorted(bdir.glob("*.toml")) if p.is_file()}


def _restore_bindings_dir(bdir: Path, before: dict[Path, bytes]) -> None:
    if not bdir.is_dir():
        return
    for p in list(bdir.glob("*.toml")):
        if p not in before:
            p.unlink(missing_ok=True)
    for p, raw in before.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)


def promote_entry(
    *,
    src_root: Path | str,
    dst_root: Path | str,
    entry_key: str,
    dst_scope: str,
    dst_slug: str | None = None,
    dst_profile: str | None = None,
    dst_binding: str = "on-demand",
    evidence_path: str | None = None,
    remove_source: bool = False,
    state_base: Path | None = None,
    frozen: FrozenManifest | None = None,
) -> dict[str, Any]:
    """Promote a curated entry across stores safely with full rollback & confinement (P1-5)."""
    if frozen is not None:
        raise FrozenPolicyError("`mem promote` is forbidden under --frozen-manifest")
    if dst_binding not in BINDING_KINDS:
        raise PublishError(f"Invalid destination binding: {dst_binding!r}")

    s_root = Path(src_root).expanduser().resolve()
    d_root = Path(dst_root).expanduser().resolve()

    # Validate scope and slug STRICTLY before constructing any destination path (P1-5!)
    clean_scope = dst_scope.strip().strip("/")
    validate_scope_path(clean_scope, "promote --dst-scope")

    # Lock in canonical order using store-scoped locks independent of MEM_STATE_DIR (P1-3, P1-5)
    ordered_roots = sorted({s_root, d_root}, key=lambda r: checkout_id_for(r))
    first_lock = store_writer_lock(ordered_roots[0])
    second_lock = store_writer_lock(ordered_roots[1]) if len(ordered_roots) > 1 else None

    with first_lock:
        if second_lock is not None:
            second_lock.__enter__()
        try:
            src_store = load_store(s_root, include_local=False)
            dst_store = load_store(d_root, include_local=False)

            src_entry = src_store.entries.get(entry_key)
            if src_entry is None:
                matches = [
                    e for e in src_store.entries.values()
                    if e.short_key == entry_key or e.legacy_id == entry_key
                ]
                if len(matches) != 1:
                    raise PublishError(f"Source entry {entry_key!r} not uniquely found in {s_root}")
                src_entry = matches[0]

            target_slug = (dst_slug or src_entry.slug).strip()
            if not SLUG_RE.match(target_slug):
                raise ValidationError(f"Invalid destination slug {target_slug!r}")

            dst_cites: list[str] = []
            evidence_meta = ""
            if evidence_path:
                ev_resolved = resolve_confined_path(d_root, evidence_path)
                if not ev_resolved.is_file():
                    raise ValidationError(
                        f"Evidence path must be an existing regular file in destination repo: {evidence_path!r}"
                    )
                ev_sha = hashlib.sha256(ev_resolved.read_bytes()).hexdigest()[:12]
                dst_cites.append(evidence_path)
                evidence_meta = f", evidence={evidence_path}@{ev_sha}"
            elif src_entry.authority == "reference":
                if not _STRUCTURED_PROVENANCE_RE.search(src_entry.body):
                    raise ValidationError(
                        f"Evidence gate blocked promotion of reference {src_entry.uri}: "
                        f"supply --evidence <dst_repo_regular_file> or include a structured "
                        f"`Provenance: silicon-verified|真机实测|npusim|binary RE|verified_graph` line"
                    )

            src_commit = _git_head_sha(s_root) or "uncommitted"
            dst_commit = _git_head_sha(d_root) or "uncommitted"
            dst_uri = f"{dst_store.config.store}://{clean_scope}/{target_slug}"
            if dst_uri in dst_store.entries:
                raise PublishError(f"Destination entry already exists: {dst_uri}")

            dst_entries_root = dst_store.memory_dir / "entries"
            dst_entries_root.mkdir(parents=True, exist_ok=True)
            dst_md = resolve_confined_path(dst_entries_root, f"{clean_scope}/{target_slug}.md")

            promoted_from = (
                f"{src_entry.uri}@{src_entry.content_digest[:12]} "
                f"(src_commit={src_commit[:12]}, dst_commit={dst_commit[:12]}{evidence_meta})"
            )
            fm = {
                "title": src_entry.title,
                "authority": src_entry.authority,
                "when": src_entry.when,
                "cites": dst_cites or None,
                "promoted_from": promoted_from,
            }

            dst_bindings_dir = dst_store.memory_dir / "bindings"
            dst_local_bindings_dir = dst_store.memory_dir / "bindings.local"
            dst_bindings_backup = _snapshot_bindings_dir(dst_bindings_dir)
            dst_local_bindings_backup = _snapshot_bindings_dir(dst_local_bindings_dir)
            dst_ptrs_backup = _snapshot_checkout_pointers(d_root, state_base)

            def _rollback_dst() -> None:
                dst_md.unlink(missing_ok=True)
                _restore_bindings_dir(dst_bindings_dir, dst_bindings_backup)
                _restore_bindings_dir(dst_local_bindings_dir, dst_local_bindings_backup)
                _restore_checkout_pointers(d_root, state_base, dst_ptrs_backup)

            # Step 1: Write destination entry & publish destination BEFORE touching source!
            atomic_write_text(dst_md, format_frontmatter_markdown(fm, src_entry.body))
            try:
                if dst_profile or dst_binding == "pin":
                    dst_pub = publish_bindings(
                        d_root,
                        profile=dst_profile,
                        bind_args=[f"{dst_uri}={dst_binding}"],
                        state_base=state_base,
                        validate_cites=True,
                    )
                else:
                    dst_pub = publish_store_snapshots(d_root, state_base=state_base, validate_cites=True)
            except Exception:
                _rollback_dst()
                raise

            # Step 2: Only AFTER destination publish succeeded, optionally remove source entry;
            # wrap ENTIRE source backup + unlink + republish inside try/finally so dst ALWAYS rolls back on any error!
            source_removed = False
            src_pub: dict[str, Any] | None = None
            if remove_source:
                src_bindings_dir = src_store.memory_dir / "bindings"
                src_local_bindings_dir = src_store.memory_dir / "bindings.local"
                src_bindings_backup: dict[Path, bytes] | None = None
                src_local_bindings_backup: dict[Path, bytes] | None = None
                src_ptrs_backup: dict[Path, str] | None = None
                src_md: Path | None = None
                src_raw_backup: bytes | None = None
                unlinked = False
                try:
                    src_bindings_backup = _snapshot_bindings_dir(src_bindings_dir)
                    src_local_bindings_backup = _snapshot_bindings_dir(src_local_bindings_dir)
                    src_ptrs_backup = _snapshot_checkout_pointers(s_root, state_base)
                    src_md = resolve_confined_path(src_store.memory_dir, src_entry.rel_path)
                    src_raw_backup = src_md.read_bytes()
                    src_md.unlink()
                    unlinked = True
                    src_pub = publish_bindings(
                        s_root,
                        prune_orphans=True,
                        state_base=state_base,
                        validate_cites=False,
                    )
                    source_removed = True
                except Exception:
                    try:
                        if unlinked and src_md is not None and src_raw_backup is not None:
                            atomic_write_text(src_md, src_raw_backup.decode("utf-8"))
                        if src_bindings_backup is not None:
                            _restore_bindings_dir(src_bindings_dir, src_bindings_backup)
                        if src_local_bindings_backup is not None:
                            _restore_bindings_dir(src_local_bindings_dir, src_local_bindings_backup)
                        if src_ptrs_backup is not None:
                            _restore_checkout_pointers(s_root, state_base, src_ptrs_backup)
                    finally:
                        _rollback_dst()
                    raise

            return {
                "ok": True,
                "src_uri": src_entry.uri,
                "src_digest": src_entry.content_digest,
                "src_commit": src_commit,
                "dst_uri": dst_uri,
                "dst_path": str(dst_md),
                "dst_commit": dst_commit,
                "dst_snapshot_sha": dst_pub["full_snapshot_sha"],
                "source_removed": source_removed,
                "src_snapshot_sha": src_pub["full_snapshot_sha"] if src_pub else None,
            }
        finally:
            if second_lock is not None:
                second_lock.__exit__(None, None, None)
