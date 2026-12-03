#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True


FRAMEWORK_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(FRAMEWORK_ROOT / "lib"))
sys.path.insert(0, str(FRAMEWORK_ROOT / "clients"))

from base import (  # noqa: E402
    NATIVE_AGY_MODES,
    load_handoff,
    prepare_session_workspace,
    reject_misplaced_memory_flags,
    validate_session_mode_flags,
)
from agy.adapter import AgyAdapter, HookPlugin, default_executable  # noqa: E402
from agy.snapshot import export_snapshot  # noqa: E402
from agy.terminal import LaunchCancelled, terminal_streams  # noqa: E402
from memory_framework.errors import MemoryFrameworkError, ValidationError  # noqa: E402
from memory_framework.modes import SessionMode, parse_session_mode  # noqa: E402


UTILITY_COMMANDS = {
    "agent", "agents", "changelog", "conversations", "help", "install", "mcp",
    "mic-serve", "models", "plugin", "plugins", "remote-control", "update",
}
VALUE_OPTIONS = {
    "--add-dir", "--agent", "--conversation", "--effort", "--input-format",
    "--json-schema", "--log-file", "--mode", "--model", "--new-project",
    "--output-format", "--print", "-p", "--print-timeout", "--project",
    "--prompt", "--prompt-interactive", "-i", "--resume", "-r",
}
PROMPT_OPTIONS = {"--print", "-p", "--prompt", "--prompt-interactive", "-i"}


def native_options(arguments):
    index = 0
    while index < len(arguments):
        item = arguments[index]
        if item == "--":
            return
        if item.startswith("-"):
            name, equal, value = item.partition("=")
            if not equal and name in VALUE_OPTIONS:
                index += 1
                if index >= len(arguments):
                    raise ValidationError(f"{name} requires a value")
                value = arguments[index]
            yield name, value
        index += 1


@dataclass(frozen=True)
class MemoryArguments:
    remaining: list[str]
    raw: bool = False
    auto: bool = False
    task: str | None = None
    list_tasks: bool = False
    snapshot: tuple[str, str] | None = None
    include_local: bool = False
    preflight: str | None = None
    install_plugin: bool = False
    session_mode: SessionMode | None = None


def _parse_memory_arguments(argv: list[str]) -> MemoryArguments:
    remaining: list[str] = []
    raw = auto = list_tasks = include_local = install_plugin = False
    task: str | None = None
    preflight: str | None = None
    snapshot: tuple[str, str] | None = None
    session_mode: SessionMode | None = None
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            remaining.extend(argv[index:])
            break
        if argument == "--accept-limitations":
            # Accepted for scripts written for the custom-agent adapter, which
            # required it. The hook adapter has no startup confirmation.
            pass
        elif argument == "--raw":
            raw = True
            if session_mode is None and not any((auto, task, list_tasks, snapshot, include_local, preflight, install_plugin)):
                remaining.extend(argv[index + 1 :])
                break
        elif argument == "--install-plugin":
            install_plugin = True
        elif argument == "--preflight" or argument.startswith("--preflight="):
            if argument == "--preflight":
                index += 1
                if index >= len(argv):
                    raise ValidationError("--preflight requires a task ID")
                preflight = argv[index]
            else:
                preflight = argument.split("=", 1)[1]
            if not preflight:
                raise ValidationError("--preflight requires a task ID")
        elif argument == "--auto":
            auto = True
        elif argument == "--list":
            list_tasks = True
        elif argument == "--include-local":
            include_local = True
        elif argument in {"--mode", "--memory-mode"} or argument.startswith(("--mode=", "--memory-mode=")):
            is_explicit_mem_flag = argument == "--memory-mode" or argument.startswith("--memory-mode=")
            if "=" in argument:
                raw_mode = argument.split("=", 1)[1]
                next_idx = index
                consumed = [argument]
            else:
                if index + 1 >= len(argv):
                    raise ValidationError(f"{argument} requires a value")
                raw_mode = argv[index + 1]
                next_idx = index + 1
                consumed = [argument, raw_mode]
            if not is_explicit_mem_flag and raw_mode in NATIVE_AGY_MODES:
                remaining.extend(consumed)
                index = next_idx + 1
                continue
            if session_mode is not None:
                raise ValidationError("duplicate --mode/--memory-mode option")
            session_mode = parse_session_mode(raw_mode, explicit=True)
            index = next_idx
        elif argument == "--task" or argument.startswith("--task="):
            if argument == "--task":
                index += 1
                if index >= len(argv):
                    raise ValidationError("--task requires a task ID")
                task = argv[index]
            else:
                task = argument.split("=", 1)[1]
            if not task:
                raise ValidationError("--task requires a task ID")
        elif argument == "--snapshot":
            if index + 2 >= len(argv):
                raise ValidationError("--snapshot requires TASK and OUTPUT_DIR")
            snapshot = (argv[index + 1], argv[index + 2])
            index += 2
        else:
            remaining.extend(argv[index:])
            break
        index += 1
    modes = sum(bool(item) for item in (raw, auto, task, list_tasks, snapshot, preflight, install_plugin))
    if modes > 1:
        raise ValidationError(
            "choose only one of --raw, --auto, --task, --list, --snapshot, --preflight, "
            "or --install-plugin"
        )
    if include_local and snapshot is None:
        raise ValidationError("--include-local is valid only with --snapshot")
    return MemoryArguments(
        remaining=remaining,
        raw=raw,
        auto=auto,
        task=task,
        list_tasks=list_tasks,
        snapshot=snapshot,
        include_local=include_local,
        preflight=preflight,
        install_plugin=install_plugin,
        session_mode=session_mode,
    )


