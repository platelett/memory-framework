from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import time
from pathlib import Path

import pytest

from agy.adapter import PLUGIN_NAME, AgyAdapter, HookPlugin
from agy.cli import _is_continuation, _is_utility
from conftest import REPOSITORY, write_record, write_task
from memory_framework.errors import ValidationError


WRAPPER = REPOSITORY / "bin/memory-agy"


def fake_agy(tmp_path):
    """A stand-in agy: native plugin install, the classifier agent, and a session
    that fires the installed plugin's PreInvocation hook like the real engine."""
    executable = tmp_path / "fake-agy"
    log = tmp_path / "agy-calls.jsonl"
    executable.write_text('''#!/usr/bin/env python3
import json, os, re, shutil, subprocess, sys, uuid
from pathlib import Path
argv = sys.argv[1:]
entry = {"argv": argv, "cwd": os.getcwd(), "hooks": os.environ.get("MEMORY_AGY_HOOKS"),
         "task": os.environ.get("MEMORY_TASK"), "launch": os.environ.get("MEMORY_SESSION_ID")}
def record():
    with open(os.environ["FAKE_AGY_LOG"], "a") as f:
        f.write(json.dumps(entry) + "\\n")
plugins = Path(os.environ["MEMORY_AGY_PLUGIN_ROOT"])
if argv[:2] == ["plugin", "install"]:
    record()
    if os.environ.get("FAKE_PLUGIN_INSTALL_FAIL"):
        print("install refused", file=sys.stderr)
        raise SystemExit(3)
    source = Path(argv[2])
    target = plugins / json.loads((source / "plugin.json").read_text())["name"]
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    raise SystemExit(0)
if os.environ.get("FAKE_AGY_READ_STDIN"):
    entry["stdin"] = sys.stdin.read()
if "--agent" in argv:
    name = argv[argv.index("--agent") + 1]
    path = Path(os.environ["MEMORY_AGY_AGENT_ROOT"]) / name / "agent.md"
    if name.startswith("memory-"):
        entry.update(agent=str(path), body=path.read_text(), mode=path.stat().st_mode & 0o777)
if "# Annotation preflight classifier" in entry.get("body", ""):
    record()
    assert "# Automated task annotation preflight" in entry["body"]
    assert '"tools": []' in entry["body"]
    assert "WORKSPACE_SENTINEL" not in entry["body"]
    assert not os.environ.get("MEMORY_AGY_HOOKS")
    schema = json.loads(re.search(r"# Required output schema\\n```json\\n(.*?)\\n```", entry["body"], re.S)[1])
    def synthesize(value):
        if "enum" in value:
            return "not-always" if "not-always" in value["enum"] else "lazy"
        return {key: synthesize(item) for key, item in value.get("properties", {}).items()}
    output = synthesize(schema)
    if os.environ.get("FAKE_ANNOTATION_INVALID"):
        output = {}
    print(json.dumps({"status":"SUCCESS","response":json.dumps(output)}))
    raise SystemExit(int(os.environ.get("FAKE_ANNOTATION_EXIT", "0")))
# A session: before the first model call the engine runs PreInvocation hooks.
body = ""
shim = plugins / "memory-framework" / "hook.sh"
if shim.is_file() and not os.environ.get("FAKE_AGY_SKIP_HOOKS"):
    conversation = str(uuid.uuid4())
    for flag in ("--conversation", "--resume", "-r"):
        if flag in argv:
            conversation = argv[argv.index(flag) + 1]
    transcript = Path(os.environ["FAKE_AGY_HOME"]) / (conversation + ".jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.touch()
    payload = {"hookEventName": "PreInvocation", "conversationId": conversation,
               "rootConversationId": conversation, "transcriptPath": str(transcript),
               "invocationNum": 0, "initialNumSteps": 1, "cwd": os.getcwd()}
    done = subprocess.run(["sh", "./hook.sh", "PreInvocation"], cwd=shim.parent,
                          input=json.dumps(payload), text=True, capture_output=True)
    entry.update(conversation=conversation, hook_status=done.returncode, hook_stderr=done.stderr)
    output = json.loads(done.stdout or "{}")
    entry["termination"] = output.get("terminationBehavior", "")
    for step in output.get("injectSteps", []):
        if "systemMessage" in step:
            body += step["systemMessage"]["systemMessage"]
            if not os.environ.get("FAKE_AGY_DROP_STEPS"):
                with transcript.open("a") as f:
                    f.write(json.dumps({"step_index": 1, "type": "SYSTEM_MESSAGE", "content":
                        "The following system message was injected by a PreInvocation hook: "
                        + step["systemMessage"]["systemMessage"]}) + "\\n")
        if "errorMessage" in step:
            entry["hook_error"] = step["errorMessage"]["userMessage"]
entry["body"] = body
record()
path = re.search(r"HANDOFF_PATH=([^\\s]+)", body)
nonce = re.search(r"HANDOFF_NONCE=([0-9a-f]+)", body)
if path and nonce and os.environ.get("FAKE_HANDOFF_TASK"):
    value = {"version":2,"nonce":nonce[1],"mode":"task","kind":"new",
             "task":os.environ["FAKE_HANDOFF_TASK"],"request":os.environ["FAKE_REQUEST"]}
    p=Path(path[1]);p.write_text(json.dumps(value));p.chmod(0o600)
raise SystemExit(int(os.environ.get("FAKE_AGY_EXIT", "0")))
''')
    executable.chmod(0o700)
    return executable, log


