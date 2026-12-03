#!/usr/bin/env python3
"""Antigravity lifecycle hooks that inject task-bound Memory into conversations.

The installed plugin shim runs this file only inside a process tree started by
`memory-agy` (`MEMORY_AGY_HOOKS=1`). A plain `agy` never reaches it.

Events handled:

* `PreInvocation` - before every model call. Injects the selected task's
  freshly rendered Memory view when the conversation has none yet (new
  conversation, resumed conversation without Memory, subagent), when a history
  compaction checkpoint appeared since the last injection, or when a new launch
  resumes the conversation with a different task or changed Memory.
* `PreToolUse` on `invoke_subagent` - the parent agent must name the Memory task
  of every subagent with a `Memory-Task:` first line; anything else is denied.
* `PostToolUse` on `invoke_subagent` - binds the created subagent conversations
  to the tasks their parent selected.
* `PostToolUse` on `run_command` - records which lazy records the loader
  returned in this conversation so a later re-injection can name them.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

sys.dont_write_bytecode = True

FRAMEWORK_ROOT = Path(__file__).resolve().parents[2]
for _entry in (str(FRAMEWORK_ROOT / "clients"), str(FRAMEWORK_ROOT / "lib")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from memory_framework.errors import MemoryFrameworkError, ValidationError  # noqa: E402
from memory_framework.modes import active_session_mode  # noqa: E402
from memory_framework.published import load_task_types_with_published_fallback  # noqa: E402
from memory_framework.rendering import render_auto_view, render_task_view  # noqa: E402
from memory_framework.tasking import BUILT_IN_TASKS  # noqa: E402
from memory_framework.workspace import (  # noqa: E402
    Workspace,
    atomic_write_json,
    discover_workspace,
    ensure_external_private_directory,
    external_readonly_runtime_root,
)


STATE_VERSION = 1
HOOKS_ENV = "MEMORY_AGY_HOOKS"
AUTO_INSTRUCTIONS_ENV = "MEMORY_AGY_AUTO_INSTRUCTIONS"
SESSION_NOTE_ENV = "MEMORY_AGY_SESSION_NOTE"
ASSIGNMENT_WAIT_ENV = "MEMORY_AGY_ASSIGNMENT_WAIT"
DIRECTIVE_NAME = "Memory-Task"
NO_MEMORY = "none"
INHERIT = "inherit"
AUTO = "auto"
SUBAGENT_TOOL = "invoke_subagent"
COMMAND_TOOL = "run_command"

_DIRECTIVE_RE = re.compile(r"\s*memory[-_ ]task\s*:\s*`?([A-Za-z0-9][A-Za-z0-9._-]*)`?\s*\Z", re.IGNORECASE)
_CONVERSATION_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
_RESULT_CONVERSATION_RE = re.compile(
    r'"conversationId"\s*:\s*"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"'
)
_LOADED_RECORD_RE = re.compile(
    r"^Short ID: ([0-9a-f]{12})\r?\nSource: [^\r\n]+\r?\nContent SHA-256: [0-9a-f]{64}\r?$",
    re.MULTILINE,
)
_MESSAGE_RE = re.compile(r"\[Message\][^\n]*?\bsender=(\S+)[^\n]*?\bcontent=", re.DOTALL)
_HOOK_ORIGIN_RE = r"The following system message was injected by a PreInvocation hook:\s*"
_SYSTEM_ENVELOPE_RE = (
    r"(?:The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[^\r\n]*\s*)?"
    r"<SYSTEM_MESSAGE>\s*"
)
_INJECTION_RE = re.compile(
    rf"(?:{_SYSTEM_ENVELOPE_RE}{_HOOK_ORIGIN_RE}|(?:{_HOOK_ORIGIN_RE})?)"
    r"# Workspace memory - task `[^`\n]+` \(injection ([0-9a-f]{12})\)(?:\r?\n|$)"
)
MAX_DELIVERY_ATTEMPTS = 3


class HookFailure(MemoryFrameworkError):
    """A condition that must stop the turn instead of running without Memory."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _conversation_id(value: object) -> str:
    if not isinstance(value, str) or not _CONVERSATION_RE.fullmatch(value):
        raise HookFailure(f"hook payload has no usable conversation ID: {value!r}")
    return value.lower()