def _command_index(arguments: list[str]) -> int | None:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            return index + 1 if index + 1 < len(arguments) else None
        if argument in VALUE_OPTIONS:
            index += 2
            continue
        if argument.startswith("-"):
            index += 1
            continue
        return index
    return None


def _is_utility(arguments: list[str]) -> bool:
    if arguments and arguments[0] in UTILITY_COMMANDS:
        return True
    return any(name in {"-h", "--help", "--version"} for name, _ in native_options(arguments))


def _unsupported_memory_operation(arguments: list[str]) -> str | None:
    if arguments and arguments[0] in UTILITY_COMMANDS:
        return arguments[0] + " is a utility; invoke it without --task/--auto"
    return None


def _is_continuation(arguments: list[str]) -> bool:
    return any(name in {"-c", "--continue", "--conversation", "-r", "--resume"} for name, _ in native_options(arguments))


def _extract_new_request(arguments: list[str]) -> str | None:
    return next((value for name, value in native_options(arguments) if name in PROMPT_OPTIONS), None)


def _new_task_arguments(arguments: list[str], request: str) -> list[str]:
    if _extract_new_request(arguments) is not None:
        return list(arguments)
    return [*arguments, "--prompt-interactive", request] if request else list(arguments)


def _exec_passthrough(arguments: list[str]) -> None:
    executable = default_executable()
    command = [executable, *arguments]
    environment = os.environ.copy()
    environment["MEMORY_AGY_ACTIVE"] = "1"
    for name in (
        "MEMORY_AGY_HOOKS",
        "MEMORY_AGY_AUTO_INSTRUCTIONS",
        "MEMORY_AGY_SESSION_NOTE",
        "MEMORY_SESSION_ID",
        "MEMORY_TASK",
        "MEMORY_FRAMEWORK_HANDOFF",
    ):
        environment.pop(name, None)
    try:
        if os.sep not in executable:
            os.execvpe(executable, command, environment)
        os.execve(executable, command, environment)
    except OSError as exc:
        raise MemoryFrameworkError(
            f"cannot launch Antigravity executable {executable!r}: {exc}"
        ) from exc


def _list(adapter: AgyAdapter) -> None:
    for task_id, task in adapter.available_tasks().items():
        marker = "built-in" if task.built_in else "standard"
        print(f"{task_id}\t{marker}\t{task.title}")


