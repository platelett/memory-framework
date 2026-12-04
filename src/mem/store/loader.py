"""Store loading, strict symlink-free frozen verification, transitive DAG import closure, and workspace discovery."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, GraphError, SchemaError, ValidationError
from mem.core.graph import filter_imported_entries, matches_any_scope, validate_import_dag
from mem.core.model import (
    AUTHORITIES,
    BINDING_KINDS,
    PROFILE_ID_RE,
    SCOPE_SEG_RE,
    SLUG_RE,
    STORE_ID_RE,
    WRITE_CONFIRMATION_MODES,
    BindingRecord,
    Entry,
    ImportSpec,
    Profile,
    ProfileBindings,
    SharingKind,
    StoreConfig,
    canonical_json,
)

from .io import has_symlink_component, load_toml_file, parse_frontmatter_markdown, resolve_confined_path


def compute_engine_digest() -> str:
    """Deterministic SHA-256 over installed `src/mem/` Python source files (P0-2)."""
    pkg_root = Path(__file__).resolve().parents[1]
    h = hashlib.sha256()
    for py in sorted(pkg_root.rglob("*.py")):
        rel = py.relative_to(pkg_root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(py.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def _assert_no_symlinks_in_path(path: Path) -> None:
    """Reject any symlink component along an absolute path (P0-2/P0-4)."""
    p = path.expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    # Check each prefix from filesystem root down to `p`
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            raise FrozenPolicyError(f"Symlink component rejected in verified path: {cur}")


def _assert_confined_no_symlink(base: Path, target: Path, *, label: str) -> None:
    if target.is_symlink() or has_symlink_component(base, target):
        raise ValidationError(f"Symlink {label} rejected: {target}")


def _read_regular_bytes_nofollow(path: Path) -> bytes:
    """Open a regular file step-by-step via dir_fd + O_NOFOLLOW eliminating ancestor check-to-open races (P0-2)."""
    p = path.expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    parts = [seg for seg in p.parts[1:] if seg not in ("", ".")]
    if not parts or any(seg == ".." for seg in parts):
        raise FrozenPolicyError(f"Unsafe path rejected in verified open: {path}")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    cur_fd = os.open(p.anchor or "/", dir_flags)
    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise FrozenPolicyError(f"Symlink or inaccessible directory component {seg!r} in {path}: {exc}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            raise FrozenPolicyError(f"Symlink or inaccessible file {parts[-1]!r} in {path}: {exc}") from exc
    finally:
        os.close(cur_fd)

    try:
        st = os.fstat(file_fd)
        if not os.path.stat.S_ISREG(st.st_mode):
            raise FrozenPolicyError(f"Path is not a regular file: {path}")
        with os.fdopen(file_fd, "rb") as fh:
            return fh.read()
    except Exception:
        try:
            os.close(file_fd)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class FrozenManifest:
    """Grader-owned cryptographically verified immutable security boundary (P0-2)."""

    path: Path
    schema: int
    profile: str
    snapshot_sha: str
    snapshot_dir: Path
    allowed_stores: dict[str, dict[str, Any]]
    allowed_profiles: frozenset[str]
    writable: bool = False
    allow_imports_override: bool = False
    allow_remote_fetch: bool = False
    allow_local_overlay: bool = False
    engine_digest: str = ""
    manifest_sha256: str = ""
    outer_file_sha256: str = ""
    verified_snapshot_manifest: dict[str, Any] | None = None


def verify_frozen_manifest(
    path: Path | str,
    *,
    expected_outer_sha256: str | None = None,
    verify_engine: bool = True,
) -> FrozenManifest:
    """Shared cryptographic verifier for runtime `mem` and Arena `grade` (P0-2).

    Verifies:
      1. No symlinks in outer manifest path, snapshot_dir, or inner manifest.json (O_NOFOLLOW).
      2. Optional grader-pinned `expected_outer_sha256` against exact outer file bytes.
      3. `manifest_sha256` self-digest against outer JSON (excluding `manifest_sha256`).
      4. Policy flags strictly disallow writes, local overlays, import overrides, remote fetches.
      5. Inner `snapshot_dir/manifest.json` canonical SHA-256 matches `outer.snapshot_sha`,
         `inner.snapshot_sha`, and `snapshot_dir.name`.
      6. `engine_digest` matches currently executing `mem` engine when present & `verify_engine=True`.
      7. `MEM_IMPORT_MAP` is absent from environment.
    """
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    raw_outer = _read_regular_bytes_nofollow(p)
    outer_file_sha = hashlib.sha256(raw_outer).hexdigest()
    if expected_outer_sha256 and outer_file_sha != expected_outer_sha256:
        raise FrozenPolicyError(
            f"Frozen manifest outer SHA-256 mismatch ({outer_file_sha[:12]} != {expected_outer_sha256[:12]})"
        )
    try:
        data = json.loads(raw_outer.decode("utf-8"))
    except Exception as exc:
        raise FrozenPolicyError(f"Invalid frozen manifest JSON {p}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 4:
        raise FrozenPolicyError(f"Frozen manifest must be schema=4 JSON: {p}")

    # Mandatory manifest_sha256 verification (P0-2!)
    claimed_manifest_sha = str(data.get("manifest_sha256") or "")
    if not claimed_manifest_sha:
        raise FrozenPolicyError(f"Frozen manifest missing mandatory manifest_sha256: {p}")
    body_without_sig = {k: v for k, v in data.items() if k != "manifest_sha256"}
    recomputed_manifest_sha = hashlib.sha256(
        json.dumps(body_without_sig, sort_keys=True).encode("utf-8")
    ).hexdigest()
    if claimed_manifest_sha != recomputed_manifest_sha:
        raise FrozenPolicyError(
            f"Frozen manifest tampered (manifest_sha256 {claimed_manifest_sha[:12]} != {recomputed_manifest_sha[:12]})"
        )

    if data.get("writable", False):
        raise FrozenPolicyError("Frozen manifest cannot grant writable=true")
    if data.get("allow_imports_override", False):
        raise FrozenPolicyError("Frozen manifest cannot grant allow_imports_override=true")
    if data.get("allow_local_overlay", False):
        raise FrozenPolicyError("Frozen manifest cannot grant allow_local_overlay=true")
    if data.get("allow_remote_fetch", False):
        raise FrozenPolicyError("Frozen manifest cannot grant allow_remote_fetch=true")

    if os.environ.get("MEM_IMPORT_MAP"):
        raise FrozenPolicyError("MEM_IMPORT_MAP is forbidden under --frozen-manifest")

    snap_raw = str(data.get("snapshot_dir") or "").strip()
    expected_snap_sha = str(data.get("snapshot_sha") or "").strip()
    if not snap_raw or not expected_snap_sha:
        raise FrozenPolicyError("Frozen manifest missing snapshot_dir or snapshot_sha")
    snap_dir = Path(snap_raw)
    if not snap_dir.is_absolute():
        snap_dir = p.parent / snap_dir
    _assert_no_symlinks_in_path(snap_dir)
    if not snap_dir.is_dir():
        raise FrozenPolicyError(f"Frozen manifest snapshot_dir missing: {snap_dir}")
    if snap_dir.name != expected_snap_sha:
        raise FrozenPolicyError(
            f"Frozen snapshot_dir name {snap_dir.name!r} does not match snapshot_sha {expected_snap_sha!r}"
        )

    # Cryptographically verify INNER snapshot manifest.json bytes (P0-2!)
    inner_path = snap_dir / "manifest.json"
    raw_inner = _read_regular_bytes_nofollow(inner_path)
    try:
        inner_data = json.loads(raw_inner.decode("utf-8"))
    except Exception as exc:
        raise FrozenPolicyError(f"Corrupt inner snapshot manifest {inner_path}: {exc}") from exc
    if not isinstance(inner_data, dict):
        raise FrozenPolicyError(f"Inner snapshot manifest must be a JSON object: {inner_path}")
    inner_claimed_sha = str(inner_data.get("snapshot_sha") or "")
    inner_body = {k: v for k, v in inner_data.items() if k != "snapshot_sha"}
    recomputed_inner_sha = hashlib.sha256(canonical_json(inner_body).encode("utf-8")).hexdigest()
    if inner_claimed_sha != expected_snap_sha or recomputed_inner_sha != expected_snap_sha:
        raise FrozenPolicyError(
            f"Inner snapshot manifest tampered ({recomputed_inner_sha[:12]} != expected {expected_snap_sha[:12]})"
        )
    if inner_data.get("include_local", False):
        raise FrozenPolicyError("Frozen snapshot cannot contain host-local entries (include_local=true)")

    engine_digest = str(data.get("engine_digest") or "").strip()
    if verify_engine:
        if not engine_digest:
            raise FrozenPolicyError(f"Frozen manifest missing mandatory engine_digest: {p}")
        actual_engine = compute_engine_digest()
        if engine_digest != actual_engine:
            raise FrozenPolicyError(
                f"Engine digest mismatch ({actual_engine[:12]} != pinned {engine_digest[:12]})"
            )

    allowed_stores = data.get("allowed_stores")
    if not isinstance(allowed_stores, dict) or not allowed_stores:
        raise FrozenPolicyError("Frozen manifest missing allowed_stores")
    profile = str(data.get("profile") or "")
    raw_allowed = data.get("allowed_profiles") or [profile]
    allowed_profiles = frozenset(str(x) for x in raw_allowed)
    if not profile or profile not in allowed_profiles:
        raise FrozenPolicyError(f"Frozen manifest default profile {profile!r} not in allowed_profiles")

    return FrozenManifest(
        path=p,
        schema=4,
        profile=profile,
        snapshot_sha=expected_snap_sha,
        snapshot_dir=snap_dir,
        allowed_stores=allowed_stores,
        allowed_profiles=allowed_profiles,
        writable=False,
        allow_imports_override=False,
        allow_remote_fetch=False,
        allow_local_overlay=False,
        engine_digest=engine_digest,
        manifest_sha256=claimed_manifest_sha,
        outer_file_sha256=outer_file_sha,
        verified_snapshot_manifest=inner_data,
    )


def load_frozen_manifest(path: Path | str, *, expected_outer_sha256: str | None = None) -> FrozenManifest:
    return verify_frozen_manifest(path, expected_outer_sha256=expected_outer_sha256, verify_engine=True)


def active_frozen_manifest(
    explicit_path: str | Path | None = None,
    *,
    expected_outer_sha256: str | None = None,
) -> FrozenManifest | None:
    env_path = os.environ.get("MEM_FROZEN_MANIFEST", "").strip()
    if explicit_path and env_path:
        p1 = Path(explicit_path).expanduser().resolve()
        p2 = Path(env_path).expanduser().resolve()
        if p1 != p2:
            raise FrozenPolicyError(
                f"Conflicting --frozen-manifest ({p1}) and MEM_FROZEN_MANIFEST ({p2})"
            )
    env_sha = os.environ.get("MEM_FROZEN_SHA256", "").strip()
    if expected_outer_sha256 and env_sha and expected_outer_sha256.strip() != env_sha:
        raise FrozenPolicyError(
            f"Conflicting --frozen-sha256 ({expected_outer_sha256}) and MEM_FROZEN_SHA256 ({env_sha})"
        )
    chosen = explicit_path or env_path
    eff_sha = (expected_outer_sha256.strip() if expected_outer_sha256 else None) or (env_sha or None)
    if eff_sha and not chosen:
        raise FrozenPolicyError("MEM_FROZEN_SHA256/--frozen-sha256 set without an active frozen manifest")
    return load_frozen_manifest(chosen, expected_outer_sha256=eff_sha) if chosen else None


@dataclass
class LoadedStore:
    root: Path
    memory_dir: Path
    config: StoreConfig
    entries: dict[str, Entry]
    profiles: dict[str, Profile]
    shared_pins: dict[str, BindingRecord]
    local_pins: dict[str, BindingRecord]
    shared_bindings: dict[str, ProfileBindings]
    local_bindings: dict[str, ProfileBindings]
    local_config: dict[str, Any]


def validate_scope_path(scope: str, context: str | Path = "") -> None:
    if not scope:
        raise SchemaError(f"Entry must live under a scope subdirectory (not flat entries/): {context}")
    for seg in scope.split("/"):
        if not SCOPE_SEG_RE.match(seg):
            raise SchemaError(f"Invalid scope segment {seg!r} in {context}")


def _load_entries_dir(
    store_id: str,
    memory_dir: Path,
    subdir_name: str,
    sharing: SharingKind,
) -> dict[str, Entry]:
    base = memory_dir / subdir_name
    if not base.exists():
        return {}
    _assert_confined_no_symlink(memory_dir, base, label=f"{subdir_name} directory")
    out: dict[str, Entry] = {}
    for md in sorted(base.rglob("*.md")):
        _assert_confined_no_symlink(memory_dir, md, label="entry file")
        rel_under_entries = md.relative_to(base)
        slug = md.stem
        if not SLUG_RE.match(slug):
            raise SchemaError(f"Invalid entry slug {slug!r}: {md}")
        scope = rel_under_entries.parent.as_posix()
        if scope == ".":
            scope = ""
        validate_scope_path(scope, md)

        meta, body = parse_frontmatter_markdown(md)
        title = str(meta.get("title") or "").strip()
        authority = str(meta.get("authority") or "").strip()
        when = str(meta.get("when") or "").strip()
        if not title:
            raise SchemaError(f"Entry missing title: {md}")
        if authority not in AUTHORITIES:
            raise SchemaError(f"Entry has invalid authority {authority!r} (expected {AUTHORITIES}): {md}")
        if not when:
            raise SchemaError(f"Entry missing 'when' activation condition: {md}")

        raw_cites = meta.get("cites") or []
        if not isinstance(raw_cites, list) or not all(isinstance(c, str) for c in raw_cites):
            raise SchemaError(f"Entry 'cites' must be a list of relative paths: {md}")
        cites = tuple(raw_cites)
        promoted_from = str(meta["promoted_from"]).strip() if meta.get("promoted_from") else None

        uri = f"{store_id}://{scope}/{slug}"
        if uri in out:
            raise ValidationError(f"Duplicate entry URI {uri}: {md}")
        out[uri] = Entry(
            uri=uri,
            store=store_id,
            scope=scope,
            slug=slug,
            sharing=sharing,
            authority=authority,  # type: ignore[arg-type]
            title=title,
            when=when,
            body=body.rstrip() + "\n" if body.strip() else "",
            rel_path=md.relative_to(memory_dir).as_posix(),
            cites=cites,
            promoted_from=promoted_from,
        )
    return out


def _load_profiles_dir(store_id: str, memory_dir: Path) -> dict[str, Profile]:
    pdir = memory_dir / "profiles"
    if not pdir.exists():
        return {}
    _assert_confined_no_symlink(memory_dir, pdir, label="profiles directory")
    if not pdir.is_dir():
        return {}
    profiles: dict[str, Profile] = {}
    for pfile in sorted(pdir.glob("*.toml")):
        _assert_confined_no_symlink(memory_dir, pfile, label="profile file")
        data = load_toml_file(pfile)
        pid = str(data.get("id") or pfile.stem).strip()
        if pid != pfile.stem or not PROFILE_ID_RE.match(pid):
            raise SchemaError(f"Profile id {pid!r} must match filename {pfile.stem!r}: {pfile}")
        title = str(data.get("title") or "").strip()
        if not title:
            raise SchemaError(f"Profile missing title: {pfile}")
        raw_scopes = data.get("scopes")
        if not isinstance(raw_scopes, list) or not all(isinstance(s, str) for s in raw_scopes):
            raise SchemaError(f"Profile {pid!r} must declare explicit whitelist 'scopes = [...]': {pfile}")
        pos = tuple(str(x) for x in (data.get("positive_examples") or []))
        neg = tuple(str(x) for x in (data.get("negative_examples") or []))
        profiles[pid] = Profile(
            id=pid,
            store=store_id,
            title=title,
            description=str(data.get("description") or "").strip(),
            scopes=tuple(raw_scopes),
            positive_examples=pos,
            negative_examples=neg,
            built_in=False,
        )
    return profiles


def _load_pins_file(memory_dir: Path, path: Path) -> dict[str, BindingRecord]:
    if not path.exists():
        return {}
    _assert_confined_no_symlink(memory_dir, path, label="pins file")
    data = load_toml_file(path)
    entries_tbl = data.get("entries") or {}
    if not isinstance(entries_tbl, dict):
        raise SchemaError(f"Invalid pins table in {path}")
    out: dict[str, BindingRecord] = {}
    for uri, rec in entries_tbl.items():
        if not isinstance(rec, dict):
            raise SchemaError(f"Invalid pin record for {uri} in {path}")
        b = str(rec.get("binding") or "")
        d = str(rec.get("digest") or "")
        if b not in ("pin", "unpinned"):
            raise SchemaError(f"Invalid pin binding {b!r} for {uri} in {path}")
        out[str(uri)] = BindingRecord(uri=str(uri), binding="pin" if b == "pin" else "on-demand", digest=d)
    return out


def _load_bindings_dir(
    memory_dir: Path,
    subdir_name: str,
    sharing: SharingKind,
) -> tuple[dict[str, BindingRecord], dict[str, ProfileBindings]]:
    bdir = memory_dir / subdir_name
    if not bdir.exists():
        return {}, {}
    _assert_confined_no_symlink(memory_dir, bdir, label=f"{subdir_name} directory")
    if not bdir.is_dir():
        return {}, {}
    pins = _load_pins_file(memory_dir, bdir / "_pins.toml")
    bindings: dict[str, ProfileBindings] = {}
    for bfile in sorted(bdir.glob("*.toml")):
        if bfile.name == "_pins.toml":
            continue
        _assert_confined_no_symlink(memory_dir, bfile, label="bindings file")
        data = load_toml_file(bfile)
        pid = str(data.get("profile") or bfile.stem).strip()
        if pid != bfile.stem or not PROFILE_ID_RE.match(pid):
            raise SchemaError(f"Bindings profile {pid!r} must match filename {bfile.stem!r}: {bfile}")
        pdig = str(data.get("profile_digest") or "").strip()
        raw_entries = data.get("entries") or {}
        if not isinstance(raw_entries, dict):
            raise SchemaError(f"Invalid entries table in {bfile}")
        emap: dict[str, BindingRecord] = {}
        for uri, rec in raw_entries.items():
            if not isinstance(rec, dict):
                raise SchemaError(f"Invalid binding record for {uri} in {bfile}")
            b = str(rec.get("binding") or "")
            d = str(rec.get("digest") or "")
            if b not in BINDING_KINDS:
                raise SchemaError(f"Invalid binding {b!r} for {uri} in {bfile}")
            emap[str(uri)] = BindingRecord(uri=str(uri), binding=b, digest=d)  # type: ignore[arg-type]
        bindings[pid] = ProfileBindings(profile=pid, profile_digest=pdig, sharing=sharing, entries=emap)
    return pins, bindings


def load_store(
    repo_root: Path | str,
    *,
    include_local: bool = True,
    validate_cites: bool = False,
) -> LoadedStore:
    """Load a single v4 store from `<repo_root>/.memory/` with strict symlink rejection (P0-4)."""
    root = Path(repo_root).expanduser().resolve()
    mem_dir = root / ".memory"
    if mem_dir.is_symlink():
        raise ValidationError(f"Refusing symlink .memory directory: {mem_dir}")
    manifest_path = mem_dir / "memory.toml"
    if not manifest_path.exists():
        raise SchemaError(f"Not a v4 memory store (missing {manifest_path})")
    _assert_confined_no_symlink(mem_dir, manifest_path, label="memory.toml")
    data = load_toml_file(manifest_path)
    if data.get("schema") != 4:
        raise SchemaError(f"Unsupported store schema {data.get('schema')!r} in {manifest_path} (expected 4)")
    store_id = str(data.get("store") or "").strip()
    if not STORE_ID_RE.match(store_id):
        raise SchemaError(f"Invalid store id {store_id!r} in {manifest_path}")
    wc = str(data.get("write_confirmation") or "confirm-structural").strip()
    if wc not in WRITE_CONFIRMATION_MODES:
        raise SchemaError(f"Invalid write_confirmation {wc!r} in {manifest_path}")

    local_cfg: dict[str, Any] = {}
    local_cfg_path = mem_dir / "config.local.toml"
    if include_local and local_cfg_path.exists():
        _assert_confined_no_symlink(mem_dir, local_cfg_path, label="config.local.toml")
        local_cfg = load_toml_file(local_cfg_path)
        if "write_confirmation" in local_cfg:
            lwc = str(local_cfg["write_confirmation"]).strip()
            if lwc not in WRITE_CONFIRMATION_MODES:
                raise SchemaError(f"Invalid local write_confirmation {lwc!r}")
            wc = lwc

    raw_imports = data.get("imports") or {}
    if not isinstance(raw_imports, dict):
        raise SchemaError(f"'imports' must be a table in {manifest_path}")
    imports: list[ImportSpec] = []
    for imp_store, spec in sorted(raw_imports.items()):
        if not isinstance(spec, dict) or not spec.get("source"):
            raise SchemaError(f"Invalid import spec for {imp_store!r} in {manifest_path}")
        # Preserve explicit empty `scopes = []` as empty allowlist (P1-2!)
        if "scopes" in spec:
            raw_sc = spec["scopes"]
            if not isinstance(raw_sc, list) or not all(isinstance(s, str) for s in raw_sc):
                raise SchemaError(f"Import {imp_store!r} 'scopes' must be a list of strings")
            scopes = tuple(raw_sc)
        else:
            scopes = ("**",)
        commit = str(spec["commit"]).strip() if spec.get("commit") else None
        imports.append(ImportSpec(store=str(imp_store), source=str(spec["source"]), scopes=scopes, commit=commit))

    config = StoreConfig(
        schema=4,
        store=store_id,
        write_confirmation=wc,
        imports=tuple(imports),
        description=str(data.get("description") or "").strip(),
    )

    shared_entries = _load_entries_dir(store_id, mem_dir, "entries", "shared")
    local_entries = _load_entries_dir(store_id, mem_dir, "entries.local", "local") if include_local else {}
    overlap = set(shared_entries) & set(local_entries)
    if overlap:
        raise ValidationError(f"Entries collide between shared entries/ and entries.local/: {sorted(overlap)}")
    all_entries = {**shared_entries, **local_entries}

    if validate_cites:
        for entry in all_entries.values():
            for cite in entry.cites:
                resolved = resolve_confined_path(root, cite)
                if not resolved.exists():
                    raise ValidationError(f"Broken citation in {entry.uri}: {cite!r} not found under {root}")

    profiles = _load_profiles_dir(store_id, mem_dir)
    shared_pins, shared_bindings = _load_bindings_dir(mem_dir, "bindings", "shared")
    if include_local:
        local_pins, local_bindings = _load_bindings_dir(mem_dir, "bindings.local", "local")
    else:
        local_pins, local_bindings = {}, {}

    return LoadedStore(
        root=root,
        memory_dir=mem_dir,
        config=config,
        entries=all_entries,
        profiles=profiles,
        shared_pins=shared_pins,
        local_pins=local_pins,
        shared_bindings=shared_bindings,
        local_bindings=local_bindings,
        local_config=local_cfg,
    )


def _parse_import_map_env() -> dict[str, Path]:
    raw = os.environ.get("MEM_IMPORT_MAP", "").strip()
    if not raw:
        return {}
    mapping: dict[str, Path] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        mapping[k.strip()] = Path(v.strip()).expanduser().resolve()
    return mapping


def resolve_import_source_root(
    parent_root: Path,
    imp: ImportSpec,
    *,
    local_remaps: dict[str, str] | None = None,
    allow_ambient_remaps: bool = True,
    frozen: FrozenManifest | None = None,
) -> Path:
    """Resolve an import source path cleanly, failing closed on offline git sources or frozen violations."""
    if frozen is not None:
        if imp.store not in frozen.allowed_stores:
            raise FrozenPolicyError(f"Import {imp.store!r} is not listed in frozen manifest")
        pinned = frozen.allowed_stores[imp.store].get("root")
        if not pinned:
            raise FrozenPolicyError(f"Frozen manifest missing root for store {imp.store!r}")
        return Path(str(pinned)).resolve()

    if allow_ambient_remaps:
        env_map = _parse_import_map_env()
        if imp.store in env_map:
            return env_map[imp.store]
        if local_remaps and imp.store in local_remaps:
            return Path(local_remaps[imp.store]).expanduser().resolve()

    src = imp.source.strip()
    if src.startswith(("git+", "https://", "http://", "ssh://")):
        # P0-4: Ignore ambient MEM_GIT_CACHE_DIR when allow_ambient_remaps=False AND extract immutable snapshot
        # directly from the pinned Git commit object (`git archive <commit> -- .memory`) so mutable cache edits cannot leak!
        if allow_ambient_remaps and os.environ.get("MEM_GIT_CACHE_DIR", "").strip():
            cache_base = Path(os.environ["MEM_GIT_CACHE_DIR"]).expanduser().resolve()
        else:
            cache_base = (Path.home() / ".local" / "state" / "mem" / "git-cache").resolve()
        if not imp.commit:
            raise GraphError(f"Remote import {imp.store!r} ({src}) must pin an explicit commit/tag")
        cached = cache_base / imp.store / imp.commit
        if not cached.is_dir():
            raise GraphError(
                f"Offline fail-closed: remote import {imp.store!r}@{imp.commit} not materialized in cache {cached}"
            )
        import io
        import subprocess
        import tarfile
        import tempfile
        r_ver = subprocess.run(
            ["git", "-C", str(cached), "rev-parse", "--verify", f"{imp.commit}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
        if r_ver.returncode != 0:
            raise GraphError(f"Cached remote import {cached} does not contain commit {imp.commit!r}")
        full_commit = r_ver.stdout.strip()
        r_arc = subprocess.run(
            ["git", "-C", str(cached), "archive", "--format=tar", full_commit, ".memory"],
            capture_output=True, check=False,
        )
        if r_arc.returncode != 0 or not r_arc.stdout:
            raise GraphError(f"Failed to read pinned .memory tree from git commit {full_commit[:12]} in {cached}")
        tar_sha = hashlib.sha256(r_arc.stdout).hexdigest()[:16]
        imm_root = cache_base / ".pinned_trees" / imp.store / f"{full_commit}_{tar_sha}"
        # Always extract freshly from the verified git archive tar into a clean temp dir and swap atomically
        # (never blindly trust potentially mutated existing .pinned_trees contents! P0-4)
        imm_root.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".tree_{full_commit[:12]}_", dir=str(imm_root.parent)))
        try:
            with tarfile.open(fileobj=io.BytesIO(r_arc.stdout), mode="r:") as tf:
                tf.extractall(path=tmp_dir, filter="data")
            if imm_root.exists():
                import shutil
                old_dir = imm_root.parent / f".old_{full_commit[:12]}_{os.getpid()}"
                shutil.rmtree(old_dir, ignore_errors=True)
                try:
                    os.replace(imm_root, old_dir)
                except OSError:
                    shutil.rmtree(imm_root, ignore_errors=True)
                shutil.rmtree(old_dir, ignore_errors=True)
            os.replace(tmp_dir, imm_root)
        except Exception:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        return imm_root.resolve()

    cand = Path(src)
    if not cand.is_absolute():
        cand = (parent_root / cand).resolve()
    else:
        cand = cand.resolve()
    if not (cand / ".memory" / "memory.toml").is_file():
        raise GraphError(f"Imported store {imp.store!r} missing .memory/memory.toml at {cand}")
    return cand


@dataclass
class LoadedStoreGraph:
    primary: LoadedStore
    stores: dict[str, LoadedStore]
    topo_order: list[str]
    effective_entries: dict[str, Entry]
    effective_shared_pins: dict[str, BindingRecord]
    effective_local_pins: dict[str, BindingRecord]
    import_closure_uris: dict[str, set[str]]  # upstream_store -> permitted URI closure (including transitive!)
    store_effective_shared: dict[str, dict[str, Entry]]  # store_id -> its own shared effective entries
    store_effective_pins: dict[str, dict[str, BindingRecord]]  # store_id -> its own effective shared pins (P1-2!)


def load_store_graph(
    repo_root: Path | str,
    *,
    include_local: bool = True,
    allow_ambient_remaps: bool = True,
    validate_cites: bool = False,
    frozen: FrozenManifest | None = None,
) -> LoadedStoreGraph:
    """Load primary store plus its acyclic import DAG with strict hop-by-hop closure intersection (P1-2)."""
    eff_include_local = False if frozen is not None else include_local
    eff_remaps = False if (frozen is not None or not allow_ambient_remaps) else True
    primary = load_store(repo_root, include_local=eff_include_local, validate_cites=validate_cites)
    if frozen is not None and primary.config.store not in frozen.allowed_stores:
        raise FrozenPolicyError(f"Store {primary.config.store!r} is not listed in frozen manifest")

    loaded: dict[str, LoadedStore] = {primary.config.store: primary}
    declared_commits: dict[str, str | None] = {}
    local_remaps = (
        primary.local_config.get("import_remaps")
        if (eff_remaps and isinstance(primary.local_config, dict))
        else None
    )

    queue: list[LoadedStore] = [primary]
    while queue:
        cur = queue.pop(0)
        for imp in cur.config.imports:
            up_root = resolve_import_source_root(
                cur.root,
                imp,
                local_remaps=local_remaps,
                allow_ambient_remaps=eff_remaps,
                frozen=frozen,
            )
            if imp.store in loaded:
                # Duplicate edges MUST agree on canonical source root & commit (P1-2!)
                existing = loaded[imp.store]
                if existing.root.resolve() != up_root.resolve():
                    raise GraphError(
                        f"Conflicting import sources for {imp.store!r}: {existing.root} vs {up_root}"
                    )
                prev_commit = declared_commits.get(imp.store)
                if prev_commit != imp.commit:
                    raise GraphError(
                        f"Conflicting import commits for {imp.store!r}: {prev_commit!r} vs {imp.commit!r}"
                    )
                continue
            up_store = load_store(up_root, include_local=False, validate_cites=validate_cites)
            if up_store.config.store != imp.store:
                raise GraphError(
                    f"Import declares store {imp.store!r}, but {up_root} defines store {up_store.config.store!r}"
                )
            loaded[up_store.config.store] = up_store
            declared_commits[imp.store] = imp.commit
            queue.append(up_store)

    topo = validate_import_dag({sid: st.config for sid, st in loaded.items()})

    # Bottom-up shared closure computation so every hop intersects strictly with `imp.scopes` (P1-2!)
    store_eff_shared: dict[str, dict[str, Entry]] = {}
    store_eff_pins: dict[str, dict[str, BindingRecord]] = {}
    import_closure_by_store: dict[str, dict[str, set[str]]] = {}

    for sid in topo:
        st = loaded[sid]
        own_shared = {u: e for u, e in st.entries.items() if e.sharing == "shared"}
        eff_map: dict[str, Entry] = dict(own_shared)
        # Inherited pins collected first, then overridden by st.shared_pins (including `unpinned` tombstones!)
        eff_pins: dict[str, BindingRecord] = {}
        closures: dict[str, set[str]] = {}
        for imp in st.config.imports:
            up_eff = store_eff_shared[imp.store]
            sliced = [
                e for e in up_eff.values()
                if e.sharing == "shared" and matches_any_scope(e, imp.scopes, default_store=imp.store)
            ]
            cset = closures.setdefault(imp.store, set())
            up_pins = store_eff_pins[imp.store]
            for e in sliced:
                cset.add(e.uri)
                eff_map[e.uri] = e
                if e.uri in up_pins and e.uri not in eff_pins:
                    eff_pins[e.uri] = up_pins[e.uri]
        # Primary store's own pins (including explicit `unpinned` mask) always win over inherited pins!
        eff_pins.update(st.shared_pins)
        store_eff_shared[sid] = eff_map
        store_eff_pins[sid] = eff_pins
        import_closure_by_store[sid] = closures

    p_id = primary.config.store
    eff_entries: dict[str, Entry] = dict(store_eff_shared[p_id])
    if eff_include_local:
        for u, e in primary.entries.items():
            if e.sharing == "local":
                eff_entries[u] = e

    return LoadedStoreGraph(
        primary=primary,
        stores=loaded,
        topo_order=topo,
        effective_entries=eff_entries,
        effective_shared_pins=store_eff_pins[p_id],
        effective_local_pins=dict(primary.local_pins) if eff_include_local else {},
        import_closure_uris=import_closure_by_store[p_id],
        store_effective_shared=store_eff_shared,
        store_effective_pins=store_eff_pins,
    )


def load_workspace_manifest(workspace_root: Path | str) -> dict[str, Any]:
    """Load explicit workspace.toml (NEVER auto-scans subdirectories!)."""
    root = Path(workspace_root).expanduser().resolve()
    wpath = root / "workspace.toml"
    if not wpath.is_file():
        raise SchemaError(f"Missing explicit workspace manifest: {wpath}")
    data = load_toml_file(wpath)
    if data.get("schema") != 4:
        raise SchemaError(f"Unsupported workspace.toml schema: {data.get('schema')!r}")
    members = data.get("members")
    if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
        raise SchemaError(f"workspace.toml must declare explicit string list 'members': {wpath}")
    return data
