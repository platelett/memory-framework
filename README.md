# memory-framework v4

Zero-dependency multi-repo agent memory engine (`mem`) and interactive client launchers (`magy`, `mcodex`, `mclaude`).

## Install

```bash
uv tool install --force /home/songjx/workspace/memory-framework
```

Installs 4 executables on `PATH`: `mem`, `magy`, `mcodex`, `mclaude`.

## Launching Clients

Run `magy`, `mcodex`, or `mclaude` inside any v4 store (`.memory/memory.toml`) or multi-repo workspace (`workspace.toml`), or configure a fallback workspace in `~/.config/mem/config.toml`:

```toml
default_workspace = "/path/to/workspace"
```

- **Default (interactive picker)**: `magy`, `mcodex`, `mclaude` (`↑/↓` or `1..N`, `Enter` to launch, `m`/`Tab` to toggle `mainline`/`readonly`, `q`/`Esc` to cancel; remembers last choice per directory).
- **Direct launch (leading prefix flags only)**:
  - `--profile <id>` (or `<store>:<profile>`)
  - `--mem-mode <mainline|readonly>`
  - `--mem-ws <path>`
  - `--list`
  - `--raw` (skip memory)
  - `--` (explicit boundary before native client arguments)
- **Hook-driven live Delta & `/compact` recovery (`magy`, `mcodex` & `mclaude`)**:
  - All three launchers run the same session engine: Full memory on Turn 1 / compaction, compact live Delta on external `mem publish` (for both `mainline` and `readonly`), nothing on unchanged turns, skip self-authored `mem publish` (via `ANTIGRAVITY_CONVERSATION_ID` / `CODEX_SESSION_ID` / `CLAUDE_CODE_SESSION_ID`), preserve `(workspace, profile)` across `/resume` unless `--profile` is given again, and pin strictly under `--frozen-manifest`.
  - `magy`: agy `PreInvocation` hook (plugin `plugins/agy-mem`).
  - `mcodex`: Codex 0.172+ native hooks (`UserPromptSubmit`, `SessionStart(compact)`, `PostCompact`, `PreToolUse`, `SubagentStart`), installed and trusted in `$CODEX_HOME/hooks.json` on launch. Raw `codex` / `codex-subagent` runs without `MEM_CODEX_HOOKS=1` stay 100% inert (`{}` via fast shell guard). Set `MEM_CODEX_NO_HOOKS=1` to force file-backed profile fallback.
  - `mclaude`: Claude Code hooks (`UserPromptSubmit`, `SessionStart(compact)`, `PreToolUse(Agent)`, `SubagentStart`) from a session-only plugin passed with `--plugin-dir` (nothing is installed into `~/.claude`). `claude --resume` / `--continue` now work. Set `MEM_CLAUDE_NO_HOOKS=1` for the old file-backed `--append-system-prompt-file` fallback (no resume).
- **Subagent memory is chosen by the parent** (never inherited by default): `inherit`, `none`, or any store profile.
  - `magy`: `invoke_subagent` `Prompt` starts with `Memory-Profile: <profile>`.
  - `mclaude`: `Agent` `prompt` starts with `Memory-Profile: <profile>`. Claude Code does not tell a subagent's start apart from its call, so a launch whose profile differs from one still starting is denied with a request to launch it in a separate message.
  - `mcodex`: `spawn_agent` `task_name` ends with `__mem_<profile>` (`-`/`:` written as `_`, e.g. `review__mem_code_review`), because Codex hands `message` to hooks encrypted. With the default `fork_turns="all"` the child also sees the parent's history and memory; `fork_turns="none"` gives a child only its chosen profile.
  - A call without a choice is denied with the options; the child receives its profile at start (`SubagentStart` / first `PreInvocation`).

## Core `mem` CLI

- `mem install-hooks codex [--codex-home <dir>]`
- `mem check --workspace <repo> --require-fresh`
- `mem publish --workspace <repo> [--profile <p>] [--bind <uri>=<pin|preload|on-demand|omit>]`
- `mem render --workspace <repo> --profile <p>`
- `mem get --workspace <repo> <short_key|uri|exact_when>`
- `mem find --workspace <repo> <query...>`
- `mem prepare --workspace <repo> --profile <p> --client <agy|codex|claude> --json`
- `mem profiles --workspace <repo> [--json]`
- `mem export --workspace <repo>`
- `mem promote --from <src> --to <dst> --entry <uri|short_key> --dst-scope <scope>`
- `mem freeze --workspace <repo> --profile <p> --output-dir <dir>`
- `mem verify-frozen <frozen_manifest.json>`
- `mem workspace status --workspace <ws>`