def _interactive_choice(adapter: AgyAdapter) -> tuple[str, str]:
    tasks = list(adapter.available_tasks().items())
    try:
        with terminal_streams() as (input_stream, output_stream):
            print("Which memories should agy use?", file=output_stream)
            for index, (task_id, _) in enumerate(tasks, start=1):
                print(f"  {index}. {adapter.task_label(task_id)}", file=output_stream)
            print(
                f"  {len(tasks) + 1}. {adapter.task_label('auto')}",
                file=output_stream,
            )
            output_stream.write("Task: ")
            output_stream.flush()
            choice = input_stream.readline().strip()
            if not choice:
                raise LaunchCancelled("No task selected. Launch cancelled.")
    except OSError as exc:
        raise ValidationError(
            "Could not open an interactive terminal to select a memory task.\n"
            "Run agy in a terminal, or select a task explicitly:\n"
            "  agy --task all-lazy"
        ) from exc
    if choice == "auto":
        return "auto", ""
    if choice.isdigit():
        number = int(choice)
        if number == len(tasks) + 1:
            return "auto", ""
        if 1 <= number <= len(tasks):
            return "task", tasks[number - 1][0]
    if choice in dict(tasks):
        return "task", choice
    raise ValidationError(f"unknown selection: {choice}")


def _run_session(adapter: AgyAdapter, task_id: str, arguments: list[str], **options) -> None:
    status = adapter.run_session(task_id, arguments, **options)
    if status != 0:
        raise MemoryFrameworkError(f"Antigravity exited with status {status}")


def _run_selected_task(
    adapter: AgyAdapter, task_id: str, arguments: list[str]
) -> None:
    if task_id not in adapter.available_tasks():
        raise ValidationError(f"unknown Memory task: {task_id}")
    unsupported = _unsupported_memory_operation(arguments)
    if unsupported is not None:
        raise ValidationError(
            f"cannot verify task-memory injection for {unsupported}; "
            "use --raw only for an explicit memory bypass"
        )
    adapter.announce_launch(task_id, continuation=_is_continuation(arguments))
    adapter.ensure_plugin()
    adapter.ensure_task_annotations(task_id)
    adapter.verify_task_renders(task_id)
    if not adapter.session_mode.is_readonly and task_id in adapter.available_routing_tasks():
        adapter.remember_selection(task_id, directory_hint=str(adapter.effective_cwd))
    _run_session(adapter, task_id, arguments)


def _run_auto(adapter: AgyAdapter, arguments: list[str]) -> None:
    continuation = _is_continuation(arguments)
    if any(name == "--input-format" and value == "stream-json" for name, value in native_options(arguments)):
        raise ValidationError("Auto handoff does not support stream-json input; select --task instead")
    adapter.announce_launch("auto", continuation=continuation)
    adapter.ensure_plugin()
    handoff_dir = adapter.workspace.state_dir / "handoffs"
    adapter.workspace.ensure_private_runtime_directory(handoff_dir)
    handoff = handoff_dir / f"{uuid.uuid4().hex}.json"
    nonce = uuid.uuid4().hex
    resume_contract = None
    if continuation:
        resume_contract = json.dumps(
            {
                "version": 1,
                "path": str(handoff),
                "nonce": nonce,
                "kind": "continue",
                "ephemeral": True,
            },
            separators=(",", ":"),
        )
    status = adapter.run_session(
        "auto",
        arguments,
        auto_instructions=adapter.auto_instructions(handoff, nonce=nonce, continuation=continuation),
        handoff_contract=resume_contract,
    )
    if status != 0:
        raise MemoryFrameworkError(f"routing Antigravity exited with status {status}")
    if not os.path.lexists(handoff):
        return
    try:
        if continuation:
            raise ValidationError(
                "Antigravity Auto continuation cannot create a task handoff"
            )
        data = load_handoff(
            handoff,
            expected_nonce=nonce,
            expected_kind="new",
            expected_request=_extract_new_request(arguments),
        )
    finally:
        handoff.unlink(missing_ok=True)
    task_id = str(data["task"])
    if task_id not in adapter.available_routing_tasks():
        raise ValidationError(
            f"Auto handoff must select a standard task, not a built-in or unknown task: {task_id}"
        )
    adapter.announce_launch(task_id, continuation=False)
    adapter.remember_selection(
        task_id,
        directory_hint=str(data.get("directory_hint") or adapter.effective_cwd),
        normalized_intent=str(data.get("normalized_intent") or "") or None,
        remember_similar=bool(data.get("remember", False)),
    )
    adapter.ensure_task_annotations(task_id)
    adapter.verify_task_renders(task_id)
    final_arguments = _new_task_arguments(arguments, str(data["request"]))
    _run_session(
        adapter, task_id, final_arguments,
        session_note=str(data.get("memory_preference") or ""),
    )


