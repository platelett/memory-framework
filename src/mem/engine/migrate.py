"""Deterministic v3 -> v4 store migrator with symlink refusal, local-overlay backup, and parity assertions."""

from __future__ import annotations

import hashlib
import json
import shutil
import tomllib
from pathlib import Path
from typing import Any

from mem.core.errors import MigrationError
from mem.core.model import (
    entry_content_digest,
    profile_content_digest,
)
from mem.core.resolver import resolve_profile_view
from mem.store.io import (
    atomic_write_text,
    format_bindings_toml,
    format_frontmatter_markdown,
    format_pins_toml,
    format_profile_toml,
    format_store_toml,
)
from mem.store.loader import load_store_graph


def _parse_v3_record(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != "+++":
        raise MigrationError(f"v3 record missing opening +++: {path}")
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "+++":
            end_idx = i
            break
    if end_idx is None:
        raise MigrationError(f"v3 record missing closing +++: {path}")
    meta = tomllib.loads("".join(lines[1:end_idx]))
    body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
    return meta, body


def _parse_v3_task_type(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    tid = path.stem
    title = tid
    desc_lines: list[str] = []
    pos: list[str] = []
    neg: list[str] = []
    section = ""
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("# ") and title == tid:
            title = s[2:].strip()
            continue
        if s.startswith("## "):
            section = s[3:].strip().lower()
            continue
        if s.startswith("ID:"):
            continue
        if section in ("scope", "boundary") and s:
            desc_lines.append(s)
        elif section == "positive examples" and s.startswith("- "):
            pos.append(s[2:].strip())
        elif section == "negative examples" and s.startswith("- "):
            neg.append(s[2:].strip())
    return {
        "id": tid,
        "title": title,
        "description": " ".join(desc_lines).strip(),
        "positive_examples": pos,
        "negative_examples": neg,
    }


def _default_scope_for_v3(layer: str, category: str | None, sharing: str) -> str:
    if sharing == "local":
        return "local/host"
    if layer == "policy":
        return "shared/policy"
    cat = (category or "general").strip().strip("/")
    return f"shared/{cat}"


def migrate_v3_to_v4(
    src_v3_root: Path | str,
    dst_v4_root: Path | str,
    *,
    store_id: str = "xpu-arch",
    scope_map: dict[str, str] | None = None,
    backup_local_dir: Path | str | None = None,
    in_place_allowed: bool = False,
) -> dict[str, Any]:
    """Deterministically migrate a v3 `.memory/` workspace into a clean v4 `.memory/` store.

    Safety invariants (P0-3):
      - Refuses symlink `.memory` destinations.
      - Refuses in-place overwrite unless explicitly requested (never touches live v3 by default).
      - Round-trips ALL gitignored local files (`policy/local/`, `matrix.local.json`, `config.local.json`)
        into `entries.local/`, `bindings.local/`, `config.local.toml` AND optional private backup dir.
      - Asserts 100% body SHA-256 parity and exact eager/lazy counts across every migrated profile!
    """
    src_root = Path(src_v3_root).expanduser().resolve()
    dst_root = Path(dst_v4_root).expanduser().resolve()
    if src_root == dst_root and not in_place_allowed:
        raise MigrationError("Refusing in-place migration without explicit in_place_allowed=True")

    src_mem = src_root / ".memory"
    if not (src_mem / "records").is_dir():
        raise MigrationError(f"Source does not look like a v3 .memory workspace: {src_mem}")

    dst_mem = dst_root / ".memory"
    if dst_mem.is_symlink():
        raise MigrationError(f"Refusing symlink destination .memory path (P0-3): {dst_mem}")
    if dst_mem.exists() and not in_place_allowed:
        if any(dst_mem.iterdir()):
            raise MigrationError(f"Destination .memory already exists and is non-empty: {dst_mem}")

    # Load v3 matrices & configs
    mat_shared_path = src_mem / "annotations" / "matrix.json"
    mat_local_path = src_mem / "annotations" / "matrix.local.json"
    if not mat_shared_path.is_file():
        raise MigrationError(f"Missing v3 shared matrix: {mat_shared_path}")
    mat_shared = json.loads(mat_shared_path.read_text(encoding="utf-8"))
    mat_local = json.loads(mat_local_path.read_text(encoding="utf-8")) if mat_local_path.is_file() else {"always": {}, "tasks": {}}

    cfg_shared = json.loads((src_mem / "config.json").read_text(encoding="utf-8")) if (src_mem / "config.json").is_file() else {}
    cfg_local = json.loads((src_mem / "config.local.json").read_text(encoding="utf-8")) if (src_mem / "config.local.json").is_file() else {}
    wc_shared = str(cfg_shared.get("write_confirmation") or "confirm-structural")
    wc_local = cfg_local.get("write_confirmation")

    # Backup raw v3 local files if requested (P0-3)
    backed_up_local: list[str] = []
    if backup_local_dir is not None:
        bdir = Path(backup_local_dir).expanduser().resolve()
        bdir.mkdir(parents=True, exist_ok=True)
        for rel_local in ("annotations/matrix.local.json", "config.local.json"):
            sp = src_mem / rel_local
            if sp.is_file():
                dp = bdir / rel_local
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sp, dp)
                backed_up_local.append(rel_local)
        loc_pol = src_mem / "records" / "policy" / "local"
        if loc_pol.is_dir():
            for fp in sorted(loc_pol.rglob("*.md")):
                rel = fp.relative_to(src_mem).as_posix()
                dp = bdir / rel
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dp)
                backed_up_local.append(rel)

    # Parse all v3 records
    v3_records: list[dict[str, Any]] = []
    for md in sorted((src_mem / "records").rglob("*.md")):
        meta, body = _parse_v3_record(md)
        rid = str(meta["id"])
        layer = str(meta["layer"])
        category = meta.get("category")
        rel_parts = md.relative_to(src_mem / "records").parts
        sharing = "local" if (len(rel_parts) >= 2 and rel_parts[0] == "policy" and rel_parts[1] == "local") else "shared"
        slug = md.stem
        scope = (scope_map or {}).get(rid) or _default_scope_for_v3(layer, category, sharing)
        uri = f"{store_id}://{scope}/{slug}"
        body_norm = body.rstrip() + "\n" if body.strip() else ""
        c_digest = entry_content_digest(
            title=str(meta["title"]).strip(),
            authority=layer,
            when=str(meta["load_when"]).strip(),
            cites=(),
            body=body_norm,
        )
        v3_records.append(
            {
                "legacy_id": rid,
                "uri": uri,
                "scope": scope,
                "slug": slug,
                "sharing": sharing,
                "authority": layer,
                "title": str(meta["title"]).strip(),
                "when": str(meta["load_when"]).strip(),
                "body": body_norm,
                "body_sha256": hashlib.sha256(body_norm.encode("utf-8")).hexdigest(),
                "content_digest": c_digest,
            }
        )

    # Parse all v3 standard task types
    v3_tasks: dict[str, dict[str, Any]] = {}
    tt_dir = src_mem / "task-types"
    if tt_dir.is_dir():
        for tf in sorted(tt_dir.glob("*.md")):
            tinfo = _parse_v3_task_type(tf)
            v3_tasks[tinfo["id"]] = tinfo

    # Write v4 store layout cleanly
    dst_mem.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        dst_mem / "memory.toml",
        format_store_toml(
            store=store_id,
            write_confirmation=wc_shared,
            description=f"Migrated from v3 workspace {src_root.name}",
        ),
    )
    atomic_write_text(
        dst_mem / ".gitignore",
        "entries.local/\nbindings.local/\nconfig.local.toml\n",
    )
    if wc_local:
        atomic_write_text(
            dst_mem / "config.local.toml",
            f'write_confirmation = "{wc_local}"\n',
        )

    # Write entries + entries.local
    for rec in v3_records:
        base_dir = dst_mem / ("entries" if rec["sharing"] == "shared" else "entries.local")
        out_path = base_dir / rec["scope"] / f"{rec['slug']}.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fm = {
            "title": rec["title"],
            "authority": rec["authority"],
            "when": rec["when"],
            "legacy_id": rec["legacy_id"],
        }
        atomic_write_text(out_path, format_frontmatter_markdown(fm, rec["body"]))

    # Write profiles
    profile_digests: dict[str, str] = {}
    for tid, tinfo in sorted(v3_tasks.items()):
        scopes = ["**"]
        pdig = profile_content_digest(
            profile_id=tid,
            title=tinfo["title"],
            description=tinfo["description"],
            scopes=tuple(scopes),
            positive_examples=tuple(tinfo["positive_examples"]),
            negative_examples=tuple(tinfo["negative_examples"]),
        )
        profile_digests[tid] = pdig
        atomic_write_text(
            dst_mem / "profiles" / f"{tid}.toml",
            format_profile_toml(
                profile_id=tid,
                title=tinfo["title"],
                description=tinfo["description"],
                scopes=scopes,
                positive_examples=tinfo["positive_examples"],
                negative_examples=tinfo["negative_examples"],
            ),
        )

    # Write pins and per-profile bindings (separating shared vs local strictly!)
    shared_pins: dict[str, tuple[str, str]] = {}
    local_pins: dict[str, tuple[str, str]] = {}
    expected_counts: dict[str, dict[str, int]] = {}

    for rec in v3_records:
        rid = rec["legacy_id"]
        uri = rec["uri"]
        dig = rec["content_digest"]
        mat = mat_shared if rec["sharing"] == "shared" else mat_local
        always_lbl = mat.get("always", {}).get(rid, {}).get("label")
        if always_lbl == "always":
            (shared_pins if rec["sharing"] == "shared" else local_pins)[uri] = ("pin", dig)

    if shared_pins:
        atomic_write_text(dst_mem / "bindings" / "_pins.toml", format_pins_toml(shared_pins))
    if local_pins:
        atomic_write_text(dst_mem / "bindings.local" / "_pins.toml", format_pins_toml(local_pins))

    for tid in sorted(v3_tasks):
        s_entries: dict[str, tuple[str, str]] = {}
        l_entries: dict[str, tuple[str, str]] = {}
        se, sl, le, ll = 0, 0, 0, 0
        for rec in v3_records:
            rid = rec["legacy_id"]
            uri = rec["uri"]
            dig = rec["content_digest"]
            is_shared = rec["sharing"] == "shared"
            mat = mat_shared if is_shared else mat_local
            always_lbl = mat.get("always", {}).get(rid, {}).get("label")
            if always_lbl == "always":
                if is_shared:
                    se += 1
                else:
                    le += 1
                continue
            v3_lbl = mat.get("tasks", {}).get(tid, {}).get("records", {}).get(rid, {}).get("label", "lazy")
            v4_bind = "preload" if v3_lbl == "eager" else "on-demand"
            if is_shared:
                s_entries[uri] = (v4_bind, dig)
                if v4_bind == "preload":
                    se += 1
                else:
                    sl += 1
            else:
                l_entries[uri] = (v4_bind, dig)
                if v4_bind == "preload":
                    le += 1
                else:
                    ll += 1

        atomic_write_text(
            dst_mem / "bindings" / f"{tid}.toml",
            format_bindings_toml(profile=tid, profile_digest=profile_digests[tid], entries=s_entries),
        )
        if l_entries:
            atomic_write_text(
                dst_mem / "bindings.local" / f"{tid}.toml",
                format_bindings_toml(profile=tid, profile_digest=profile_digests[tid], entries=l_entries),
            )
        expected_counts[tid] = {
            "shared_eager": se,
            "shared_lazy": sl,
            "local_eager": le,
            "local_lazy": ll,
        }

    # Built-in deterministic parity self-check!
    graph = load_store_graph(dst_root, include_local=True, validate_cites=False)
    migrated_by_legacy = {e.legacy_id: e for e in graph.effective_entries.values() if e.legacy_id}
    if len(migrated_by_legacy) != len(v3_records):
        raise MigrationError(
            f"Record count mismatch after migration: expected {len(v3_records)}, got {len(migrated_by_legacy)}"
        )
    for rec in v3_records:
        me = migrated_by_legacy[rec["legacy_id"]]
        if me.body_sha256 != rec["body_sha256"]:
            raise MigrationError(f"Body SHA-256 mismatch on migrated entry {rec['legacy_id']}")

    verified_profiles: dict[str, dict[str, int]] = {}
    for tid, exp in sorted(expected_counts.items()):
        view = resolve_profile_view(
            store=graph.primary.config.store,
            profile=graph.primary.profiles[tid],
            entries=graph.effective_entries.values(),
            shared_pins=graph.effective_shared_pins,
            local_pins=graph.effective_local_pins,
            shared_bindings=graph.primary.shared_bindings.get(tid),
            local_bindings=graph.primary.local_bindings.get(tid),
            include_local=True,
        )
        if view.stale_entries:
            raise MigrationError(f"Migrated profile {tid!r} has stale entries: {view.stale_entries}")
        se = sum(1 for r in view.entries if r.entry.sharing == "shared" and r.binding in ("pin", "preload"))
        sl = sum(1 for r in view.entries if r.entry.sharing == "shared" and r.binding == "on-demand")
        le = sum(1 for r in view.entries if r.entry.sharing == "local" and r.binding in ("pin", "preload"))
        ll = sum(1 for r in view.entries if r.entry.sharing == "local" and r.binding == "on-demand")
        actual = {"shared_eager": se, "shared_lazy": sl, "local_eager": le, "local_lazy": ll}
        if actual != exp:
            raise MigrationError(f"Profile {tid!r} count mismatch: expected {exp}, got {actual}")
        verified_profiles[tid] = actual

    return {
        "ok": True,
        "store": store_id,
        "src": str(src_root),
        "dst": str(dst_root),
        "records_total": len(v3_records),
        "records_shared": sum(1 for r in v3_records if r["sharing"] == "shared"),
        "records_local": sum(1 for r in v3_records if r["sharing"] == "local"),
        "backed_up_local": backed_up_local,
        "profiles": verified_profiles,
    }
