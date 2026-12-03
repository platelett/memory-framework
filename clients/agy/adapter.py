from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from claude.adapter import ClaudeAdapter
from memory_framework.errors import MemoryFrameworkError, ValidationError
from memory_framework.leases import run_registered_session
from memory_framework.modes import MEMORY_MAIN_WORKSPACE_ENV, MEMORY_MODE_ENV
from memory_framework.preflight import ANNOTATION_CLASSIFIER_INSTRUCTIONS
from memory_framework.rendering import render_task_view
from memory_framework.workspace import atomic_write_json, atomic_write_text, external_readonly_runtime_root, external_temp_root
from memory_protocol import discover_workspace, read_object


PLUGIN_NAME = "memory-framework"
PLUGIN_SOURCE = Path(__file__).resolve().parent / "plugin"
PLUGIN_FILES = ("plugin.json", "hooks.json", "hook.sh")
HOOKS_ENV = "MEMORY_AGY_HOOKS"
AUTO_INSTRUCTIONS_ENV = "MEMORY_AGY_AUTO_INSTRUCTIONS"
SESSION_NOTE_ENV = "MEMORY_AGY_SESSION_NOTE"
CONVERSATION_STATE_DAYS = 45


def default_executable() -> str:
    return os.environ.get("MEMORY_AGY_BIN") or shutil.which("agy") or str(Path.home() / ".local/bin/agy")