def _preflight(adapter: AgyAdapter, task_id: str) -> None:
    """Make one task loadable, e.g. before a subagent is given its Memory."""
    if task_id not in adapter.available_tasks():
        raise ValidationError(f"unknown Memory task: {task_id}")
    adapter.ensure_task_annotations(task_id)
    adapter.verify_task_renders(task_id)
    print(f"Memory task {task_id} is ready.")


def main(argv: list[str] | None = None) -> int:
    try:
        memory = _parse_memory_arguments(list(sys.argv[1:] if argv is None else argv))
        effective_mode = validate_session_mode_flags(
            explicit_mode=memory.session_mode,
            raw=memory.raw,
            auto=memory.auto,
            list_tasks=memory.list_tasks,
            snapshot=memory.snapshot,
        )
        if memory.raw or (
            not any((
                memory.auto, memory.task, memory.list_tasks, memory.snapshot,
                memory.preflight, memory.install_plugin,
            ))
            and (memory.session_mode is None or memory.session_mode.is_readonly)
            and _is_utility(memory.remaining)
        ):
            _exec_passthrough(memory.remaining)
            return 0

        if memory.install_plugin:
            # The plugin belongs to the agy installation, not to a memory bank.
            if memory.remaining:
                raise ValidationError(
                    f"unexpected arguments for --install-plugin: {' '.join(memory.remaining)}"
                )
            print(HookPlugin().ensure(force=True))
            return 0
        if memory.remaining and not memory.remaining[0].startswith("-") and memory.remaining[0] not in UTILITY_COMMANDS:
            memory.remaining[:1] = ["--prompt-interactive", memory.remaining[0]]
        reject_misplaced_memory_flags(
            memory.remaining,
            value_options=VALUE_OPTIONS,
            allow_native_agy_modes=True,
        )
        os.umask(0o077)
        workspace, resolved_mode, worktree_meta, main_ws_root = prepare_session_workspace(
            effective_mode,
            framework_root=FRAMEWORK_ROOT,
            list_tasks=memory.list_tasks,
            snapshot=memory.snapshot,
        )
        process_cwd = Path.cwd().resolve()
        adapter = AgyAdapter(
            workspace,
            launch_cwd=process_cwd,
            effective_cwd=process_cwd,
            session_mode=resolved_mode,
            worktree_meta=worktree_meta,
            main_workspace_root=main_ws_root,
        )
        adapter.validate_launch_arguments(memory.remaining)
        if memory.list_tasks:
            if memory.remaining:
                raise ValidationError(
                    f"unexpected arguments for --list: {' '.join(memory.remaining)}"
                )
            _list(adapter)
            return 0
        if memory.snapshot:
            if memory.remaining:
                raise ValidationError(
                    f"unexpected arguments for --snapshot: {' '.join(memory.remaining)}"
                )
            task_id, output = memory.snapshot
            print(
                export_snapshot(
                    workspace, task_id, output, include_local=memory.include_local
                )
            )
            return 0
        if not resolved_mode.is_readonly:
            workspace.assert_mutable("start a memory session")
        if memory.preflight:
            if memory.remaining:
                raise ValidationError(
                    f"unexpected arguments for --preflight: {' '.join(memory.remaining)}"
                )
            adapter.cleanup_registrations()
            _preflight(adapter, memory.preflight)
            return 0
        adapter.cleanup_registrations()
        adapter.prune_conversation_state()
        if memory.task:
            _run_selected_task(adapter, memory.task, memory.remaining)
            return 0
        unsupported = _unsupported_memory_operation(memory.remaining)
        if not memory.auto:
            mode, selection = _interactive_choice(adapter)
            if mode == "task":
                _run_selected_task(adapter, selection, memory.remaining)
                return 0
            if resolved_mode.is_readonly:
                raise ValidationError("--auto is not available in readonly mode; select --task TASK")
        if unsupported is not None:
            raise ValidationError(
                f"cannot verify Auto-memory injection for {unsupported}; "
                "use --raw only for an explicit memory bypass"
            )
        _run_auto(adapter, memory.remaining)
    except LaunchCancelled as exc:
        print(str(exc), file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        print("\nLaunch cancelled.", file=sys.stderr)
        return 130
    except MemoryFrameworkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
