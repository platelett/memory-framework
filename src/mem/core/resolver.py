"""Pure profile resolution, binding lookup, strict digest freshness, and cross-store intersection (zero I/O)."""

from __future__ import annotations

from collections.abc import Iterable

from .errors import LookupError
from .graph import assert_unique_short_keys, matches_any_scope
from .model import (
    AUTHORITY_RANK,
    BindingKind,
    BindingRecord,
    Entry,
    Profile,
    ProfileBindings,
    ResolvedEntry,
    ResolvedView,
)


def builtin_profile(profile_id: str, *, store: str) -> Profile:
    if profile_id == "all-lazy":
        return Profile(
            id="all-lazy",
            store=store,
            title="All entries on-demand",
            description="Only globally pinned entries are preloaded; all other entries are on-demand.",
            scopes=("**",),
            built_in=True,
        )
    if profile_id == "all-eager":
        return Profile(
            id="all-eager",
            store=store,
            title="All entries preloaded",
            description="Every entry in scope is preloaded up front.",
            scopes=("**",),
            built_in=True,
        )
    if profile_id == "none":
        return Profile(
            id="none",
            store=store,
            title="No memory",
            description="Memory disabled for this task.",
            scopes=(),
            built_in=True,
        )
    raise LookupError(f"Unknown built-in profile: {profile_id}")


def _entry_sort_key(re_item: ResolvedEntry) -> tuple[int, str, str, str]:
    e = re_item.entry
    return (AUTHORITY_RANK[e.authority], e.store, e.scope, e.slug)


def resolve_profile_view(
    *,
    store: str,
    profile: Profile,
    entries: Iterable[Entry],
    shared_pins: dict[str, BindingRecord],
    local_pins: dict[str, BindingRecord],
    shared_bindings: ProfileBindings | None,
    local_bindings: ProfileBindings | None,
    include_local: bool = True,
    caller_allowed_uris: set[str] | None = None,
) -> ResolvedView:
    """Resolve effective bindings for `profile` with Option-A strict full-body digest checking.

    If `caller_allowed_uris` is provided (cross-store `<store>:<profile>` passthrough, P1-8),
    the visible set is strictly intersected with `caller_allowed_uris` to prevent privilege escalation.
    """
    entry_list = [e for e in entries if include_local or e.sharing == "shared"]
    assert_unique_short_keys(entry_list)

    if profile.id == "none":
        return ResolvedView(store=store, profile=profile, entries=(), stale_entries=())

    resolved: list[ResolvedEntry] = []
    stale_list: list[ResolvedEntry] = []

    for entry in sorted(entry_list, key=lambda x: (x.store, x.scope, x.slug)):
        if caller_allowed_uris is not None and entry.uri not in caller_allowed_uris:
            continue
        if not matches_any_scope(entry, profile.scopes, default_store=profile.store):
            continue

        pin_map = shared_pins if entry.sharing == "shared" else local_pins
        pin_rec = pin_map.get(entry.uri)

        # Strict digest check ONLY for active pins (an `unpinned` tombstone masks inherited pins cleanly without staling built-ins, P1-3)
        if pin_rec is not None and pin_rec.binding == "pin":
            if pin_rec.digest != entry.content_digest:
                item = ResolvedEntry(
                    entry=entry,
                    binding="on-demand",
                    stale=True,
                    stale_reason=f"pin digest mismatch ({pin_rec.digest[:12]} != {entry.content_digest[:12]})",
                )
                stale_list.append(item)
                continue
            resolved.append(ResolvedEntry(entry=entry, binding="pin"))
            continue

        if profile.id == "all-lazy":
            resolved.append(ResolvedEntry(entry=entry, binding="on-demand"))
            continue
        if profile.id == "all-eager":
            resolved.append(ResolvedEntry(entry=entry, binding="preload"))
            continue

        pb = shared_bindings if entry.sharing == "shared" else local_bindings
        if pb is None:
            stale_list.append(
                ResolvedEntry(
                    entry=entry,
                    binding="on-demand",
                    stale=True,
                    stale_reason=f"missing bindings file for profile {profile.id!r} ({entry.sharing})",
                )
            )
            continue
        if pb.profile_digest and pb.profile_digest != profile.digest:
            stale_list.append(
                ResolvedEntry(
                    entry=entry,
                    binding="on-demand",
                    stale=True,
                    stale_reason=f"profile definition changed ({pb.profile_digest[:12]} != {profile.digest[:12]})",
                )
            )
            continue

        brec = pb.entries.get(entry.uri)
        if brec is None:
            stale_list.append(
                ResolvedEntry(
                    entry=entry,
                    binding="on-demand",
                    stale=True,
                    stale_reason=f"entry unannotated for profile {profile.id!r}",
                )
            )
            continue
        if brec.digest != entry.content_digest:
            stale_list.append(
                ResolvedEntry(
                    entry=entry,
                    binding="on-demand",
                    stale=True,
                    stale_reason=f"entry content changed ({brec.digest[:12]} != {entry.content_digest[:12]})",
                )
            )
            continue

        eff_binding: BindingKind = brec.binding
        resolved.append(ResolvedEntry(entry=entry, binding=eff_binding))

    resolved.sort(key=_entry_sort_key)
    stale_list.sort(key=_entry_sort_key)
    return ResolvedView(
        store=store,
        profile=profile,
        entries=tuple(resolved),
        stale_entries=tuple(stale_list),
    )


def lookup_entries(
    entries: Iterable[Entry],
    queries: Iterable[str],
) -> tuple[list[Entry], list[str]]:
    """Lookup entries by 12-hex short_key, full URI, legacy_id, legacy 12-hex key, or exact `when`.

    Returns `(matched_entries, unmatched_queries)`. Fails loudly on ambiguous key matches.
    """
    all_entries = list(entries)
    by_uri: dict[str, Entry] = {e.uri: e for e in all_entries}
    by_short: dict[str, list[Entry]] = {}
    by_legacy: dict[str, list[Entry]] = {}
    by_legacy_short: dict[str, list[Entry]] = {}
    by_when: dict[str, list[Entry]] = {}

    for e in all_entries:
        by_short.setdefault(e.short_key, []).append(e)
        if e.legacy_id:
            by_legacy.setdefault(e.legacy_id, []).append(e)
            if e.legacy_short_key:
                by_legacy_short.setdefault(e.legacy_short_key, []).append(e)
        by_when.setdefault(e.when, []).append(e)

    matched: list[Entry] = []
    seen_uris: set[str] = set()
    misses: list[str] = []

    def add_one(ent: Entry) -> None:
        if ent.uri not in seen_uris:
            seen_uris.add(ent.uri)
            matched.append(ent)

    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        if q in by_uri:
            add_one(by_uri[q])
            continue
        if q in by_short:
            hits = by_short[q]
            if len(hits) > 1:
                raise LookupError(f"Ambiguous short_key {q!r}: {[h.uri for h in hits]}")
            add_one(hits[0])
            continue
        if q in by_legacy:
            hits = by_legacy[q]
            if len(hits) > 1:
                raise LookupError(f"Ambiguous legacy_id {q!r}: {[h.uri for h in hits]}")
            add_one(hits[0])
            continue
        if q in by_legacy_short:
            hits = by_legacy_short[q]
            if len(hits) > 1:
                raise LookupError(f"Ambiguous legacy short key {q!r}: {[h.uri for h in hits]}")
            add_one(hits[0])
            continue
        if q in by_when:
            for ent in sorted(by_when[q], key=lambda x: x.uri):
                add_one(ent)
            continue
        misses.append(q)

    return matched, misses