class HookPlugin:
    """The installed `memory-framework` Antigravity plugin, managed natively."""

    def __init__(self, executable: str | None = None, *, workspace_root: Path | None = None):
        config_root = Path.home() / ".gemini" / "config"
        self.executable = executable or default_executable()
        self.workspace_root = workspace_root or discover_workspace(allow_missing=True)
        self.plugin_root = Path(os.environ.get(
            "MEMORY_AGY_PLUGIN_ROOT", str(config_root / "plugins")
        )).expanduser().resolve()
        self.plugin_config = Path(os.environ.get(
            "MEMORY_AGY_CONFIG", str(config_root / "config.json")
        )).expanduser()

    @property
    def path(self) -> Path:
        return self.plugin_root / PLUGIN_NAME

    def status(self) -> str:
        """Return `current`, `missing`, `outdated` or `disabled` for the installed plugin."""
        installed = self.path
        if not installed.is_dir():
            return "missing"
        for name in PLUGIN_FILES:
            try:
                if (installed / name).read_bytes() != (PLUGIN_SOURCE / name).read_bytes():
                    return "outdated"
            except OSError:
                return "outdated"
        try:
            config = json.loads(self.plugin_config.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError):
            config = {}
        entry = config.get("plugins", {}).get(PLUGIN_NAME) if isinstance(config, dict) else None
        if isinstance(entry, dict) and entry.get("enabled") is False:
            return "disabled"
        return "current"

    def _plugin_root_in_bank(self) -> bool:
        if self.plugin_root.is_relative_to((self.workspace_root / ".memory").resolve()):
            return True
        # Explicit installs can be run from another workspace, through a symlink to the physical bank.
        for directory in (self.plugin_root, *self.plugin_root.parents):
            manifest = directory / "protocol.json"
            if manifest.is_file():
                try:
                    if read_object(manifest).get("kind") == "bank":
                        return True
                except ValueError:
                    continue
        return False

    def ensure(self, *, force: bool = False) -> Path:
        """Install or refresh the hook plugin with the native plugin manager."""
        status = self.status()
        if status == "disabled":
            raise ValidationError(
                f"the {PLUGIN_NAME} agy plugin is disabled, so Memory cannot be injected.\n"
                f"Enable it with: agy plugin enable {PLUGIN_NAME}"
            )
        if status == "current" and not force:
            return self.path
        if self._plugin_root_in_bank():
            raise ValidationError(f"agy plugin root must be outside the memory bank: {self.plugin_root}")
        self.plugin_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.plugin_root / ".memory-framework-install.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                raise MemoryFrameworkError(f"unsafe plugin install lock file: {lock_path}")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            status = self.status()
            if status == "disabled":
                raise ValidationError(
                    f"the {PLUGIN_NAME} agy plugin is disabled, so Memory cannot be injected.\n"
                    f"Enable it with: agy plugin enable {PLUGIN_NAME}"
                )
            if status == "current" and not force:
                return self.path
            action = "Installing" if status == "missing" else "Updating"
            print(
                f"{action} the {PLUGIN_NAME} agy plugin in {self.path}\n"
                "  Its hooks do nothing in a plain agy session; only memory-agy launches activate them.",
                file=sys.stderr, flush=True,
            )
            environment = os.environ.copy()
            environment["TMPDIR"] = str(external_temp_root(self.workspace_root))
            environment["MEMORY_AGY_ACTIVE"] = "1"
            environment.pop(HOOKS_ENV, None)
            try:
                completed = subprocess.run(
                    [self.executable, "plugin", "install", str(PLUGIN_SOURCE)],
                    text=True, capture_output=True, env=environment, check=False,
                    stdin=subprocess.DEVNULL, timeout=300, pass_fds=(fd,),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise MemoryFrameworkError(f"cannot install the {PLUGIN_NAME} agy plugin: {exc}") from exc
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip()
                raise MemoryFrameworkError(
                    f"agy plugin install exited with status {completed.returncode}: {detail}"
                )
            status = self.status()
            if status != "current":
                raise MemoryFrameworkError(
                    f"the {PLUGIN_NAME} agy plugin is {status} after installation at {self.path}; "
                    "the session was not started"
                )
            return self.path
        finally:
            # Closing preserves the inherited lock if the installer outlives this wrapper.
            os.close(fd)


# Reuse the existing prompt leases, rendering and preference implementation.
# Launching and Memory injection are entirely specific to Antigravity.
class AgyAdapter(ClaudeAdapter):
    """Launch the native Antigravity agent and inject Memory through plugin hooks.

    The session is a normal `agy` process: its default or user-selected agent,
    MCP servers, plugins and subagents are untouched. The installed
    `memory-framework` plugin registers hooks that stay inert unless this
    adapter exported the launch environment; inside it they inject the selected
    task's Memory (see `agy/hooks.py`).
    """

    client_id = "agy"
    client_name = "agy"

    def __init__(self, workspace, *, executable=None, **kwargs):
        super().__init__(
            workspace, executable=executable or default_executable(),
            **kwargs,
        )
        self.agent_root = Path(os.environ.get(
            "MEMORY_AGY_AGENT_ROOT", str(Path.home() / ".gemini/config/agents")
        )).expanduser().resolve()
        self.plugin = HookPlugin(self.executable, workspace_root=workspace.root)
        self.launch_id: str | None = None

    # -- launch arguments and messages ------------------------------------

    def validate_launch_arguments(self, arguments: list[str]) -> None:
        # Parse option values: a prompt whose text is '--remote-agent' is still a prompt.
        from agy.cli import native_options
        for name, _ in native_options(arguments):
            if name == "--remote-control":
                raise ValidationError("remote-control Memory lifetime is unverified; use --raw explicitly")
            if name == "--remote-agent":
                raise ValidationError(
                    "remote agents do not run this machine's Memory hooks; use --raw explicitly"
                )

    def task_label(self, mode: str) -> str:
        labels = {
            "all-lazy": "All memories, read when needed",
            "all-eager": "All memories, loaded at startup",
            "auto": "Choose memories automatically",
        }
        if mode in labels:
            return labels[mode]
        return self.available_tasks()[mode].title

    def announce_launch(self, mode: str, *, continuation: bool) -> None:
        message = f"Starting agy with saved memory: {self.task_label(mode)}"
        if continuation:
            message += (
                "\n  A resumed conversation receives this selection's current memory "
                "if it has none or an older one."
            )
        print(message, file=sys.stderr, flush=True)

    @staticmethod
    def auto_instructions(handoff_path: Path, *, nonce: str, continuation: bool) -> str:
        contract = (
            "Complete this continuation in Auto; do not create a handoff."
            if continuation else
            "Only if a standard task is needed, create one owner-only v2 handoff: "
            "version=2, nonce, mode=task, kind=new, task, and the original request verbatim. "
            "Optional fields: remember, normalized_intent, directory_hint, memory_preference. "
            "Do not select all-lazy or all-eager. Then ask the user to exit this CLI."
        )
        return (
            "A handoff requests a second Antigravity session, not a completion receipt. "
            "Create no handoff when Auto completes the request. Memory administration stays in Auto. "
            + contract + f"\nHANDOFF_PATH={handoff_path} HANDOFF_NONCE={nonce}"
        )

    def verify_task_renders(self, task_id: str) -> None:
        """Fail before the model starts when the hooks could not render this task."""
        if task_id not in self.available_tasks():
            raise ValidationError(f"unknown Memory task: {task_id}")
        render_task_view(
            self.workspace, task_id, write_manifest=False,
            session_mode=self.session_mode.env_value(), persist_output=False,
        )

    def ensure_plugin(self, *, force: bool = False) -> Path:
        return self.plugin.ensure(force=force)

    # -- hook runtime state -----------------------------------------------

    @property
    def hook_state_root(self) -> Path:
        if self._use_external_runtime:
            return external_readonly_runtime_root(self.workspace.root) / "state" / "clients" / self.client_id
        return self.workspace.state_dir / "clients" / self.client_id

    def injection_recorded(self) -> bool:
        """Whether a hook of the latest launch injected Memory or was told to inject none."""
        if self.launch_id is None:
            return False
        for path in (self.hook_state_root / "conversations").glob("*.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(value, dict) and value.get("launch") == self.launch_id:
                return True
        return False

    @staticmethod
    def _is_safe_owned_dir_chain(base: Path, target: Path) -> bool:
        try:
            rel = target.relative_to(base)
        except ValueError:
            return False
        current = base
        for part in (".", *rel.parts):
            if part != ".":
                current = current / part
            if not os.path.lexists(current):
                return False
            try:
                meta = current.lstat()
            except OSError:
                return False
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
                return False
            if meta.st_uid != os.getuid():
                return False
        return True

    def prune_conversation_state(self) -> None:
        """Drop hook state of conversations untouched for a long time."""
        limit = time.time() - CONVERSATION_STATE_DAYS * 86400
        base = external_readonly_runtime_root(self.workspace.root) if self._use_external_runtime else self.workspace.memory_dir
        conversations = self.hook_state_root / "conversations"
        roots = [conversations, self.hook_state_root / "assignments"]
        if not self._use_external_runtime:
            roots.append(self.workspace.generated_dir / "clients" / self.client_id / "conversations")
        for root in roots:
            if not self.workspace.permits_runtime_cleanup(root, readonly=self.session_mode.is_readonly):
                continue
            if not self._is_safe_owned_dir_chain(base, root):
                continue
            for entry in root.iterdir():
                try:
                    metadata = entry.lstat()
                    if metadata.st_uid != os.getuid() or metadata.st_mtime >= limit:
                        continue
                    if root == conversations and entry.suffix in {".json", ".lock"}:
                        from agy.hooks import conversation_lock
                        with conversation_lock(entry.with_suffix(".lock"), pruning=True) as acquired:
                            if acquired:
                                current = entry.lstat()
                                if (stat.S_ISREG(current.st_mode) and current.st_mtime < limit
                                        and os.path.samestat(metadata, current)):
                                    entry.unlink()
                    elif stat.S_ISDIR(metadata.st_mode):
                        shutil.rmtree(entry)
                    elif stat.S_ISREG(metadata.st_mode):
                        entry.unlink()
                except (OSError, MemoryFrameworkError):
                    continue

    # -- annotation classifier (isolated tool-free custom agent) -----------

    def _annotation_environment(self) -> dict[str, str]:
        environment = super()._annotation_environment()
        # The classifier is a model call of its own; Memory hooks must stay inert in it.
        for name in (HOOKS_ENV, AUTO_INSTRUCTIONS_ENV, SESSION_NOTE_ENV):
            environment.pop(name, None)
        return environment

    def _install_classifier_agent(self, prompt_path: Path) -> str:
        launch_id = self._leases[prompt_path.resolve()]
        name = "memory-" + launch_id
        directory = self.agent_root / name
        path = directory / "agent.md"
        header = {
            "name": name, "description": "Memory Framework annotation classifier.",
            "mainAgent": True, "subagent": False,
            "tools": [], "inheritMcp": False,
            "commandExecutionPolicy": "off",
        }
        # JSON mappings are valid YAML frontmatter; no escaping or implicit YAML values.
        text = "---\n" + json.dumps(header, ensure_ascii=False) + "\n---\n\n" + prompt_path.read_text(encoding="utf-8")
        registry = self.registrations_dir / f"{launch_id}.json"
        value = json.loads(registry.read_text(encoding="utf-8"))
        value.update(agy_agent=str(path), agy_sha256=hashlib.sha256(text.encode()).hexdigest())
        # Register before publishing so an interrupted launch can be reclaimed.
        atomic_write_json(registry, value, mode=0o600)
        self.agent_root.mkdir(parents=True, exist_ok=True)
        directory.mkdir(mode=0o700)
        atomic_write_text(path, text, mode=0o600)
        return name

    def _classify_annotations(self, corpus, output_schema):
        prompt = self._new_launch_path()
        self._register_prompt(prompt)
        try:
            atomic_write_text(
                prompt,
                ANNOTATION_CLASSIFIER_INSTRUCTIONS
                + "\n# Required output schema\n```json\n"
                + json.dumps(output_schema) + "\n```\n\n" + corpus,
                mode=0o600,
            )
            name = self._install_classifier_agent(prompt)
            with tempfile.TemporaryDirectory(prefix="memory-agy-annotations-") as directory:
                command = [
                    self.executable, "--agent", name, "--output-format", "json",
                    "--disable-slash-commands", "--print",
                    "Classify the supplied annotation corpus against the required output schema. "
                    "Return exactly one JSON object, with no other text.",
                ]
                try:
                    completed = subprocess.run(
                        command, text=True, capture_output=True, cwd=directory,
                        env=self._annotation_environment(), check=False,
                    )
                except OSError as exc:
                    raise MemoryFrameworkError(f"cannot launch annotation agy: {exc}") from exc
                return self._annotation_result(completed)
        finally:
            self.release_prompt(prompt)

    def _remove_registration(self, registry, value, *, force):
        path = None
        if value.get("agy_agent"):
            expected = self.agent_root / ("memory-" + str(value.get("launch_id"))) / "agent.md"
            if value["agy_agent"] != str(expected) or expected.parent.is_symlink():
                return False
            path = expected
            if not self.workspace.permits_runtime_cleanup(path, readonly=self.session_mode.is_readonly):
                return False
            if path.exists() or path.is_symlink():
                metadata = path.lstat()
                if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                        or metadata.st_nlink != 1
                        or hashlib.sha256(path.read_bytes()).hexdigest() != value.get("agy_sha256")):
                    return False
        if not super()._remove_registration(registry, value, force=force):
            return False
        if path is not None:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass  # Never remove someone else's additional files.
        return True

    # -- session ----------------------------------------------------------

    def session_environment(
        self, task_id: str, *, auto_instructions: str = "", session_note: str = "",
        handoff_contract: str | None = None,
    ) -> dict[str, str]:
        self.launch_id = uuid.uuid4().hex[:16]
        environment = os.environ.copy()
        environment["MEMORY_AGY_ACTIVE"] = "1"
        environment[HOOKS_ENV] = "1"
        environment["MEMORY_CLIENT"] = "agy"
        environment["MEMORY_WORKSPACE"] = str(self.workspace.root)
        environment["MEMORY_FRAMEWORK_ROOT"] = str(self.workspace.framework_root)
        environment[MEMORY_MODE_ENV] = self.session_mode.env_value()
        if self._use_external_runtime:
            environment["TMPDIR"] = str(external_temp_root(self.workspace.root))
        if self.session_mode.is_worktree and self.main_workspace_root is not None:
            environment[MEMORY_MAIN_WORKSPACE_ENV] = str(self.main_workspace_root)
        elif self.session_mode.kind == "mainline":
            environment.pop(MEMORY_MAIN_WORKSPACE_ENV, None)
        environment["MEMORY_TASK"] = task_id
        # One launch is one identity: the hooks compare it to decide what a
        # resumed conversation already received.
        environment["MEMORY_SESSION_ID"] = self.launch_id
        for name, value in ((AUTO_INSTRUCTIONS_ENV, auto_instructions), (SESSION_NOTE_ENV, session_note)):
            if value.strip():
                environment[name] = value
            else:
                environment.pop(name, None)
        if handoff_contract is None:
            environment.pop("MEMORY_FRAMEWORK_HANDOFF", None)
        else:
            environment["MEMORY_FRAMEWORK_HANDOFF"] = handoff_contract
        return environment

    def run_session(
        self, task_id: str, arguments: list[str], *, auto_instructions: str = "",
        session_note: str = "", handoff_contract: str | None = None,
    ) -> int:
        """Run native agy with the hook environment for `task_id` (a task ID or `auto`)."""
        environment = self.session_environment(
            task_id, auto_instructions=auto_instructions, session_note=session_note,
            handoff_contract=handoff_contract,
        )
        lease_path = self._new_launch_path()
        self._register_prompt(lease_path, allow_readonly=True)
        try:
            status = run_registered_session(
                self.registrations_dir / f"{self._leases[lease_path.resolve()]}.json",
                [self.executable, *arguments], cwd=self.launch_cwd, env=environment,
            )
        except OSError as exc:
            raise MemoryFrameworkError(f"cannot launch Antigravity: {exc}") from exc
        finally:
            self.release_prompt(lease_path)
        if status == 0 and not self.injection_recorded():
            print(
                "note: no Memory hook ran in this agy session. If you sent a request, check that "
                f"the {PLUGIN_NAME} plugin is enabled (agy plugin list).",
                file=sys.stderr,
            )
        else:
            from agy.hooks import undelivered_injections
            missing = undelivered_injections(self.hook_state_root, self.launch_id or "")
            if missing:
                print(
                    "warning: agy did not keep the injected Memory in conversation "
                    + ", ".join(missing) + ". That conversation ran without it; see agy's log.",
                    file=sys.stderr,
                )
        return status
