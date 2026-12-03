"""Native `agy` hook driver (composition-based, strictly gated on MEM_AGY_HOOKS=1 for v3 coexistence)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from mem.store.loader import active_frozen_manifest
from mem.store.runtime import pin_session_snapshot, record_get_receipt, state_root

from .shared import (
    build_reloaded_entries_section,
    extract_receipt_from_tool_output,
    render_profile_payload,
)

_MEM_HEADER_RE = re.compile(r"# Workspace memory - profile `([^`]+)`(?: \(injection ([0-9a-f]+)\))?")
_SUBAGENT_PROFILE_RE = re.compile(r"^Memory-(?:Profile|Task):\s*([a-z0-9][a-z0-9_:-]*)\s*$")


def _conversation_state_path(conversation_id: str, base: Path | None = None) -> Path:
    safe = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]
    return (base or state_root()) / "agy_conversations" / f"{safe}.json"


def _load_conv_state(conversation_id: str, base: Path | None = None) -> dict[str, Any]:
    p = _conversation_state_path(conversation_id, base)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_conv_state(conversation_id: str, data: dict[str, Any], base: Path | None = None) -> None:
    p = _conversation_state_path(conversation_id, base)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _find_last_injection_in_transcript(transcript_text: str) -> tuple[str | None, str | None]:
    matches = list(_MEM_HEADER_RE.finditer(transcript_text or ""))
    if not matches:
        return None, None
    last = matches[-1]
    return last.group(1), last.group(2)


def handle_agy_hook(
    event: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_base: Path | None = None,
) -> dict[str, Any]:
    """Handle one `agy` hook event when `MEM_AGY_HOOKS=1` (zero interference with v3 `MEMORY_AGY_HOOKS=1`)."""
    e = env if env is not None else dict(os.environ)
    if e.get("MEM_AGY_HOOKS") != "1":
        return {"continue": True}

    frozen = active_frozen_manifest(e.get("MEM_FROZEN_MANIFEST") or None)
    workspace = e.get("MEM_WORKSPACE", "").strip() or None
    default_profile = e.get("MEM_PROFILE", "").strip() or (frozen.profile if frozen else "all-lazy")
    conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "default")

    if event == "PreToolUse":
        tool_name = str(payload.get("tool_name") or "")
        if tool_name == "invoke_subagent":
            tool_input = payload.get("tool_input") or {}
            prompt = str(tool_input.get("Prompt") or "")
            first_line = prompt.splitlines()[0].strip() if prompt.splitlines() else ""
            m = _SUBAGENT_PROFILE_RE.match(first_line)
            if not m:
                return {
                    "continue": False,
                    "decision": "block",
                    "reason": (
                        "Subagent Prompt must begin with `Memory-Profile: <profile>` "
                        "(or `Memory-Task: <profile>`), e.g. `Memory-Profile: all-lazy`."
                    ),
                }
            chosen = m.group(1)
            if frozen is not None and chosen != "inherit" and chosen not in frozen.allowed_profiles:
                return {
                    "continue": False,
                    "decision": "block",
                    "reason": f"Profile {chosen!r} is forbidden by frozen manifest.",
                }
        return {"continue": True}

    if event == "PostToolUse":
        tool_output = str(payload.get("tool_output") or "")
        receipt = extract_receipt_from_tool_output(tool_output)
        if receipt and receipt.get("keys"):
            cstate = _load_conv_state(conv_id, state_base)
            gen_id = str(cstate.get("generation_id") or receipt.get("generation_id") or "default")
            items = [{"short_key": str(k)} for k in receipt["keys"]]
            if frozen is None:
                record_get_receipt(
                    conversation_id=conv_id,
                    generation_id=gen_id,
                    entries=items,
                    base=state_base,
                )
        return {"continue": True}

    if event == "PreInvocation":
        cstate = _load_conv_state(conv_id, state_base)
        profile = str(cstate.get("profile") or default_profile)
        if profile == "none":
            return {"continue": True}

        transcript_text = str(payload.get("transcript_text") or "")
        seen_prof, seen_inj = _find_last_injection_in_transcript(transcript_text)
        expected_inj = cstate.get("injection_id")

        # Already injected and still present in live transcript -> no-op
        if expected_inj and seen_inj == expected_inj and seen_prof == profile:
            return {"continue": True}

        # Fresh start OR post-compaction re-injection!
        snap_sha = cstate.get("snapshot_sha") or (e.get("MEM_SNAPSHOT") or None)
        inj_id = hashlib.sha256(f"{conv_id}\0{profile}\0{snap_sha or 'new'}".encode("utf-8")).hexdigest()[:12]
        rendered = render_profile_payload(
            repo_root=workspace,
            profile=profile,
            snapshot_sha=snap_sha,
            shared_only=(frozen is not None),
            state_base=state_base,
            frozen=frozen,
            require_fresh=True,
            injection_id=inj_id,
        )
        eff_snap = rendered["snapshot_sha"]
        gen_id = str(cstate.get("generation_id") or hashlib.sha256(f"{conv_id}\0{eff_snap}".encode("utf-8")).hexdigest()[:12])

        if frozen is None and workspace:
            pin_session_snapshot(
                session_id=f"agy-{conv_id}",
                snapshot_sha=eff_snap,
                repo_root=Path(workspace),
                profile=profile,
                base=state_base,
            )

        reloaded = ""
        if expected_inj and seen_inj != expected_inj:
            # Compaction occurred -> re-inject ONLY this conversation's `(conversation_id, generation_id)` receipts!
            reloaded = build_reloaded_entries_section(
                conversation_id=conv_id,
                generation_id=gen_id,
                snapshot_sha=eff_snap,
                repo_root=workspace,
                state_base=state_base,
                frozen=frozen,
            )

        _save_conv_state(
            conv_id,
            {
                "conversation_id": conv_id,
                "profile": profile,
                "snapshot_sha": eff_snap,
                "generation_id": gen_id,
                "injection_id": inj_id,
            },
            state_base,
        )
        return {
            "continue": True,
            "systemMessage": rendered["markdown"] + reloaded,
        }

    return {"continue": True}
