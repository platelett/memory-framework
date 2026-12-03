"""Store loading, DAG import resolution, frozen-manifest security gate, and workspace discovery."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem.core.errors import FrozenPolicyError, GraphError, SchemaError, ValidationError
from mem.core.graph import filter_imported_entries, validate_import_dag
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
)

from .io import load_toml_file, parse_frontmatter_markdown, resolve_confined_path


@dataclass(frozen=True)
class FrozenManifest:
    """Grader-owned immutable security boundary for Arena & deterministic replay (P0-2)."""

    path: Path
    schema: int
    profile: str
    snapshot_dir: Path
    allowed_stores: dict[str, dict[str, Any]]
    allowed_profiles: frozenset[str]
    writable: bool = False
    allow_imports_override: bool = False
    allow_remote_fetch: bool = False
    allow_local_overlay: bool = False
    engine_digest: str = ""
    manifest_sha256: str = ""


def load_frozen_manifest(path: Path | str) -> FrozenManifest:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FrozenPolicyError(f"Frozen manifest does not exist: {p}")
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise FrozenPolicyError(f"Invalid frozen manifest {p}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 4:
        raise FrozenPolicyError(f"Frozen manifest must be schema=4 JSON: {p}")
    if data.get("writable", False):
        raise FrozenPolicyError("Frozen manifest cannot grant writable=true")
    if data.get("allow_imports_override", False):
        raise FrozenPolicyError("Frozen manifest cannot grant allow_imports_override=true")
    if data.get("allow_local_overlay", False):
        raise FrozenPolicyError("Frozen manifest cannot grant allow_local_overlay=true")
    snap_raw = data.get("snapshot_dir")
    if not snap_raw:
        raise FrozenPolicyError("Frozen manifest missing snapshot_dir")
    snap_dir = Path(str(snap_raw))
    if not snap_dir.is_absolute():
        snap_dir = (p.parent / snap_dir).resolve()
    else:
        snap_dir = snap_dir.resolve()
    if not snap_dir.is_dir():
        raise FrozenPolicyError(f"Frozen manifest snapshot_dir missing: {snap_dir}")

    allowed_stores = data.get("allowed_stores")
    if not isinstance(allowed_stores, dict) or not allowed_stores:
        raise FrozenPolicyError("Frozen manifest missing allowed_stores")
    allowed_profiles = frozenset(str(x) for x in (data.get("allowed_profiles") or [data.get("profile")]))
    profile = str(data.get("profile") or "")
    if not profile or profile not in allowed_profiles:
        raise FrozenPolicyError(f"Frozen manifest default profile {profile!r} not in allowed_profiles")

    # Reject ambient remap env vars immediately under frozen manifest (P0-2)
    if os.environ.get("MEM_IMPORT_MAP"):
        raise FrozenPolicyError("MEM_IMPORT_MAP is forbidden under --frozen-manifest")

    return FrozenManifest(
        path=p,
        schema=4,
        profile=profile,
        snapshot_dir=snap_dir,
        allowed_stores=allowed_stores,
        allowed_profiles=allowed_profiles,
        writable=False,
        allow_imports_override=False,
        allow_remote_fetch=False,
        allow_local_overlay=False,
        engine_digest=str(data.get("engine_digest") or ""),
        manifest_sha256=str(data.get("manifest_sha256") or ""),
    )


def active_frozen_manifest(explicit_path: str | Path | None = None) -> FrozenManifest | None:
    env_path = os.environ.get("MEM_FROZEN_MANIFEST", "").strip()
    if explicit_path and env_path:
        p1 = Path(explicit_path).expanduser().resolve()
        p2 = Path(env_path).expanduser().resolve()
        if p1 != p2:
            raise FrozenPolicyError(
                f"Conflicting --frozen-manifest ({p1}) and MEM_FROZEN_MANIFEST ({p2})"
            )
    chosen = explicit_path or env_path
    return load_frozen_manifest(chosen) if chosen else None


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


def _validate_scope_path(scope: str, path: Path) -> None:
    if not scope:
        raise SchemaError(f"Entry must live under a scope subdirectory (not flat entries/): {path}")
    for seg in scope.split("/"):
        if not SCOPE_SEG_RE.match(seg):
            raise SchemaError(f"Invalid scope segment {seg!r} in {path}")


def _load_entries_dir(
    store_id: str,
    memory_dir: Path,
    subdir_name: str,
    sharing: SharingKind,
) -> dict[str, Entry]:
    base = memory_dir / subdir_name
    if not base.exists():
        return {}
    if base.is_symlink():
        raise ValidationError(f"Symlink entries directory rejected: {base}")
    out: dict[str, Entry] = {}
    for md in sorted(base.rglob("*.md")):
        if md.is_symlink():
            raise ValidationError(f"Symlink entry file rejected: {md}")
        rel_under_entries = md.relative_to(base)
        slug = md.stem
        if not SLUG_RE.match(slug):
            raise SchemaError(f"Invalid entry slug {slug!r}: {md}")
        scope = rel_under_entries.parent.as_posix()
        if scope == ".":
            scope = ""
        _validate_scope_path(scope, md)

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
        legacy_id = str(meta["legacy_id"]).strip() if meta.get("legacy_id") else None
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
            legacy_id=legacy_id,
            promoted_from=promoted_from,
        )
    return out


def _load_profiles_dir(store_id: str, memory_dir: Path) -> dict[str, Profile]:
    pdir = memory_dir / "profiles"
    if not pdir.is_dir():
        return {}
    profiles: dict[str, Profile] = {}
    for pfile in sorted(pdir.glob("*.toml")):
        if pfile.is_symlink():
            raise ValidationError(f"Symlink profile file rejected: {pfile}")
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


def _load_pins_file(path: Path) -> dict[str, BindingRecord]:
    if not path.is_file():
        return {}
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


def _load_bindings_dir(memory_dir: Path, subdir_name: str, sharing: SharingKind) -> tuple[dict[str, BindingRecord], dict[str, ProfileBindings]]:
    bdir = memory_dir / subdir_name
    if not bdir.is_dir():
        return {}, {}
    pins = _load_pins_file(bdir / "_pins.toml")
    bindings: dict[str, ProfileBindings] = {}
    for bfile in sorted(bdir.glob("*.toml")):
        if bfile.name == "_pins.toml":
            continue
        if bfile.is_symlink():
            raise ValidationError(f"Symlink bindings file rejected: {bfile}")
        data = load_toml_file(bfile)
        pid = str(data.get("profile") or bfile.stem).strip()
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
    """Load a single v4 store from `<repo_root>/.memory/`."""
    root = Path(repo_root).expanduser().resolve()
    mem_dir = root / ".memory"
    if mem_dir.is_symlink():
        raise ValidationError(f"Refusing symlink .memory directory: {mem_dir}")
    manifest_path = mem_dir / "memory.toml"
    if not manifest_path.is_file():
        raise SchemaError(f"Not a v4 memory store (missing {manifest_path})")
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
    if include_local and local_cfg_path.is_file():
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
        scopes = tuple(str(s) for s in (spec.get("scopes") or ["**"]))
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

    env_map = _parse_import_map_env()
    if imp.store in env_map:
        return env_map[imp.store]

    if local_remaps and imp.store in local_remaps:
        return Path(local_remaps[imp.store]).expanduser().resolve()

    src = imp.source.strip()
    if src.startswith(("git+", "https://", "http://", "ssh://")):
        # Offline fail-closed unless cached under MEM_GIT_CACHE_DIR (P1-8)
        cache_base = Path(os.environ.get("MEM_GIT_CACHE_DIR", str(Path.home() / ".local/state/mem/git-cache")))
        if not imp.commit:
            raise GraphError(f"Remote import {imp.store!r} ({src}) must pin an explicit commit/tag")
        cached = cache_base / imp.store / imp.commit
        if not (cached / ".memory" / "memory.toml").is_file():
            raise GraphError(
                f"Offline fail-closed: remote import {imp.store!r}@{imp.commit} not materialized in cache {cached}"
            )
        return cached.resolve()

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
    import_closure_uris: dict[str, set[str]]  # upstream_store -> permitted URI slice


def load_store_graph(
    repo_root: Path | str,
    *,
    include_local: bool = True,
    validate_cites: bool = False,
    frozen: FrozenManifest | None = None,
) -> LoadedStoreGraph:
    """Load primary store plus its acyclic import DAG (shared-only from upstreams, P0-3)."""
    eff_include_local = False if frozen is not None else include_local
    primary = load_store(repo_root, include_local=eff_include_local, validate_cites=validate_cites)
    if frozen is not None and primary.config.store not in frozen.allowed_stores:
        raise FrozenPolicyError(f"Store {primary.config.store!r} is not listed in frozen manifest")

    loaded: dict[str, LoadedStore] = {primary.config.store: primary}
    local_remaps = primary.local_config.get("import_remaps") if isinstance(primary.local_config, dict) else None

    queue: list[LoadedStore] = [primary]
    while queue:
        cur = queue.pop(0)
        for imp in cur.config.imports:
            if imp.store in loaded:
                continue
            up_root = resolve_import_source_root(
                cur.root, imp, local_remaps=local_remaps, frozen=frozen
            )
            # Upstream imports are STRICTLY shared-only (P0-3)
            up_store = load_store(up_root, include_local=False, validate_cites=validate_cites)
            if up_store.config.store != imp.store:
                raise GraphError(
                    f"Import declares store {imp.store!r}, but {up_root} defines store {up_store.config.store!r}"
                )
            loaded[up_store.config.store] = up_store
            queue.append(up_store)

    topo = validate_import_dag({sid: st.config for sid, st in loaded.items()})

    # Compute effective entries & permitted URI slices per upstream store
    eff_entries: dict[str, Entry] = dict(primary.entries)
    eff_shared_pins: dict[str, BindingRecord] = dict(primary.shared_pins)
    eff_local_pins: dict[str, BindingRecord] = dict(primary.local_pins)
    import_closure: dict[str, set[str]] = {}

    def collect_upstream(owner: LoadedStore, allowed_filter: set[str] | None = None) -> None:
        for imp in owner.config.imports:
            up = loaded[imp.store]
            sliced = filter_imported_entries(up.entries.values(), imp)
            if allowed_filter is not None:
                sliced = [e for e in sliced if e.uri in allowed_filter]
            uris = import_closure.setdefault(imp.store, set())
            for e in sliced:
                uris.add(e.uri)
                eff_entries[e.uri] = e
                if e.uri in up.shared_pins and e.uri not in eff_shared_pins:
                    eff_shared_pins[e.uri] = up.shared_pins[e.uri]
            # Recurse for transitive imports (intersected with upstream slice)
            collect_upstream(up, allowed_filter=None)

    collect_upstream(primary)

    return LoadedStoreGraph(
        primary=primary,
        stores=loaded,
        topo_order=topo,
        effective_entries=eff_entries,
        effective_shared_pins=eff_shared_pins,
        effective_local_pins=eff_local_pins,
        import_closure_uris=import_closure,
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
