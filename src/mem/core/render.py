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


def render_entry_detail(entry_list: list[ResolvedEntry] | list[object]) -> str:
    """Format full entry source for `mem get` stdout."""
    blocks: list[str] = []
    for item in entry_list:
        e = item.entry if isinstance(item, ResolvedEntry) else item
        cites_line = f"\nCites: {', '.join(e.cites)}" if e.cites else ""
        legacy_line = f"\nLegacy-ID: {e.legacy_id}" if e.legacy_id else ""
        blocks.append(
            f"## [{e.short_key}] {e.title}\n"
            f"URI: {e.uri}\n"
            f"Authority: {e.authority} | Sharing: {e.sharing} | Digest: {e.content_digest[:12]}"
            f"{legacy_line}{cites_line}\n"
            f"When: {e.when}\n\n"
            f"{e.body.strip()}\n"
        )
    return "\n---\n\n".join(blocks)
