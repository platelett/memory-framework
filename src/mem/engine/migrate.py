"""Deterministic v3 -> v4 migrator with v3 freshness validation, symlink checks, and atomic staging (P1-6)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from mem.core.errors import MigrationError
from mem.core.model import (
    SLUG_RE,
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
    has_symlink_component,
    resolve_confined_path,
)
from mem.store.loader import load_store_graph, validate_scope_path


_V3_TASK_CLASSIFICATION_POLICY = """Use a recall-biased balance. Consider applicability frequency,
miss cost, whether ordinary task input reliably reveals the trigger, and the attention cost of
preloading the body. Choose eager when the record is frequently applicable, or when a miss is
costly and the trigger is not reliably self-identifying. Choose lazy for narrow shape-, API-,
file-, experiment-, or failure-specific knowledge when the trigger is recognizable or delayed
reading is inexpensive. Non-obvious content alone does not justify eager. On a genuine tie,
choose eager; do not target a numerical split. Use context metrics as evidence of attention cost,
not as a quota. Classify from the label-free corpus only; never consult previous labels or generated
annotation artifacts."""


def _v3_record_content_hash(raw_bytes: bytes) -> str:
    """Exact match with v3 `parsing.py:47` (`hashlib.sha256(raw).hexdigest()`)."""
    return hashlib.sha256(raw_bytes).hexdigest()


def _v3_task_annotation_hash(raw_task_bytes: bytes) -> str:
    """Exact match with v3 `annotations.py:107` (`task_annotation_hash`)."""
    task_content_hash = hashlib.sha256(raw_task_bytes).hexdigest()
    payload = {
        "task_description": task_content_hash,
        "classification_policy": _V3_TASK_CLASSIFICATION_POLICY,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_v3_record(src_mem: Path, path: Path) -> tuple[dict[str, Any], str, str]:
    if path.is_symlink() or has_symlink_component(src_mem, path):
        raise MigrationError(f"Refusing symlink v3 source record: {path}")
    raw_bytes = path.read_bytes()
    raw = raw_bytes.decode("utf-8")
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
    return meta, body, _v3_record_content_hash(raw_bytes)


def _parse_v3_task_type(src_mem: Path, path: Path) -> dict[str, Any]:
    if path.is_symlink() or has_symlink_component(src_mem, path):
        raise MigrationError(f"Refusing symlink v3 task-type file: {path}")
    raw_bytes = path.read_bytes()
    raw = raw_bytes.decode("utf-8")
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
        "task_hash": _v3_task_annotation_hash(raw_bytes),
    }


def _default_scope_for_v3(layer: str, category: str | None, sharing: str) -> str:
    if sharing == "local":
        return "local/host"
    if layer == "policy":
        return "shared/policy"
    cat = (category or "general").strip().strip("/")
    return f"shared/{cat}"


def _verify_v3_freshness(
    v3_records: list[dict[str, Any]],
    v3_tasks: dict[str, dict[str, Any]],
    mat_shared: dict[str, Any],
    mat_local: dict[str, Any],
) -> None:
    """Reject stale/missing v3 record OR task hashes against actual on-disk bytes BEFORE translating (P1-6)."""
    for rec in v3_records:
        rid = rec["legacy_id"]
        actual_rec_hash = rec["raw_hash"]
        mat = mat_shared if rec["sharing"] == "shared" else mat_local
        always_cell = (mat.get("always") or {}).get(rid)
        if not isinstance(always_cell, dict):
            raise MigrationError(f"v3 record missing 'always' annotation (refusing to fabricate): {rid}")
        al_label = always_cell.get("label")
        al_hash = always_cell.get("record_hash")
        if al_label not in ("always", "not-always") or not al_hash:
            raise MigrationError(f"v3 record has malformed 'always' annotation: {rid}")
        if al_hash != actual_rec_hash:
            raise MigrationError(
                f"v3 'always' annotation is stale vs on-disk record bytes: {rid} "
                f"({al_hash[:12]} != {actual_rec_hash[:12]})"
            )
        if al_label == "always":
            continue
        for tid, tinfo in sorted(v3_tasks.items()):
            trow = (mat.get("tasks") or {}).get(tid)
            if not isinstance(trow, dict):
                raise MigrationError(f"v3 matrix missing task row for {tid!r} ({rec['sharing']})")
            if trow.get("task_hash") != tinfo["task_hash"]:
                raise MigrationError(
                    f"v3 task row '{tid}' has stale task_hash ({trow.get('task_hash')} != {tinfo['task_hash']})"
                )
            rcell = (trow.get("records") or {}).get(rid)
            if not isinstance(rcell, dict):
                raise MigrationError(f"v3 record missing task annotation (refusing default lazy): {tid}/{rid}")
            if rcell.get("label") not in ("eager", "lazy"):
                raise MigrationError(f"v3 record has invalid task label {rcell.get('label')!r}: {tid}/{rid}")
            if rcell.get("record_hash") != actual_rec_hash:
                raise MigrationError(
                    f"v3 task annotation is stale vs on-disk record bytes: {tid}/{rid} "
                    f"({rcell.get('record_hash')} != {actual_rec_hash})"
                )


def migrate_v3_to_v4(
    src_v3_root: Path | str,
    dst_v4_root: Path | str,
    *,
    store_id: str = "xpu-arch",
    scope_map: dict[str, str] | None = None,
    backup_local_dir: Path | str | None = None,
    in_place_allowed: bool = False,
) -> dict[str, Any]:
    """Deterministically migrate a v3 `.memory/` workspace into a clean v4 `.memory/` store via atomic staging."""
    src_root = Path(src_v3_root).expanduser().resolve()
    dst_root = Path(dst_v4_root).expanduser().resolve()
    if src_root == dst_root and not in_place_allowed:
        raise MigrationError("Refusing in-place migration without explicit in_place_allowed=True")

    src_mem = src_root / ".memory"
    if src_mem.is_symlink() or not (src_mem / "records").is_dir():
        raise MigrationError(f"Source is missing or symlinked v3 .memory workspace: {src_mem}")

    dst_mem = dst_root / ".memory"
    if dst_mem.is_symlink():
        raise MigrationError(f"Refusing symlink destination .memory path (P0-3): {dst_mem}")
    if dst_mem.exists() and not in_place_allowed:
        if any(dst_mem.iterdir()):
            raise MigrationError(f"Destination .memory already exists and is non-empty: {dst_mem}")

    # Load v3 matrices & configs (reject symlinks!)
    mat_shared_path = src_mem / "annotations" / "matrix.json"
    mat_local_path = src_mem / "annotations" / "matrix.local.json"
    if not mat_shared_path.is_file() or has_symlink_component(src_mem, mat_shared_path):
        raise MigrationError(f"Missing or symlinked v3 shared matrix: {mat_shared_path}")
    mat_shared = json.loads(mat_shared_path.read_text(encoding="utf-8"))
    if mat_local_path.exists():
        if has_symlink_component(src_mem, mat_local_path):
            raise MigrationError(f"Refusing symlinked v3 local matrix: {mat_local_path}")
        mat_local = json.loads(mat_local_path.read_text(encoding="utf-8"))
    else:
        mat_local = {"always": {}, "tasks": {}}

    cfg_shared = json.loads((src_mem / "config.json").read_text(encoding="utf-8")) if (src_mem / "config.json").is_file() else {}
    cfg_local = json.loads((src_mem / "config.local.json").read_text(encoding="utf-8")) if (src_mem / "config.local.json").is_file() else {}
    wc_shared = str(cfg_shared.get("write_confirmation") or "confirm-structural")
    wc_local = cfg_local.get("write_confirmation")

    # Parse all v3 records and validate scope_map + slugs BEFORE writing anything (P1-6!)
    v3_records: list[dict[str, Any]] = []
    for md in sorted((src_mem / "records").rglob("*.md")):
        meta, body, raw_hash = _parse_v3_record(src_mem, md)
        rid = str(meta["id"])
        layer = str(meta["layer"])
        category = meta.get("category")
        rel_parts = md.relative_to(src_mem / "records").parts
        sharing = "local" if (len(rel_parts) >= 2 and rel_parts[0] == "policy" and rel_parts[1] == "local") else "shared"
        slug = md.stem
        if not SLUG_RE.match(slug):
            raise MigrationError(f"Invalid record slug {slug!r}: {md}")
        scope = ((scope_map or {}).get(rid) or _default_scope_for_v3(layer, category, sharing)).strip().strip("/")
        validate_scope_path(scope, f"scope_map[{rid}]")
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
                "raw_hash": raw_hash,
            }
        )

    v3_tasks: dict[str, dict[str, Any]] = {}
    tt_dir = src_mem / "task-types"
    if tt_dir.is_dir():
        for tf in sorted(tt_dir.glob("*.md")):
            tinfo = _parse_v3_task_type(src_mem, tf)
            v3_tasks[tinfo["id"]] = tinfo

    # Pre-validate v3 freshness (fail closed on missing/stale annotations!)
    _verify_v3_freshness(v3_records, v3_tasks, mat_shared, mat_local)

    # Backup raw v3 local files if requested (P0-3)
    backed_up_local: list[str] = []
    if backup_local_dir is not None:
        bdir = Path(backup_local_dir).expanduser().resolve()
        bdir.mkdir(parents=True, exist_ok=True)
        for rel_local in ("annotations/matrix.local.json", "config.local.json"):
            sp = src_mem / rel_local
            if sp.is_file() and not has_symlink_component(src_mem, sp):
                dp = bdir / rel_local
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sp, dp)
                backed_up_local.append(rel_local)
        loc_pol = src_mem / "records" / "policy" / "local"
        if loc_pol.is_dir() and not loc_pol.is_symlink():
            for fp in sorted(loc_pol.rglob("*.md")):
                if has_symlink_component(src_mem, fp):
                    raise MigrationError(f"Refusing symlink in local backup: {fp}")
                rel = fp.relative_to(src_mem).as_posix()
                dp = bdir / rel
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dp)
                backed_up_local.append(rel)

    # Stage ENTIRE v4 store in a private temp directory so failures leave `dst_root` untouched (P1-6!)
    dst_root.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=".mem_migrate_stage_", dir=str(dst_root)))
    stage_mem = stage_parent / ".memory"
    try:
        stage_mem.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            stage_mem / "memory.toml",
            format_store_toml(
                store=store_id,
                write_confirmation=wc_shared,
                description=f"Migrated from v3 workspace {src_root.name}",
            ),
        )
        atomic_write_text(
            stage_mem / ".gitignore",
            "entries.local/\nbindings.local/\nconfig.local.toml\n",
        )
        if wc_local:
            atomic_write_text(
                stage_mem / "config.local.toml",
                f'write_confirmation = "{wc_local}"\n',
            )

        for rec in v3_records:
            base_dir = stage_mem / ("entries" if rec["sharing"] == "shared" else "entries.local")
            base_dir.mkdir(parents=True, exist_ok=True)
            out_path = resolve_confined_path(base_dir, f"{rec['scope']}/{rec['slug']}.md")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            fm = {
                "title": rec["title"],
                "authority": rec["authority"],
                "when": rec["when"],
                "legacy_id": rec["legacy_id"],
            }
            atomic_write_text(out_path, format_frontmatter_markdown(fm, rec["body"]))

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
                stage_mem / "profiles" / f"{tid}.toml",
                format_profile_toml(
                    profile_id=tid,
                    title=tinfo["title"],
                    description=tinfo["description"],
                    scopes=scopes,
                    positive_examples=tinfo["positive_examples"],
                    negative_examples=tinfo["negative_examples"],
                ),
            )

        shared_pins: dict[str, tuple[str, str]] = {}
        local_pins: dict[str, tuple[str, str]] = {}
        expected_per_entry: dict[str, dict[str, str]] = {}

        for rec in v3_records:
            rid = rec["legacy_id"]
            uri = rec["uri"]
            dig = rec["content_digest"]
            mat = mat_shared if rec["sharing"] == "shared" else mat_local
            if mat["always"][rid]["label"] == "always":
                (shared_pins if rec["sharing"] == "shared" else local_pins)[uri] = ("pin", dig)

        if shared_pins:
            atomic_write_text(stage_mem / "bindings" / "_pins.toml", format_pins_toml(shared_pins))
        if local_pins:
            atomic_write_text(stage_mem / "bindings.local" / "_pins.toml", format_pins_toml(local_pins))

        for tid in sorted(v3_tasks):
            s_entries: dict[str, tuple[str, str]] = {}
            l_entries: dict[str, tuple[str, str]] = {}
            per_entry: dict[str, str] = {}
            for rec in v3_records:
                rid = rec["legacy_id"]
                uri = rec["uri"]
                dig = rec["content_digest"]
                is_shared = rec["sharing"] == "shared"
                mat = mat_shared if is_shared else mat_local
                if mat["always"][rid]["label"] == "always":
                    per_entry[rid] = "pin"
                    continue
                v3_lbl = mat["tasks"][tid]["records"][rid]["label"]
                v4_bind = "preload" if v3_lbl == "eager" else "on-demand"
                per_entry[rid] = v4_bind
                if is_shared:
                    s_entries[uri] = (v4_bind, dig)
                else:
                    l_entries[uri] = (v4_bind, dig)

            atomic_write_text(
                stage_mem / "bindings" / f"{tid}.toml",
                format_bindings_toml(profile=tid, profile_digest=profile_digests[tid], entries=s_entries),
            )
            if l_entries:
                atomic_write_text(
                    stage_mem / "bindings.local" / f"{tid}.toml",
                    format_bindings_toml(profile=tid, profile_digest=profile_digests[tid], entries=l_entries),
                )
            expected_per_entry[tid] = per_entry

        # Independent per-entry parity self-check against staged store BEFORE installing!
        graph = load_store_graph(stage_parent, include_local=True, validate_cites=False)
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
        for tid, exp_map in sorted(expected_per_entry.items()):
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
            actual_map = {r.entry.legacy_id: r.binding for r in view.entries}
            if actual_map != exp_map:
                raise MigrationError(f"Per-entry binding parity mismatch in profile {tid!r}")
            verified_profiles[tid] = {
                "shared_eager": sum(1 for r in view.entries if r.entry.sharing == "shared" and r.binding in ("pin", "preload")),
                "shared_lazy": sum(1 for r in view.entries if r.entry.sharing == "shared" and r.binding == "on-demand"),
                "local_eager": sum(1 for r in view.entries if r.entry.sharing == "local" and r.binding in ("pin", "preload")),
                "local_lazy": sum(1 for r in view.entries if r.entry.sharing == "local" and r.binding == "on-demand"),
            }

        # Install staged `.memory` safely retaining original bank until rename succeeds (P1-6!)
        old_backup: Path | None = None
        if dst_mem.exists():
            old_backup = dst_root / f".memory.pre_migrate_{os.getpid()}"
            if old_backup.exists():
                shutil.rmtree(old_backup)
            os.replace(dst_mem, old_backup)
        try:
            os.replace(stage_mem, dst_mem)
        except Exception:
            if old_backup is not None and old_backup.exists() and not dst_mem.exists():
                os.replace(old_backup, dst_mem)
            raise
        if old_backup is not None and old_backup.exists():
            shutil.rmtree(old_backup, ignore_errors=True)
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)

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