def env_for(workspace, tmp_path):
    executable, log = fake_agy(tmp_path)
    env = dict(os.environ, MEMORY_WORKSPACE=str(workspace.root),
               MEMORY_AGY_BIN=str(executable), FAKE_AGY_LOG=str(log),
               FAKE_AGY_HOME=str(tmp_path / "agy-home"),
               MEMORY_AGY_AGENT_ROOT=str(tmp_path / "agents"),
               MEMORY_AGY_PLUGIN_ROOT=str(tmp_path / "plugins"),
               MEMORY_AGY_CONFIG=str(tmp_path / "agy-config.json"),
               MEMORY_CODEX_BIN="/must-not-run-codex",
               CODEX_HOME=str(tmp_path / "codex-home"))
    for name in ("MEMORY_AGY_HOOKS", "MEMORY_TASK", "MEMORY_SESSION_ID", "MEMORY_MODE"):
        env.pop(name, None)
    return env, log


def invoke(workspace, env, *args):
    # A new session deliberately has no controlling terminal.
    return subprocess.run([str(WRAPPER), *args], cwd=workspace.root, env=env,
                          capture_output=True, text=True, start_new_session=True)


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def sessions(log):
    return [entry for entry in calls(log) if entry["argv"][:1] != ["plugin"] and "agent" not in entry]


@pytest.mark.parametrize("args", [["--version"], ["models"], ["mcp", "list"], ["--raw", "--agent", "user"]])
def test_utility_passthrough_has_no_runtime_and_no_hook_environment(workspace, tmp_path, args):
    env, log = env_for(workspace, tmp_path)
    result = invoke(workspace, env, *args)
    assert result.returncode == 0, result.stderr
    entry = calls(log)[0]
    assert entry["argv"] == (args[1:] if args[0] == "--raw" else args)
    assert entry["hooks"] is None and entry["task"] is None
    assert not workspace.generated_dir.exists()
    assert not (tmp_path / "plugins").exists()


