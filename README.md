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
  - `mcodex`: Codex 0.172+ native hooks (`UserPromptSubmit`, `SessionStart(compact)`, `PostCompact`, `PreToolUse`, `SubagentStart`), installed and trusted in `$CODEX_HOME/hooks.json` on launch. Raw `codex` / `codex-subagent` runs without `MEM_CODEX_HOOKS=1` stay 100% inert (`{}` via fast shell guard). Memory is never concatenated into the system prompt: if hooks are disabled for a launch, `mcodex` refuses to start (use `--raw` for Codex without memory).
  - `mclaude`: Claude Code hooks (`UserPromptSubmit`, `SessionStart(compact)`, `PreToolUse(Agent)`, `SubagentStart`) from a session-only plugin passed with `--plugin-dir` (nothing is installed into `~/.claude`), so `claude --resume` / `--continue` work.
- **Subagent memory is chosen by the parent** (never inherited by default): `inherit`, `none`, or any store profile.
  - `mclaude` / `mcodex`: every choice is a subagent type registered for the session only — Claude Code `--agents` (`subagent_type`), Codex `-c agents.<role>.description=...` (`spawn_agent` `agent_type`): `mem-inherit`, `mem-none`, `mem-<profile>`. The client lists them with their descriptions, validates the name, and reports it to `SubagentStart`, which binds the child to exactly that profile — no prompt parsing, no ordering assumptions, parallel launches with different profiles are fine. A `mem-*` type has the generic subagent's tools and model; a user's `--agents` is merged in (theirs win on a name clash).
  - A spawn with no type or a generic one (Claude Code `general-purpose`; Codex `default` / `explorer` / `worker`, which carry only usage guidance) is denied with the choices. Specialized types (Claude Code `Explore`, `Plan`, your own agents or Codex roles) stay available and start without workspace memory.
  - Codex: with the default `fork_turns="all"` the child also sees the parent's history and memory (a forked `mem-inherit` child gets no duplicate); `fork_turns="none"` gives a child only its chosen profile.
  - `magy`: `invoke_subagent` `Prompt` starts with `Memory-Profile: <profile>`; a call without one is denied with the options, and the child receives its profile at its first `PreInvocation`.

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
