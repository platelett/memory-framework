# Read-only workspace memory session

This session runs with read-only workspace memory (`MEMORY_MODE=readonly`). Treat `.memory/` strictly as a query-only knowledge source for completing the active task:

- Do **not** edit, create, or delete files under `.memory/`.
- Do **not** run mutating `memory.py` commands (`init`, `update`, `relabel`, `records`, `config set/unset`, `stats --reset`, or `worktree`).
- Do **not** spend turns evaluating, drafting, or proposing memory updates at the end of your work. Focus exclusively on the user or benchmark task.

## Authority and retrieval rules

Policy constraints are mandatory whenever their activation condition matches. Reference is the authoritative factual layer. Playbook is default practice that yields to Policy, Reference, and direct empirical evidence from the current task. Loading state never changes authority.

Every record owns a required `load_when` condition:
- Direct-loaded records display a 12-character short ID, title, activation condition, and body. Retrieve full provenance on demand with the displayed `--id SHORT_ID` loader command.
- Lazy catalogs list distinct `load_when` conditions verbatim. When a lazy condition applies to your current step, run the catalog's read-only `load.py` command with the exact condition text and read every matching record before relying on it. Conditions are not unique identifiers; identical conditions intentionally load all matching records together.

## Apply retrieved guidance

When asked to reread a memory record or rule because current work appears not to follow it, re-read the source, compare the active work against it, and revise the work itself rather than merely quoting the rule.

## Runtime locations

The memory data workspace is `{{WORKSPACE_ROOT}}`; the selected framework is `{{FRAMEWORK_ROOT}}`. Read-only queries use `{{FRAMEWORK_ROOT}}/scripts/load.py` with `--workspace {{WORKSPACE_ROOT}}`.