def test_headless_launch_needs_no_confirmation_and_runs_native_agy(workspace, tmp_path):
    (workspace.root / "AGENTS.md").write_text("WORKSPACE_SENTINEL")
    env, log = env_for(workspace, tmp_path)
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "probe")
    assert result.returncode == 0, result.stderr
    install, session = calls(log)
    assert install["argv"][:2] == ["plugin", "install"] and install["hooks"] is None
    # The native agent runs: no generated --agent, and rule files stay with agy's own loader.
    assert session["argv"] == ["-p", "probe"]
    assert session["hooks"] == "1" and session["task"] == "all-lazy"
    assert "# Active task type" in session["body"]
    assert "# Subagent memory" in session["body"]
    assert "WORKSPACE_SENTINEL" not in session["body"]
    assert "Installing the memory-framework agy plugin" in result.stderr
    assert "Start session?" not in result.stderr and "note: no Memory hook ran" not in result.stderr
    assert "warning:" not in result.stderr
    assert not list((tmp_path / "agents").glob("*"))
    assert not (workspace.root / ".agents").exists()
    state = json.loads(
        (workspace.state_dir / "clients/agy/conversations" / f"{session['conversation']}.json").read_text()
    )
    assert state["task"] == "all-lazy" and state["launch"] == session["launch"]
    assert [item["reason"] for item in state["injections"]] == ["initial"]


def test_accept_limitations_remains_a_harmless_compatibility_flag(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    result = invoke(workspace, env, "--task", "all-lazy", "--accept-limitations", "-p", "probe")
    assert result.returncode == 0, result.stderr
    assert sessions(log)[0]["argv"] == ["-p", "probe"]


def test_plugin_is_installed_once_and_refreshed_when_outdated(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    assert invoke(workspace, env, "--task", "all-lazy", "-p", "one").returncode == 0
    assert invoke(workspace, env, "--task", "all-lazy", "-p", "two").returncode == 0
    assert [entry["argv"][0] for entry in calls(log)] == ["plugin", "-p", "-p"]
    shim = tmp_path / "plugins" / PLUGIN_NAME / "hook.sh"
    shim.write_text("#!/bin/sh\necho '{}'\n")
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "three")
    assert result.returncode == 0, result.stderr
    assert "Updating the memory-framework agy plugin" in result.stderr
    assert "MEMORY_AGY_HOOKS" in shim.read_text()
    assert "# Active task type" in sessions(log)[-1]["body"]


def test_failed_or_disabled_plugin_never_starts_a_session(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    env["FAKE_PLUGIN_INSTALL_FAIL"] = "1"
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "probe")
    assert result.returncode == 2 and "install refused" in result.stderr
    assert not sessions(log)
    del env["FAKE_PLUGIN_INSTALL_FAIL"]
    assert invoke(workspace, env, "--install-plugin").returncode == 0
    (tmp_path / "agy-config.json").write_text(json.dumps({"plugins": {PLUGIN_NAME: {"enabled": False}}}))
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "probe")
    assert result.returncode == 2
    assert f"agy plugin enable {PLUGIN_NAME}" in result.stderr
    assert not sessions(log)


def test_install_plugin_needs_no_memory_bank(tmp_path, monkeypatch):
    executable, log = fake_agy(tmp_path)
    env = dict(os.environ, MEMORY_AGY_BIN=str(executable), FAKE_AGY_LOG=str(log),
               MEMORY_AGY_PLUGIN_ROOT=str(tmp_path / "plugins"),
               MEMORY_AGY_CONFIG=str(tmp_path / "agy-config.json"))
    env.pop("MEMORY_WORKSPACE", None)
    empty = tmp_path / "no-bank"
    empty.mkdir()
    result = subprocess.run([str(WRAPPER), "--install-plugin"], cwd=empty, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "plugins" / PLUGIN_NAME)
    monkeypatch.setenv("MEMORY_AGY_PLUGIN_ROOT", str(tmp_path / "plugins"))
    monkeypatch.setenv("MEMORY_AGY_CONFIG", str(tmp_path / "agy-config.json"))
    assert HookPlugin(str(executable)).status() == "current"


