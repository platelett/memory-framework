#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True


FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FRAMEWORK_ROOT / "lib"))

from memory_framework.config import (  # noqa: E402
    WRITE_CONFIRMATION_KEY,
    WRITE_CONFIRMATION_MODES,
    resolve_write_confirmation,
    set_write_confirmation,
    unset_write_confirmation,
)
from memory_framework.errors import MemoryFrameworkError  # noqa: E402
from memory_framework.relabel import apply_relabel, prepare_relabel  # noqa: E402
from memory_framework.rendering import render_task_view  # noqa: E402
from memory_framework.migrations import migrate_record_ids
from memory_framework.stats import reset_usage_stats, summarize_usage_stats  # noqa: E402
from memory_framework.updates import submit_incremental_update  # noqa: E402
from memory_framework.validation import validate_workspace  # noqa: E402
from memory_framework.workspace import Workspace, discover_workspace, initialize_bank  # noqa: E402
from memory_framework.worktrees import (  # noqa: E402
    drop_practice_worktrees,
    ensure_practice_worktree,
    inspect_practice_worktrees,
    list_practice_worktrees,
    render_inspect_markdown,
    resolve_main_workspace,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate, render, update, and relabel workspace memory"
    )
    parser.add_argument("--workspace", type=Path, help="data workspace root, independent of framework installation")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create an empty protocol-3 data bank only")

    validate = commands.add_parser("validate", help="validate sources and annotation coverage")
    validate.add_argument(
        "--allow-pending",
        action="store_true",
        help="report pending/stale coverage without failing",
    )

    render = commands.add_parser("render", help="materialize a neutral normal-task view")
    render.add_argument("--task", required=True, help="standard or built-in task id")
    render.add_argument("--exclude-local", action="store_true")
    render.add_argument("--readonly", action="store_true", help="render a read-only view without bank writes")
    render.add_argument("--output", type=Path, default=None, help="explicit output file path (required with --readonly)")

    relabel = commands.add_parser("relabel", help="prepare or publish annotation proposals")
    relabel_commands = relabel.add_subparsers(dest="relabel_command", required=True)
    prepare = relabel_commands.add_parser("prepare", help="create a label-free corpus and proposal")
    prepare.add_argument("--scope", required=True, choices=("pending", "always", "task", "all"))
    prepare.add_argument("--task", help="standard task id for pending or task scope")
    prepare.add_argument("--sharing", required=True, choices=("shared", "local"))
    apply = relabel_commands.add_parser("apply", help="atomically apply a complete proposal")
    apply.add_argument("proposal", type=Path)

    records = commands.add_parser("records", help="maintain explicitly reviewed record identity migrations")
    record_commands = records.add_subparsers(dest="record_command", required=True)
    migrate = record_commands.add_parser("migrate", help="preserve labels while migrating record IDs")
    migrate.add_argument("plan", type=Path)

    update = commands.add_parser("update", help="submit an explicit incremental record update")
    update_commands = update.add_subparsers(dest="update_command", required=True)
    submit = update_commands.add_parser(
        "submit",
        help="validate and publish labels only for records listed in a submission",
    )
    submit.add_argument("submission", type=Path)

    config_cmd = commands.add_parser("config", help="inspect or update workspace memory configuration")
    config_commands = config_cmd.add_subparsers(dest="config_command", required=True)
    cfg_get = config_commands.add_parser("get", help="show effective workspace memory configuration")
    cfg_get.add_argument("--exclude-local", action="store_true")
    cfg_set = config_commands.add_parser("set", help="set a workspace memory configuration option")
    cfg_set.add_argument("key", choices=(WRITE_CONFIRMATION_KEY,))
    cfg_set.add_argument("value", choices=WRITE_CONFIRMATION_MODES)
    cfg_set.add_argument("--local", action="store_true", help="write to gitignored .memory/config.local.json")
    cfg_unset = config_commands.add_parser("unset", help="remove a workspace memory configuration override")
    cfg_unset.add_argument("key", choices=(WRITE_CONFIRMATION_KEY,))
    cfg_unset.add_argument("--local", action="store_true", help="clear from gitignored .memory/config.local.json")

    stats_cmd = commands.add_parser("stats", help="summarize passive memory load/reload/render usage statistics")
    stats_cmd.add_argument("--task", default=None, help="filter/annotate dispositions for a standard or built-in task id")
    stats_cmd.add_argument("--since-days", type=float, default=None, help="restrict summary to events within the last N days")
    stats_cmd.add_argument("--promote-threshold", type=int, default=3, help="load count threshold to flag lazy records for eager promotion")
    stats_cmd.add_argument("--exclude-local", action="store_true")
    stats_cmd.add_argument("--reset", action="store_true", help="clear local usage telemetry log (.memory/state/usage.jsonl)")

    wt_cmd = commands.add_parser("worktree", help="manage isolated practice memory worktrees for distillation")
    wt_commands = wt_cmd.add_subparsers(dest="worktree_command", required=True)
    wt_create = wt_commands.add_parser("create", help="create or attach a practice memory worktree")
    wt_create.add_argument("--id", dest="worktree_id", default=None, help="stable worktree ID (auto-generated if omitted)")
    wt_create.add_argument(
        "--write-confirmation",
        default="confirm-structural",
        choices=WRITE_CONFIRMATION_MODES,
        help="local write_confirmation policy inside the practice worktree (default: confirm-structural)",
    )
    wt_commands.add_parser("list", help="list active practice memory worktrees and delta counts")
    wt_inspect = wt_commands.add_parser("inspect", help="emit a zero-mutation distillation diff packet vs mainline")
    wt_inspect.add_argument("ids", nargs="*", help="optional worktree IDs to inspect (default: all)")
    wt_inspect.add_argument("--format", choices=("json", "markdown"), default="json")
    wt_drop = wt_commands.add_parser("drop", help="remove consumed practice memory worktrees and branches")
    wt_drop.add_argument("ids", nargs="+", help="worktree IDs to remove")
    wt_drop.add_argument("--force", action="store_true", help="discard even if unmerged memory deltas remain")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            root = discover_workspace(args.workspace, allow_missing=True)
            workspace = initialize_bank(root)
            print(json.dumps({"workspace": str(workspace.root), "protocol": workspace.bank_manifest}))
            return 0
        if args.command == "worktree":
            main_ws = resolve_main_workspace(args.workspace, framework_root=FRAMEWORK_ROOT)
            if args.worktree_command == "create":
                _, meta = ensure_practice_worktree(
                    main_ws,
                    args.worktree_id,
                    write_confirmation=args.write_confirmation,
                )
                print(json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True))
            elif args.worktree_command == "list":
                result = list_practice_worktrees(main_ws)
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            elif args.worktree_command == "inspect":
                packet = inspect_practice_worktrees(main_ws, args.ids or None)
                if args.format == "markdown":
                    sys.stdout.write(render_inspect_markdown(packet))
                else:
                    print(json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                result = drop_practice_worktrees(main_ws, args.ids, force=args.force)
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        workspace = Workspace(discover_workspace(args.workspace))
        if args.command == "validate":
            report = validate_workspace(workspace, require_complete=not args.allow_pending)
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "render":
            result = render_task_view(
                workspace,
                args.task,
                include_local=not args.exclude_local,
                output_path=args.output,
                write_manifest=(not args.readonly and args.output is None),
                session_mode="readonly" if args.readonly else None,
            )
            output = {
                "path": str(result["path"]),
                "metrics": result["metrics"],
                "maintenance": result["maintenance"],
            }
            print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "relabel":
            if args.relabel_command == "prepare":
                path = prepare_relabel(
                    workspace,
                    scope=args.scope,
                    sharing=args.sharing,
                    task_id=args.task,
                )
                print(path)
            else:
                result = apply_relabel(workspace, args.proposal)
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "records":
            result = migrate_record_ids(workspace, args.plan)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "config":
            sharing = "local" if getattr(args, "local", False) else "shared"
            if args.config_command == "get":
                result = resolve_write_confirmation(workspace, include_local=not args.exclude_local)
            elif args.config_command == "set":
                result = set_write_confirmation(workspace, args.value, sharing=sharing)
            else:
                result = unset_write_confirmation(workspace, sharing=sharing)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "stats":
            if args.reset:
                result = reset_usage_stats(workspace)
            else:
                result = summarize_usage_stats(
                    workspace,
                    task_id=args.task,
                    since_days=args.since_days,
                    promote_threshold=args.promote_threshold,
                    include_local=not args.exclude_local,
                )
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            result = submit_incremental_update(workspace, args.submission)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    except MemoryFrameworkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
