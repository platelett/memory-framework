---
name: distill-memory
description: Review, verify, deduplicate, and synthesize candidate memory updates from one or more isolated practice memory worktrees into the mainline memory bank. Use when consolidating lessons after single-stream or concurrent practice runs launched with --mode worktree.
---

# Distill Practice Memory Worktrees into Mainline

Consolidate candidate discoveries from isolated practice worktrees (`.memory/state/worktrees/<id>` on branches `mem/practice-<id>`) into the mainline `.memory/` bank through deliberate semantic synthesis and evidence review.

Never run `git merge`, `git cherry-pick`, or blind file copies from practice branches into mainline: concurrent practice agents produce overlapping symptom notes, incompatible annotation matrices, and mixed-confidence observations that require agent judgment to organize.

Before writing or editing mainline records, also read `$MEMORY_FRAMEWORK_ROOT/skills/maintain-memory/SKILL.md` in full and enforce its semantic-granularity invariant and schema rules.

## Workflow

### 1. Inventory active practice worktrees and inspect deltas

From the mainline workspace (or passing `--workspace <mainline-root>` explicitly), list all practice sandboxes and generate the zero-mutation inspection packet:

```bash
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" worktree list
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" worktree inspect --format markdown
```

Use JSON output (`memory.py worktree inspect [id ...] --format json`) when many worktrees or large diffs need programmatic grouping. Pay special attention to `cross_worktree_record_overlaps` and `category_clusters`, which highlight records and categories touched independently by multiple practice runs.

### 2. Audit evidence quality and filter noise

Evaluate every candidate record addition, modification, or deletion against strict provenance standards:

- **Distinguish evidence tiers explicitly**: separate on-target hardware measurements, cycle/simulator traces, static binary disassembly or compiler-source facts, and unverified hypotheses. Never upgrade a single-shape heuristic or unverified guess into a universal hardware law.
- **Verify high-leverage uncertain claims**: when two practice worktrees disagree, or when a high-value mechanism lacks clear reproducer/disassembly backing, run a minimal verification check against the codebase, toolchain, or existing artifacts before accepting it into mainline.
- **Drop non-durable noise**: discard run-specific status logs, one-off shape tuning numbers with no transfer rule, and facts already covered by mainline `.memory/` records.

### 3. Synthesize and compact along the 4-tier Iceberg ladder

Organize surviving knowledge by root cause rather than appending per-run symptom logs:

1. **Compile into deterministic guards first**: if a recurring pitfall can be caught automatically by a workspace linter, solver, or audit script, prefer proposing or updating that tool check instead of accumulating prose warnings.
2. **Merge symptom variants into one causal mechanism**: when multiple practice worktrees hit different manifestations of the same underlying constraint and share one retrieval/invalidation boundary, synthesize them into a single causal explanation plus minimal working skeleton inside one record.
3. **Sink narrow quirks into lazy or database entries**: keep narrow API, instruction-encoding, or shape-family specifics in targeted `lazy` records (with precise `load_when` triggers) or structured workspace databases so `always`/`eager` context stays lean.
4. **Retain cross-cutting silent or fatal traps in `.memory`**: preserve high-cost, non-obvious invariants as crisp, self-contained `Reference` or `Playbook` records with explicit trigger conditions and baseline comparisons.

### 4. Publish into mainline under `write_confirmation`

Check the mainline workspace's active confirmation policy before mutating mainline `.memory/`:

```bash
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" config get
```

- **`confirm`**: present the synthesized mainline record paths, key prose deltas, and any rejected/deferred worktree items to the user and wait for explicit approval before writing.
- **`confirm-structural`**: routine evidence-backed additions and syntheses in `Reference` and `Playbook` may be written directly to mainline and published via one `memory.py update submit` call (report changed paths, synthesized sources, and rejected noise afterward). Any `Policy` change, record deletion, category/task-type change, or record-ID migration still requires explicit user approval before writing.
- **`auto`**: apply synthesized updates directly after full granularity and evidence review, then report all published paths and deltas clearly.

Publish mainline record updates using a single submission JSON targeting the mainline workspace:

```bash
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" update submit \
  .memory/generated/updates/<distill-id>/submission.json
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" validate --allow-pending
```

### 5. Clean up consumed practice worktrees

Only after mainline publication succeeds (and after user confirmation when unmerged items are being intentionally discarded), remove consumed practice worktrees and their `mem/practice-<id>` branches:

```bash
python3 "$MEMORY_FRAMEWORK_ROOT/scripts/memory.py" worktree drop <id> [<id> ...] --force
```

Leave a practice worktree intact whenever unresolved candidates still await user review or follow-up hardware verification.