def test_installed_shim_is_inert_without_the_launch_environment(workspace, tmp_path):
    env, _ = env_for(workspace, tmp_path)
    assert invoke(workspace, env, "--install-plugin").returncode == 0
    plugin = tmp_path / "plugins" / PLUGIN_NAME
    plain = {key: value for key, value in env.items() if not key.startswith("MEMORY_")}
    payload = json.dumps({"hookEventName": "PreInvocation", "conversationId": "x"})
    for event, expected in (("PreInvocation", {}), ("PostToolUse", {}), ("PreToolUse", {"decision": "allow"})):
        done = subprocess.run(["sh", "./hook.sh", event], cwd=plugin, env=plain, input=payload,
                              capture_output=True, text=True)
        assert done.returncode == 0 and json.loads(done.stdout) == expected
    assert not workspace.state_dir.exists()


def test_session_without_a_hook_run_is_reported(workspace, tmp_path):
    env, _ = env_for(workspace, tmp_path)
    env["FAKE_AGY_SKIP_HOOKS"] = "1"
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "probe")
    assert result.returncode == 0
    assert "note: no Memory hook ran in this agy session" in result.stderr


def test_memory_that_agy_did_not_keep_is_reported_after_the_session(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    env["FAKE_AGY_DROP_STEPS"] = "1"
    result = invoke(workspace, env, "--task", "all-lazy", "-p", "probe")
    assert result.returncode == 0
    conversation = sessions(log)[0]["conversation"]
    assert f"warning: agy did not keep the injected Memory in conversation {conversation}" in result.stderr


def pty_invoke(workspace, env, args, answers, *, redirected_input=None):
    """Exercise real tty streams, including tty stdin without a controlling tty."""
    master, slave = pty.openpty()
    kwargs = {"start_new_session": True}
    if redirected_input is not None:
        def controlling_terminal():
            import fcntl
            import termios
            os.setsid()
            fcntl.ioctl(1, termios.TIOCSCTTY, 0)
        kwargs = {"preexec_fn": controlling_terminal}
    process = subprocess.Popen(
        [str(WRAPPER), *args], cwd=workspace.root, env=env,
        stdin=slave if redirected_input is None else subprocess.PIPE,
        stdout=slave, stderr=slave, **kwargs,
    )
    os.close(slave)
    transcript = bytearray()
    try:
        if redirected_input is not None:
            process.stdin.write(redirected_input)
            process.stdin.close()
        os.write(master, answers)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                transcript.extend(data)
            elif process.poll() is not None:
                break
        return process.wait(timeout=2), transcript.decode()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)


