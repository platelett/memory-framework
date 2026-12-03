"""Atomic cross-repo entry promotion (`mem promote`) with version binding & evidence gate (P1-10)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, PublishError, ValidationError
from mem.core.model import BINDING_KINDS
from mem.store.io import atomic_write_text, format_frontmatter_markdown, resolve_confined_path
from mem.store.loader import FrozenManifest, load_store
from mem.store.publish import publish_store_snapshots

from .sync import publish_bindings

_PROVENANCE_MARKERS = ("silicon-verified", "真机实测", "npusim", "binary re", "provenance", "verified_graph")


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
    """Promote a curated entry from downstream store to upstream store safely (single-writer workspace-leader).

    Safety guarantees (P1-10):
      - Binds explicit source digest/commit and destination commit.
      - Enforces evidence-gated-db check when promoting `reference` authority into a hardware store
        (requires valid `--evidence` file inside destination repo OR provenance marker in body/cites).
      - Destination entry + binding + snapshot publication MUST succeed BEFORE source entry is removed!
    """
    if frozen is not None:
        raise FrozenPolicyError("`mem promote` is forbidden under --frozen-manifest")
    if dst_binding not in BINDING_KINDS:
        raise PublishError(f"Invalid destination binding: {dst_binding!r}")

    s_root = Path(src_root).expanduser().resolve()
    d_root = Path(dst_root).expanduser().resolve()
    src_store = load_store(s_root, include_local=False)
    dst_store = load_store(d_root, include_local=False)

    # Resolve source entry by URI, short_key, or legacy_id
    src_entry = src_store.entries.get(entry_key)
    if src_entry is None:
        matches = [
            e for e in src_store.entries.values()
            if e.short_key == entry_key or e.legacy_id == entry_key
        ]
        if len(matches) != 1:
            raise PublishError(f"Source entry {entry_key!r} not uniquely found in {s_root}")
        src_entry = matches[0]

    # Evidence gate for Reference promotions (P1-10)
    dst_cites: list[str] = []
    if evidence_path:
        ev_resolved = resolve_confined_path(d_root, evidence_path)
        if not ev_resolved.exists():
            raise ValidationError(f"Evidence file not found in destination repo: {evidence_path!r}")
        dst_cites.append(evidence_path)
    elif src_entry.authority == "reference":
        body_low = src_entry.body.lower()
        if not any(m in body_low for m in _PROVENANCE_MARKERS):
            raise ValidationError(
                f"Evidence gate blocked promotion of reference {src_entry.uri}: "
                f"supply --evidence <dst_repo_rel_path> or include verified provenance in body"
            )

    src_commit = _git_head_sha(s_root) or "uncommitted"
    dst_commit = _git_head_sha(d_root) or "uncommitted"
    target_slug = (dst_slug or src_entry.slug).strip()
    clean_scope = dst_scope.strip().strip("/")
    dst_uri = f"{dst_store.config.store}://{clean_scope}/{target_slug}"
    if dst_uri in dst_store.entries:
        raise PublishError(f"Destination entry already exists: {dst_uri}")

    dst_md = dst_store.memory_dir / "entries" / clean_scope / f"{target_slug}.md"
    promoted_from = f"{src_entry.uri}@{src_entry.content_digest[:12]} (src_commit={src_commit[:12]})"
    fm = {
        "title": src_entry.title,
        "authority": src_entry.authority,
        "when": src_entry.when,
        "cites": dst_cites or None,
        "promoted_from": promoted_from,
    }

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
        # Roll back newly created destination file on publish failure!
        dst_md.unlink(missing_ok=True)
        raise

    # Step 2: Only AFTER destination publish succeeded, optionally remove source entry & republish source
    source_removed = False
    src_pub: dict[str, Any] | None = None
    if remove_source:
        src_md = src_store.memory_dir / src_entry.rel_path
        src_md.unlink()
        source_removed = True
        src_pub = publish_store_snapshots(s_root, state_base=state_base, validate_cites=False)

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
