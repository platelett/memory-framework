"""Pure prompt rendering for memory-framework v4 (zero I/O, compact token budget)."""

from __future__ import annotations

from .model import Authority, ResolvedEntry, ResolvedView

_AUTHORITY_HEADERS: dict[Authority, tuple[str, str]] = {
    "policy": (
        "Policy constraints",
        "Mandatory whenever their activation condition matches.",
    ),
    "reference": (
        "Reference knowledge",
        "Authoritative factual layer.",
    ),
    "playbook": (
        "Playbook practices",
        "Default practice; yields to Policy, Reference, and direct task evidence.",
    ),
}


def render_view_markdown(
    view: ResolvedView,
    *,
    snapshot_sha: str,
    get_cmd_prefix: str = "mem get",
    write_confirmation: str = "confirm-structural",
    available_profiles: list[tuple[str, str]] | None = None,
    injection_id: str | None = None,
) -> str:
    """Render a compact, zero-URI-bloat prompt markdown view for a resolved profile."""
    if view.profile.id == "none":
        return ""

    inj = f" (injection {injection_id})" if injection_id else ""
    lines: list[str] = [
        f"# Workspace memory - profile `{view.profile.id}`{inj}",
        "",
        f"Store: `{view.store}` | Snapshot: `{snapshot_sha[:12]}` | Write policy: `{write_confirmation}`",
        "",
        "Bracketed IDs are stable 12-hex short keys. Load full source on demand:",
        f"`{get_cmd_prefix} <SHORT_KEY_OR_EXACT_WHEN>`",
        "",
    ]

    direct = [r for r in view.entries if r.binding in ("pin", "preload")]
    on_demand = [r for r in view.entries if r.binding == "on-demand"]

    for auth in ("policy", "reference", "playbook"):
        section_items = [r for r in direct if r.entry.authority == auth]
        if not section_items:
            continue
        hdr, desc = _AUTHORITY_HEADERS[auth]
        lines.append(f"## {hdr}")
        lines.append("")
        lines.append(desc)
        lines.append("")
        for item in section_items:
            e = item.entry
            tag = " [PIN]" if item.binding == "pin" else ""
            lines.append(f"### [{e.short_key}] {e.title}{tag}")
            lines.append("")
            cond_prefix = "Mandatory when:" if auth == "policy" else "When:"
            lines.append(f"{cond_prefix} {e.when}")
            lines.append("")
            lines.append(e.body.strip())
            lines.append("")

    if on_demand:
        lines.append("## On-demand memory catalog")
        lines.append("")
        lines.append(
            "When a condition below applies, load every matching entry before relying on it "
            f"via `{get_cmd_prefix} 'EXACT CONDITION'` or `{get_cmd_prefix} <SHORT_KEY>`:"
        )
        lines.append("")
        seen_when: set[str] = set()
        for item in on_demand:
            w = item.entry.when
            if w in seen_when:
                continue
            seen_when.add(w)
            lines.append(f"- {w}")
        lines.append("")

    if available_profiles:
        lines.append("## Subagent profiles")
        lines.append("")
        lines.append("Select an explicit profile when spawning a subagent:")
        for pid, ptitle in available_profiles:
            lines.append(f"- `{pid}` - {ptitle}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_delta_markdown(
    old_view: ResolvedView,
    new_view: ResolvedView,
    *,
    old_snapshot_sha: str,
    new_snapshot_sha: str,
    old_write_confirmation: str | None = None,
    new_write_confirmation: str | None = None,
    get_cmd_prefix: str = "mem get",
    injection_id: str | None = None,
) -> str | None:
    """Render a minimal delta between two immutable snapshots for the same profile.

    Returns `None` when the visible entries for this profile are completely unchanged.
    """
    if new_view.profile.id == "none":
        return None

    old_map = {r.entry.uri: r for r in old_view.entries if r.binding != "omit"}
    new_map = {r.entry.uri: r for r in new_view.entries if r.binding != "omit"}

    added_or_updated_direct: list[tuple[str, ResolvedEntry]] = []
    added_or_updated_ondemand: list[tuple[str, ResolvedEntry]] = []
    removed: list[ResolvedEntry] = []

    for uri in sorted(set(old_map) | set(new_map)):
        o = old_map.get(uri)
        n = new_map.get(uri)
        if n is None:
            assert o is not None
            removed.append(o)
            continue
        if n.binding in ("pin", "preload"):
            if o is None:
                added_or_updated_direct.append(("Added", n))
            elif o.binding not in ("pin", "preload"):
                added_or_updated_direct.append(("Promoted", n))
            elif o.entry.content_digest != n.entry.content_digest or o.binding != n.binding:
                added_or_updated_direct.append(("Updated", n))
        else:  # on-demand
            if o is None:
                added_or_updated_ondemand.append(("Added", n))
            elif o.binding in ("pin", "preload"):
                added_or_updated_ondemand.append(("Demoted to on-demand", n))
            elif o.entry.when != n.entry.when or o.entry.content_digest != n.entry.content_digest:
                added_or_updated_ondemand.append(("Updated", n))

    wc_changed = bool(
        old_write_confirmation is not None
        and new_write_confirmation is not None
        and old_write_confirmation != new_write_confirmation
    )
    if not added_or_updated_direct and not added_or_updated_ondemand and not removed and not wc_changed:
        return None

    inj = f" (injection {injection_id})" if injection_id else ""
    lines: list[str] = [
        f"# Workspace memory delta - profile `{new_view.profile.id}`{inj}",
        "",
        f"Store: `{new_view.store}` | Snapshot: `{old_snapshot_sha[:12]}` -> `{new_snapshot_sha[:12]}`",
        "",
    ]
    if wc_changed:
        lines.append(f"Write policy changed: `{old_write_confirmation}` -> `{new_write_confirmation}`")
        lines.append("")
    lines.extend([
        "Load on-demand entries via:",
        f"`{get_cmd_prefix} <SHORT_KEY_OR_EXACT_WHEN>`",
        "",
    ])

    if added_or_updated_direct:
        lines.append("## Added / updated preloaded entries")
        lines.append("")
        for change, item in added_or_updated_direct:
            e = item.entry
            tag = " [PIN]" if item.binding == "pin" else ""
            lines.append(f"### [{e.short_key}] {e.title}{tag} ({change})")
            lines.append("")
            cond_prefix = "Mandatory when:" if e.authority == "policy" else "When:"
            lines.append(f"{cond_prefix} {e.when}")
            lines.append("")
            lines.append(e.body.strip())
            lines.append("")

    if added_or_updated_ondemand:
        lines.append("## Added / updated on-demand entries")
        lines.append("")
        for change, item in added_or_updated_ondemand:
            e = item.entry
            lines.append(f"- [{e.short_key}] ({change}) {e.when}")
        lines.append("")

    if removed:
        lines.append("## Removed / omitted entries (superseded — do not rely on earlier copy)")
        lines.append("")
        for item in removed:
            e = item.entry
            lines.append(f"- [{e.short_key}] {e.title} (`{e.uri}`)")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_entry_detail(entry_list: list[ResolvedEntry] | list[object]) -> str:
    """Format full entry source for `mem get` stdout."""
    blocks: list[str] = []
    for item in entry_list:
        e = item.entry if isinstance(item, ResolvedEntry) else item
        cites_line = f"\nCites: {', '.join(e.cites)}" if e.cites else ""
        blocks.append(
            f"## [{e.short_key}] {e.title}\n"
            f"URI: {e.uri}\n"
            f"Authority: {e.authority} | Sharing: {e.sharing} | Digest: {e.content_digest[:12]}"
            f"{cites_line}\n"
            f"When: {e.when}\n\n"
            f"{e.body.strip()}\n"
        )
    return "\n---\n\n".join(blocks)