def test_real_tty_task_selection_starts_without_a_second_question(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    status, transcript = pty_invoke(workspace, env, [], b"1\n")
    assert status == 0, transcript
    assert "Task:" in transcript and "Start session?" not in transcript
    assert "All memories, read when needed" in transcript
    assert "[built-in]" not in transcript
    assert len(sessions(log)) == 1


def test_real_tty_empty_selection_is_a_normal_exit(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    status, transcript = pty_invoke(workspace, env, [], b"\n")
    assert status == 0, transcript
    assert "Launch cancelled." in transcript and "error:" not in transcript
    assert not log.exists()
    assert not workspace.generated_dir.exists()


def test_redirected_prompt_uses_controlling_tty_for_task_selection(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    env["FAKE_AGY_READ_STDIN"] = "1"
    prompt = b"Original model input, not a task selection.\n"
    status, transcript = pty_invoke(workspace, env, [], b"1\n", redirected_input=prompt)
    assert status == 0, transcript
    assert sessions(log)[0]["stdin"] == prompt.decode()


def test_keyboard_interrupt_cancels_without_traceback(workspace, monkeypatch, capsys):
    from agy.cli import main
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setenv("MEMORY_WORKSPACE", str(workspace.root))
    monkeypatch.setattr(AgyAdapter, "announce_launch", interrupted)
    assert main(["--task", "all-lazy"]) == 130
    assert capsys.readouterr().err == "\nLaunch cancelled.\n"


def test_standard_task_preflights_with_an_inert_classifier_before_the_session(workspace, tmp_path):
    write_record(workspace, "reference", "docs", "api", "API_BODY")
    write_task(workspace)
    env, log = env_for(workspace, tmp_path)
    result = invoke(workspace, env, "--task", "build", "-p", "inspect")
    assert result.returncode == 0, result.stderr
    entries = calls(log)
    assert [("agent" in entry, entry["argv"][0]) for entry in entries] == [
        (False, "plugin"), (True, "--agent"), (False, "-p"),
    ]
    assert "# Annotation preflight classifier" in entries[1]["body"]
    assert entries[1]["hooks"] is None
    assert "Read when work concerns api behavior." in entries[2]["body"]
    assert "Preparing memories for build with agy" in result.stderr
    assert "Codex" not in result.stderr
    assert not list((tmp_path / "agents").glob("*"))
    assert not list(workspace.state_dir.glob("clients/agy/registrations/*.json"))


@pytest.mark.parametrize("setting,value", [("FAKE_ANNOTATION_INVALID", "1"), ("FAKE_ANNOTATION_EXIT", "7")])
def test_own_annotation_failure_preserves_matrix_and_never_starts_task(workspace, tmp_path, setting, value):
    write_record(workspace, "reference", "docs", "api", "API_BODY")
    write_task(workspace)
    original = workspace.matrix_path("shared").read_bytes()
    env, log = env_for(workspace, tmp_path)
    env[setting] = value
    result = invoke(workspace, env, "--task", "build", "-p", "inspect")
    assert result.returncode == 2
    assert "annotation agy" in result.stderr
    assert not sessions(log)
    assert workspace.matrix_path("shared").read_bytes() == original
    assert not list(workspace.state_dir.glob("clients/agy/registrations/*.json"))


def test_preflight_command_prepares_a_task_without_starting_a_session(workspace, tmp_path):
    write_record(workspace, "reference", "docs", "api", "API_BODY")
    write_task(workspace)
    env, log = env_for(workspace, tmp_path)
    # An agent runs this from inside a hooked session; the classifier must stay unhooked.
    env.update(MEMORY_AGY_HOOKS="1", MEMORY_TASK="all-lazy")
    result = invoke(workspace, env, "--preflight", "build")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Memory task build is ready."
    assert len(calls(log)) == 1 and "agent" in calls(log)[0]
    assert invoke(workspace, env, "--preflight", "build").returncode == 0
    assert len(calls(log)) == 1
    assert invoke(workspace, env, "--preflight", "missing").returncode == 2


def test_auto_handoff_starts_the_selected_task_and_preserves_request(workspace, tmp_path):
    write_record(workspace, "reference", "docs", "api", "API_BODY")
    write_task(workspace)
    env, log = env_for(workspace, tmp_path)
    env.update(FAKE_HANDOFF_TASK="build", FAKE_REQUEST="inspect this")
    result = invoke(workspace, env, "--auto", "-p", "inspect this")
    assert result.returncode == 0, result.stderr
    routing, final = sessions(log)
    assert routing["task"] == "auto" and "HANDOFF_NONCE=" in routing["body"]
    assert "# Available standard task types" in routing["body"]
    assert final["task"] == "build" and final["argv"] == ["-p", "inspect this"]
    assert "# Active task type" in final["body"] and "HANDOFF_PATH" not in final["body"]
    assert routing["launch"] != final["launch"]
    assert result.stderr.count("Starting agy with saved memory") == 2


def test_resume_keeps_native_arguments_and_injects_into_the_named_conversation(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    conversation = "2797a912-0fb9-4dd7-8cdf-833a89e8e7a4"
    args = ["--conversation", conversation, "-p", "continue"]
    result = invoke(workspace, env, "--task", "all-lazy", *args)
    assert result.returncode == 0, result.stderr
    assert "A resumed conversation receives this selection's current memory" in result.stderr
    entry = sessions(log)[0]
    assert entry["argv"] == args and entry["conversation"] == conversation
    assert "# Active task type" in entry["body"]
    # The same conversation resumed by a later launch already holds this unchanged memory.
    assert invoke(workspace, env, "--task", "all-lazy", *args).returncode == 0
    assert sessions(log)[1]["body"] == ""
    # A different selection replaces it.
    assert invoke(workspace, env, "--task", "all-eager", *args).returncode == 0
    assert "task `all-eager`" in sessions(log)[2]["body"]
    assert "replaces every earlier copy" in sessions(log)[2]["body"]


def test_prompt_values_are_not_parsed_as_options(workspace):
    adapter = AgyAdapter(workspace)
    adapter.validate_launch_arguments(["-p", "--remote-agent"])
    adapter.validate_launch_arguments(["--agent=user"])  # A user-selected agent keeps its hooks.
    assert not _is_continuation(["-p", "--continue"])
    assert not _is_utility(["-p", "--help"])
    with pytest.raises(ValidationError, match="remote agents do not run"):
        adapter.validate_launch_arguments(["--remote-agent"])
    with pytest.raises(ValidationError, match="remote-control"):
        adapter.validate_launch_arguments(["--remote-control"])


def test_user_selected_agent_is_passed_through_with_hooks(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    (tmp_path / "agents" / "mine").mkdir(parents=True)
    (tmp_path / "agents" / "mine" / "agent.md").write_text("custom")
    result = invoke(workspace, env, "--task", "all-lazy", "--agent", "mine", "-p", "probe")
    assert result.returncode == 0, result.stderr
    entry = calls(log)[-1]
    assert entry["argv"] == ["--agent", "mine", "-p", "probe"] and entry["hooks"] == "1"


def test_stale_classifier_registration_cleans_only_unchanged_owned_agent(workspace, tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_AGY_AGENT_ROOT", str(tmp_path / "agents"))
    adapter = AgyAdapter(workspace)
    prompt = adapter._new_launch_path()
    adapter._register_prompt(prompt)
    prompt.write_text("classifier prompt")
    name = adapter._install_classifier_agent(prompt)
    registry = next(adapter.registrations_dir.glob("*.json"))
    value = json.loads(registry.read_text())
    value["process_start_time"] = "not-the-current-process"
    registry.write_text(json.dumps(value))
    path = adapter.agent_root / name / "agent.md"
    original = path.read_text()
    path.write_text(original + "\nUser modification\n")
    AgyAdapter(workspace).cleanup_registrations()
    assert path.exists() and registry.exists()
    path.write_text(original)
    AgyAdapter(workspace).cleanup_registrations()
    assert not path.exists() and not registry.exists() and not prompt.exists()


def test_old_conversation_state_is_pruned(workspace, tmp_path, monkeypatch):
    adapter = AgyAdapter(workspace)
    directory = adapter.hook_state_root / "conversations"
    directory.mkdir(parents=True)
    old, new = directory / "old.json", directory / "new.json"
    old.write_text("{}")
    new.write_text("{}")
    past = time.time() - 90 * 86400
    os.utime(old, (past, past))
    adapter.prune_conversation_state()
    assert not old.exists() and new.exists()


def test_snapshot_exports_agy_entry_without_launch_or_consent(workspace, tmp_path):
    env, log = env_for(workspace, tmp_path)
    target = tmp_path / "snapshot"
    result = invoke(workspace, env, "--snapshot", "all-lazy", str(target))
    assert result.returncode == 0, result.stderr
    assert not log.exists()
    assert (target / "AGENTS.md").is_file()
    assert not (target / "CLAUDE.md").exists()
    manifest = json.loads((target / "manifest.json").read_text())
    assert manifest["client"] == "agy"
    assert manifest["entry"]["path"] == "AGENTS.md"