def parse_directive(prompt: object) -> str | None:
    """Return the task named by the first non-empty line of a subagent prompt."""
    if not isinstance(prompt, str):
        return None
    for line in prompt.splitlines():
        if not line.strip():
            continue
        match = _DIRECTIVE_RE.match(line)
        return match.group(1) if match else None
    return None


def subagent_prompts(arguments: object) -> list[object]:
    """Prompts of one `invoke_subagent` call, for both the flat and the list form."""
    if not isinstance(arguments, dict):
        return []
    listed = arguments.get("Subagents")
    if isinstance(listed, list):
        return [item.get("Prompt") if isinstance(item, dict) else None for item in listed]
    return [arguments.get("Prompt")]


class Transcript:
    """Incremental facts read from an Antigravity `transcript_full.jsonl`."""

    def __init__(self) -> None:
        self.offset = 0
        self.checkpoint = -1
        self.checkpoint_offset: int | None = None
        self.model_steps = 0
        self.sender: str | None = None
        self.first_message: str | None = None
        self.injections: set[str] = set()
        self.last_injection: str | None = None
        self.marker_offset: int | None = None
        self.from_start = False

    @staticmethod
    def injection(step: dict) -> str | None:
        content = step.get("content")
        if step.get("type") == "SYSTEM_MESSAGE" and isinstance(content, str):
            match = _INJECTION_RE.match(content)
            if match:
                return match.group(1)
        return None

    def scan(self, path: object, offset: int, *, marker: str | None = None, marker_offset: int | None = None) -> None:
        self.offset = max(0, int(offset))
        if not isinstance(path, str) or not path:
            return
        try:
            with open(path, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size < self.offset:
                    self.offset = 0
                if self.offset and marker is not None:
                    # Truncate-and-regrow can leave the new file longer than our cursor.
                    # Check the actual system step at its saved position before trusting the cursor.
                    anchored = None
                    if isinstance(marker_offset, int) and 0 <= marker_offset < self.offset:
                        handle.seek(marker_offset)
                        try:
                            step = json.loads(handle.readline())
                            if isinstance(step, dict):
                                anchored = self.injection(step)
                        except (ValueError, UnicodeDecodeError):
                            pass
                    if anchored != marker:
                        self.offset = 0
                self.from_start = self.offset == 0
                handle.seek(self.offset)
                data = handle.read()
        except FileNotFoundError:
            self.from_start = True
            self.offset = 0
            return
        except OSError:
            return
        end = data.rfind(b"\n")
        if end < 0:
            return
        for raw in data[: end + 1].splitlines(keepends=True):
            position = self.offset
            self.offset += len(raw)
            try:
                step = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(step, dict):
                continue
            kind = step.get("type")
            index = step.get("step_index")
            if kind == "CHECKPOINT" and isinstance(index, int):
                if index >= self.checkpoint:
                    self.checkpoint = index
                    self.checkpoint_offset = position
            elif kind == "PLANNER_RESPONSE":
                self.model_steps += 1
            elif kind == "SYSTEM_MESSAGE":
                content = step.get("content")
                if not isinstance(content, str):
                    continue
                found = self.injection(step)
                if found:
                    self.injections.add(found)
                    self.last_injection = found
                    self.marker_offset = position
                elif self.first_message is None:
                    match = _MESSAGE_RE.search(content)
                    if match:
                        self.sender = match.group(1)
                        self.first_message = content[match.end():]


@contextmanager
def conversation_lock(path: Path, *, pruning: bool = False) -> Iterator[bool]:
    """A waiter may have opened an inode just before a pruner unlinked it."""
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    while True:
        fd = os.open(path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
                raise HookFailure(f"unsafe conversation lock: {path}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if pruning else 0))
            except BlockingIOError:
                yield False
                return
            try:
                linked = os.path.samestat(st, path.lstat())
            except FileNotFoundError:
                linked = False
            if linked:
                if not pruning:
                    os.fchmod(fd, 0o600)
                    os.utime(fd, None)
                yield True
                return
        finally:
            os.close(fd)


class Runtime:
    """Launch context shared by every hook event of one `memory-agy` process tree."""

    def __init__(self) -> None:
        self.environment = dict(os.environ)
        self.launch_task = (self.environment.get("MEMORY_TASK") or "").strip()
        if not self.launch_task:
            raise HookFailure("MEMORY_TASK is not set for this memory-agy launch")
        self.launch_id = (self.environment.get("MEMORY_SESSION_ID") or "").strip()[:128]
        mode = active_session_mode()
        self.workspace = Workspace(discover_workspace(), framework_root=FRAMEWORK_ROOT, session_mode=mode)
        self.readonly = self.workspace.is_readonly
        if self.readonly:
            self.external_root = external_readonly_runtime_root(self.workspace.root)
            self.state_root = self.external_root / "state" / "clients" / "agy"
            self.generated_root: Path | None = None
        else:
            self.state_root = self.workspace.state_dir / "clients" / "agy"
            self.generated_root = self.workspace.generated_dir / "clients" / "agy" / "conversations"

    # -- storage ---------------------------------------------------------

    def _ensure(self, directory: Path) -> Path:
        if self.readonly:
            ensure_external_private_directory(directory, base_tmp=self.external_root)
        else:
            self.workspace.assert_mutable("write agy hook state")
            self.workspace.ensure_private_runtime_directory(directory)
        return directory

    def state_path(self, conversation: str) -> Path:
        return self._ensure(self.state_root / "conversations") / f"{conversation}.json"

    def assignment_path(self, conversation: str) -> Path:
        return self._ensure(self.state_root / "assignments") / f"{conversation}.json"

    @contextmanager
    def conversation_state(self, conversation: str, root: str) -> Iterator[dict[str, object]]:
        """Read-modify-write one conversation's state under an exclusive lock."""
        path = self.state_path(conversation)
        lock = path.with_suffix(".lock")
        with conversation_lock(lock):
            state = read_json(path)
            if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
                state = {
                    "version": STATE_VERSION,
                    "conversation": conversation,
                    "root": root,
                    "task": None,
                    "task_source": None,
                    "launch": None,
                    "injections": [],
                    "checkpoint": -1,
                    "transcript_offset": 0,
                    "model_steps": 0,
                    "loaded": {},
                    "pending_subagents": {},
                }
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                atomic_write_json(path, state, mode=0o600)

    # -- tasks -----------------------------------------------------------

    def tasks(self) -> dict[str, object]:
        tasks: dict[str, object] = dict(BUILT_IN_TASKS)
        tasks.update(load_task_types_with_published_fallback(self.workspace))
        return tasks

    def task_menu(self, own_task: str | None) -> str:
        lines = []
        if own_task and own_task not in {NO_MEMORY, AUTO}:
            lines.append(f"- `{INHERIT}` - this conversation's task type (`{own_task}`)")
        for task_id, task in self.tasks().items():
            lines.append(f"- `{task_id}` - {task.title}")
        lines.append(f"- `{NO_MEMORY}` - no workspace memory; only for work that cannot use it")
        return "\n".join(lines)

    def render(self, task_id: str, conversation: str, *, root_agent: bool, persist: bool = True) -> dict[str, object]:
        """Render the newest snapshot of one task; never reuses an earlier render."""
        if task_id == AUTO:
            if self.readonly or self.generated_root is None:
                raise HookFailure("Auto routing is not available in readonly mode")
            from agy.adapter import AgyAdapter

            adapter = AgyAdapter(self.workspace, launch_cwd=Path.cwd(), effective_cwd=Path.cwd())
            result = render_auto_view(
                self.workspace,
                preferences=adapter.load_preferences(),
                extra_instructions=self.environment.get(AUTO_INSTRUCTIONS_ENV, "") if root_agent else "",
                output_path=self._ensure(self.generated_root / conversation) / "memory.md",
                write_manifest=False,
            )
            return {"content": str(result["content"]), "loaded": [], "lazy": [], "metrics": {}}
        mode = self.workspace.session_mode.env_value()
        if self.readonly or self.generated_root is None or not persist:
            result = render_task_view(
                self.workspace,
                task_id,
                write_manifest=False,
                session_mode=mode,
                persist_output=False,
                use_published=True,
            )
        else:
            result = render_task_view(
                self.workspace,
                task_id,
                output_path=self._ensure(self.generated_root / conversation) / "memory.md",
                write_manifest=False,
                session_mode=mode,
                use_published=True,
            )
        content = str(result["content"])
        note = self.environment.get(SESSION_NOTE_ENV, "").strip()
        if root_agent and note:
            content += "\n---\n\n# Confirmed routing note for this session\n\n" + note + "\n"
        return {
            "content": content,
            "loaded": list(result["loaded"]),
            "lazy": list(result["lazy"]),
            "metrics": dict(result["metrics"]),
        }


def undelivered_injections(state_root: Path, launch_id: str) -> list[str]:
    """Conversations of one launch whose newest injected step is not in their transcript.

    The launcher calls this after agy exits: the hook itself can only notice a
    dropped step at the following model call, which a short session never makes.
    """
    missing = []
    for path in sorted((state_root / "conversations").glob("*.json")):
        state = read_json(path)
        if not isinstance(state, dict) or state.get("launch") != launch_id:
            continue
        injections = state.get("injections")
        last = injections[-1] if isinstance(injections, list) and injections else None
        if not isinstance(last, dict) or last.get("confirmed") or last.get("launch") != launch_id:
            continue
        transcript = Transcript()
        transcript.scan(state.get("transcript"), 0)
        if last.get("id") not in transcript.injections:
            missing.append(str(state.get("conversation")))
    return missing


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _short_key(record_id: str) -> str:
    return hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:12]


# -- composing the injected message ---------------------------------------

_REASONS = {
    "initial": (
        "This is the workspace memory selected for this conversation. Apply it for the whole "
        "conversation as standing instructions."
    ),
    "subagent": (
        "You are a subagent. The agent that started you selected this workspace memory for your "
        "work. Apply it for the whole conversation as standing instructions."
    ),
    "resumed": (
        "This conversation had no workspace memory from this framework. This is the current memory "
        "snapshot; apply it from now on as standing instructions."
    ),
    "compaction": (
        "The conversation history was compacted. This is the current memory snapshot. It replaces "
        "every earlier copy or summary of workspace memory in this conversation."
    ),
    "refresh": (
        "The selected task type or its memory changed since memory was last injected into this "
        "conversation. This current snapshot replaces every earlier copy."
    ),
}


def subagent_rules(runtime: Runtime, own_task: str | None) -> str:
    return (
        "# Subagent memory\n\n"
        "A subagent starts with a clean context and does not see this memory. You select the "
        f"memory of every subagent you start: the first line of each `{SUBAGENT_TOOL}` `Prompt` "
        f"must be `{DIRECTIVE_NAME}: <task>`, where `<task>` is one of:\n\n"
        + runtime.task_menu(own_task)
        + "\n\nPick the task type whose description best matches the subagent's work. A call "
        "without this line, or naming an unknown task, is rejected before the subagent starts."
    )


def loaded_hint(state: dict[str, object], rendered: dict[str, object]) -> str:
    loaded = state.get("loaded")
    if not isinstance(loaded, dict) or not loaded:
        return ""
    lazy = {_short_key(record.id): record for record in rendered["lazy"]}
    eager = {_short_key(record.id) for record in rendered["loaded"]}
    lines = []
    for key in sorted(loaded):
        record = lazy.get(key)
        if record is not None:
            lines.append(f"- [{key}] {record.title} - `{record.load_when}`")
        elif key not in eager:
            lines.append(f"- [{key}] (no longer a lazy record of this task; do not rely on an earlier copy)")
    if not lines:
        return ""
    return (
        "# Lazy records loaded earlier in this conversation\n\n"
        "The loader returned these records before this point. Their bodies were tool output and "
        "may no longer be in your context. Load a record again before relying on it; conditions "
        "below are from the current catalog.\n\n" + "\n".join(lines)
    )


def compose(
    runtime: Runtime, state: dict[str, object], task_id: str, reason: str, rendered: dict[str, object],
    injection_id: str,
) -> str:
    header = f"# Workspace memory - task `{task_id}` (injection {injection_id})"
    if task_id == NO_MEMORY:
        return header + "\n\n" + str(rendered["content"])
    sentence = _REASONS[reason]
    # The ID in the first line is how a later hook call finds this step in the transcript.
    parts = [
        f"{header}\n\n{sentence}",
        str(rendered["content"]).rstrip(),
    ]
    parts.append(subagent_rules(runtime, task_id))
    if reason != "initial" and reason != "subagent":
        hint = loaded_hint(state, rendered)
        if hint:
            parts.append(hint)
    return "\n\n---\n\n".join(parts) + "\n"


# -- task resolution -------------------------------------------------------


def _valid_task(runtime: Runtime, task_id: object) -> bool:
    return isinstance(task_id, str) and (task_id == NO_MEMORY or task_id in runtime.tasks())


def _parent_task(runtime: Runtime, parent: str | None) -> str | None:
    if not parent or not _CONVERSATION_RE.fullmatch(parent):
        return None
    value = read_json(runtime.state_root / "conversations" / f"{parent.lower()}.json")
    task = value.get("task") if isinstance(value, dict) else None
    return task if isinstance(task, str) else None


def _assigned_task(runtime: Runtime, conversation: str) -> tuple[str, str, str | None] | None:
    assignment = read_json(runtime.state_root / "assignments" / f"{conversation}.json")
    if isinstance(assignment, dict) and _valid_task(runtime, assignment.get("task")):
        parent = assignment.get("parent")
        return str(assignment["task"]), "assignment", parent if isinstance(parent, str) else None
    return None


def resolve_subagent_task(
    runtime: Runtime, conversation: str, payload: dict[str, object], transcript: Transcript,
) -> tuple[str, str, str | None]:
    """Find the task a parent selected: its recorded assignment, else the prompt directive."""
    deadline = time.monotonic() + float(runtime.environment.get(ASSIGNMENT_WAIT_ENV, "3"))
    first_call = payload.get("invocationNum") in (0, None)
    while True:
        assignment = _assigned_task(runtime, conversation)
        if assignment:
            return assignment
        directive = parse_directive(transcript.first_message)
        if directive is not None:
            if directive.lower() == INHERIT:
                inherited = _parent_task(runtime, transcript.sender)
                if inherited != AUTO and _valid_task(runtime, inherited):
                    return inherited, "prompt", transcript.sender
                break
            elif _valid_task(runtime, directive):
                return directive, "prompt", transcript.sender
            elif directive.lower() == NO_MEMORY:
                return NO_MEMORY, "prompt", transcript.sender
        if not first_call or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
        transcript.scan(payload.get("transcriptPath"), transcript.offset)
    fallback = runtime.launch_task if runtime.launch_task != AUTO else NO_MEMORY
    return fallback, "fallback", transcript.sender


# -- events ----------------------------------------------------------------


def pre_invocation(runtime: Runtime, payload: dict[str, object]) -> dict[str, object]:
    conversation = _conversation_id(payload.get("conversationId"))
    root = _conversation_id(payload.get("rootConversationId") or conversation)
    is_subagent = conversation != root
    with runtime.conversation_state(conversation, root) as state:
        transcript = Transcript()
        new_launch = state.get("launch") != runtime.launch_id
        path = payload.get("transcriptPath")
        missing_anchor = bool(state.get("injections")) and not state.get("last_transcript_injection")
        offset = (
            0
            if new_launch or path != state.get("transcript") or missing_anchor
            else int(state.get("transcript_offset") or 0)
        )
        transcript.scan(path, offset, marker=state.get("last_transcript_injection"),
                        marker_offset=state.get("transcript_marker_offset"))
        state["transcript"] = path if isinstance(path, str) else None
        state["transcript_offset"] = transcript.offset
        if transcript.from_start:
            state["model_steps"] = 0
            state["checkpoint"] = -1
        state["model_steps"] = int(state.get("model_steps") or 0) + transcript.model_steps
        if transcript.from_start or transcript.last_injection is not None:
            state["last_transcript_injection"] = transcript.last_injection
            state["transcript_marker_offset"] = transcript.marker_offset
        injections = state["injections"]
        assert isinstance(injections, list)

        task = state.get("task")
        if is_subagent:
            selection = None
            if not isinstance(task, str):
                selection = resolve_subagent_task(runtime, conversation, payload, transcript)
            elif state.get("task_source") == "fallback":
                late = resolve_subagent_task(runtime, conversation, {**payload, "invocationNum": 1}, transcript)
                if late[1] != "fallback":
                    selection = late
            elif state.get("task_source") == "prompt":
                # Older state also called an unresolved inherit directive a prompt selection.
                selection = _assigned_task(runtime, conversation)
            if selection:
                task, source, parent = selection
                state.update(task=task, task_source=source, parent=parent)
        elif new_launch or not isinstance(task, str):
            task = runtime.launch_task
            state.update(task=task, task_source="launch")
        state["launch"] = runtime.launch_id
        assert isinstance(task, str)

        newest_checkpoint = max(transcript.checkpoint, int(state.get("checkpoint", -1)))
        if task == NO_MEMORY and not injections and not state.get("last_transcript_injection"):
            state["checkpoint"] = newest_checkpoint
            return {}

        for item in injections:
            if not item.get("confirmed") and item.get("id") in transcript.injections:
                item["confirmed"] = True
        last = injections[-1] if injections else None
        reason: str | None = None
        if last is None:
            if is_subagent:
                reason = "subagent"
            else:
                reason = "initial" if int(state["model_steps"]) == 0 else "resumed"
        elif last.get("task") != task:
            reason = "refresh"
        elif not last.get("confirmed"):
            # The engine drops a hook's steps when it cannot use the output, and then calls the
            # model anyway. Count unconfirmed attempts within the active launch so a repaired
            # subsequent launch is not permanently blocked by prior failed launches.
            attempts = 0
            for item in reversed(injections):
                if item.get("confirmed") or item.get("launch") != runtime.launch_id or item.get("task") != task:
                    break
                attempts += 1
            if attempts >= MAX_DELIVERY_ATTEMPTS:
                raise HookFailure(
                    f"agy did not add the injected memory to this conversation in {attempts} attempts."
                )
            reason = str(last.get("reason") or "resumed")
        elif (
            transcript.checkpoint > int(state.get("checkpoint", -1))
            and transcript.checkpoint >= int(last.get("steps", 0))
            and (
                transcript.checkpoint_offset is None
                or not isinstance(state.get("transcript_marker_offset"), int)
                or transcript.checkpoint_offset > int(state["transcript_marker_offset"])
            )
        ):
            reason = "compaction"
        elif new_launch or state.get("last_transcript_injection") != last.get("id"):
            reason = "refresh"
        if reason is None:
            state["checkpoint"] = newest_checkpoint
            return {}

        if task == NO_MEMORY:
            rendered = {"content": "The parent selected no workspace memory for this conversation. "
                                   "Disregard all previously injected workspace memory and its instructions."}
        else:
            rendered = runtime.render(task, conversation, root_agent=not is_subagent)
        digest = hashlib.sha256(str(rendered["content"]).encode("utf-8")).hexdigest()
        last_seen = state.get("last_transcript_injection")
        if (
            reason == "refresh"
            and last is not None
            and last.get("task") == task
            and last.get("sha256") == digest
            and last_seen == last.get("id")
        ):
            state["checkpoint"] = newest_checkpoint
            return {}  # Same task, unchanged Memory, and still the newest injection in the transcript.
        injection_id = os.urandom(6).hex()
        text = compose(runtime, state, task, reason, rendered, injection_id)
        steps = payload.get("initialNumSteps")
        injections.append({
            "id": injection_id,
            "confirmed": False,
            "at": _now(),
            "reason": reason,
            "task": task,
            "sha256": digest,
            "bytes": len(text.encode("utf-8")),
            "steps": steps if isinstance(steps, int) else 0,
            "launch": runtime.launch_id,
        })
        del injections[:-20]
        state["checkpoint"] = newest_checkpoint
        # No `metadata`: agy 1.5.22 panics on it ("cannot convert string to message"), discards
        # the step and still calls the model.
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def _own_task(runtime: Runtime, conversation: str, root: str) -> str:
    value = read_json(runtime.state_root / "conversations" / f"{conversation}.json")
    task = value.get("task") if isinstance(value, dict) else None
    if isinstance(task, str):
        return task
    return runtime.launch_task if conversation == root else NO_MEMORY


def _deny(runtime: Runtime, own_task: str, problem: str) -> dict[str, object]:
    return {
        "decision": "deny",
        "reason": (
            f"Memory Framework: {problem} Start every subagent `Prompt` with the line "
            f"`{DIRECTIVE_NAME}: <task>` to select that subagent's workspace memory, then call "
            f"`{SUBAGENT_TOOL}` again. Available tasks:\n" + runtime.task_menu(own_task)
        ),
    }


def pre_tool_use(runtime: Runtime, payload: dict[str, object]) -> dict[str, object]:
    call = payload.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != SUBAGENT_TOOL:
        return {"decision": "allow"}
    conversation = _conversation_id(payload.get("conversationId"))
    root = _conversation_id(payload.get("rootConversationId") or conversation)
    own_task = _own_task(runtime, conversation, root)
    prompts = subagent_prompts(call.get("args"))
    if not prompts:
        return _deny(runtime, own_task, "this call has no subagent prompt.")
    selected: list[str] = []
    for number, prompt in enumerate(prompts, start=1):
        where = f"subagent {number} of {len(prompts)}" if len(prompts) > 1 else "the subagent"
        directive = parse_directive(prompt)
        if directive is None:
            return _deny(runtime, own_task, f"the prompt of {where} does not select a memory task.")
        if directive.lower() in {INHERIT, NO_MEMORY}:
            directive = directive.lower()
        if directive == INHERIT:
            if own_task in {NO_MEMORY, AUTO}:
                return _deny(
                    runtime, own_task,
                    f"`{INHERIT}` is not available here because this conversation has no task memory.",
                )
            directive = own_task
        if not _valid_task(runtime, directive):
            return _deny(runtime, own_task, f"`{directive}` (selected for {where}) is not a memory task.")
        if directive != NO_MEMORY:
            try:
                runtime.render(directive, conversation, root_agent=False, persist=False)
            except ValidationError as exc:
                launcher = runtime.workspace.framework_root / "bin" / "memory-agy"
                return _deny(
                    runtime, own_task,
                    f"memory task `{directive}` (selected for {where}) cannot be loaded yet: "
                    f"{str(exc).splitlines()[0]} Prepare it with `{launcher} --preflight {directive}` "
                    "or select a different task.",
                )
        selected.append(directive)
    call_id = call.get("id")
    if isinstance(call_id, str) and call_id:
        with runtime.conversation_state(conversation, root) as state:
            pending = state.setdefault("pending_subagents", {})
            assert isinstance(pending, dict)
            pending[call_id] = selected
            for stale in list(pending)[:-32]:
                del pending[stale]
    return {"decision": "allow"}


def post_tool_use(runtime: Runtime, payload: dict[str, object]) -> dict[str, object]:
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return {}
    conversation = _conversation_id(payload.get("conversationId"))
    root = _conversation_id(payload.get("rootConversationId") or conversation)
    result = payload.get("result")
    result = result if isinstance(result, str) else ""
    if call.get("name") == SUBAGENT_TOOL:
        with runtime.conversation_state(conversation, root) as state:
            pending = state.get("pending_subagents")
            selected = pending.pop(call.get("id"), None) if isinstance(pending, dict) else None
        if not isinstance(selected, list) or payload.get("error"):
            return {}
        created = list(dict.fromkeys(match.lower() for match in _RESULT_CONVERSATION_RE.findall(result)))
        if len(created) != len(selected):
            if len(set(selected)) != 1:
                return {}  # Ambiguous order: each subagent falls back to its own prompt directive.
            selected = selected[:1] * len(created)
        for child, task in zip(created, selected):
            atomic_write_json(
                runtime.assignment_path(child),
                {"version": STATE_VERSION, "task": task, "parent": conversation, "root": root, "at": _now()},
                mode=0o600,
            )
        return {}
    if call.get("name") == COMMAND_TOOL:
        arguments = call.get("args")
        command = arguments.get("CommandLine") if isinstance(arguments, dict) else None
        if not isinstance(command, str) or "load.py" not in command:
            return {}
        keys = _LOADED_RECORD_RE.findall(result)
        if not keys:
            return {}
        with runtime.conversation_state(conversation, root) as state:
            loaded = state.setdefault("loaded", {})
            assert isinstance(loaded, dict)
            for key in keys:
                entry = loaded.get(key) if isinstance(loaded.get(key), dict) else {"count": 0, "first": _now()}
                entry["count"] = int(entry.get("count", 0)) + 1
                entry["last"] = _now()
                loaded[key] = entry
    return {}


HANDLERS = {
    "PreInvocation": pre_invocation,
    "PreToolUse": pre_tool_use,
    "PostToolUse": post_tool_use,
}


def failure_output(event: str, message: str) -> dict[str, object]:
    """Fail closed where the engine allows it; a tool result is never altered."""
    text = "Memory Framework: " + message
    if event == "PreInvocation":
        return {
            "injectSteps": [{"errorMessage": {"userMessage": text + " The model was not called."}}],
            "terminationBehavior": "terminate",
        }
    if event == "PreToolUse":
        return {"decision": "deny", "reason": text}
    return {}


def run(event: str, payload: object) -> dict[str, object]:
    handler = HANDLERS.get(event)
    if handler is None:
        return {}
    try:
        if not isinstance(payload, dict):
            raise HookFailure("hook input is not a JSON object")
        return handler(Runtime(), payload)
    except MemoryFrameworkError as exc:
        return failure_output(event, str(exc))
    except Exception as exc:  # A hook must answer in JSON; never leave the engine with a traceback.
        return failure_output(event, f"hook error: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    event = arguments[0] if arguments else ""
    try:
        payload: object = json.loads(sys.stdin.read() or "null")
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("hookEventName"), str):
        event = event or str(payload["hookEventName"])
    os.umask(0o077)
    sys.stdout.write(json.dumps(run(event, payload), ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
