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

## Core `mem` CLI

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
