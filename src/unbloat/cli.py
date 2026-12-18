"""Command-line interface for Unbloat (`unbloat` / `python -m unbloat.cli`)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import __version__
from .mcp_server import run_mcp_server
from .scheduler import CacheAwareScheduler, PRICING_PRESETS
from .vault import UnbloatVault


def _parse_range(spec: str) -> tuple[int, int | None]:
    if "-" in spec:
        left, right = spec.split("-", 1)
        s = int(left.strip() or "1")
        e = int(right.strip()) if right.strip() else None
        return s, e
    s = int(spec.strip())
    return s, s + 79


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="unbloat",
        description="Unbloat: Lossless context-window folding & cache-aware token optimizer.",
    )
    p.add_argument("--version", action="version", version=f"unbloat {__version__}")
    p.add_argument("--dir", default=None, help="Override .unbloat vault directory.")
    sub = p.add_subparsers(dest="cmd", required=True)

    # fold
    p_fold = sub.add_parser("fold", help="Fold a file or stdin into the lossless vault.")
    p_fold.add_argument("file", nargs="?", default="-", help="File path to fold, or '-' for stdin.")
    p_fold.add_argument("--label", default=None, help="Display label / filename hint.")

    # run
    p_run = sub.add_parser("run", help="Run a command and automatically fold bulky stdout/stderr.")
    p_run.add_argument("--label", default=None, help="Optional label for command output.")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute (prefix with --).")

    # unfold
    p_unfold = sub.add_parser("unfold", help="Unfold exact 1-based verbatim lines from a slot.")
    p_unfold.add_argument("slot_id", help="Slot ID (e.g. s_1a2b3c4d).")
    p_unfold.add_argument("lines", nargs="?", default="1-80", help="Line span START-END (default 1-80).")

    # search
    p_search = sub.add_parser("search", help="Search verbatim lines inside a folded slot.")
    p_search.add_argument("slot_id", help="Slot ID.")
    p_search.add_argument("query", help="Regex or keyword query.")
    p_search.add_argument("-C", "--context", type=int, default=2, help="Context lines around hits.")

    # board
    p_board = sub.add_parser("board", help="Single-version Living Whiteboard for iterative drafts.")
    b_sub = p_board.add_subparsers(dest="board_cmd", required=True)
    b_set = b_sub.add_parser("set", help="Set/update a named whiteboard.")
    b_set.add_argument("name", help="Board name.")
    b_set.add_argument("file", nargs="?", default="-", help="File containing content, or '-' for stdin.")
    b_set.add_argument("--text", default=None, help="Inline text content instead of file/stdin.")
    b_set.add_argument("--note", default="", help="One-line revision note.")
    b_get = b_sub.add_parser("get", help="Read latest whiteboard state (or delta since a prior version).")
    b_get.add_argument("name", help="Board name.")
    b_get.add_argument("--since-version", type=int, default=None, help="Return diff since this version (last 3 kept).")
    b_sub.add_parser("list", help="List active whiteboards.")

    # branch
    p_br = sub.add_parser("branch", help="Clean-room quarantine for trial-and-error exploration.")
    br_sub = p_br.add_subparsers(dest="branch_cmd", required=True)
    br_start = br_sub.add_parser("start", help="Start an exploratory branch.")
    br_start.add_argument("name", help="Branch slug.")
    br_start.add_argument("goal", help="Exploration goal.")
    br_note = br_sub.add_parser("note", help="Log a failed or intermediate attempt.")
    br_note.add_argument("name", help="Branch slug.")
    br_note.add_argument("attempt", help="Attempt summary or error detail.")
    br_res = br_sub.add_parser("resolve", help="Collapse attempts into a single verified conclusion.")
    br_res.add_argument("name", help="Branch slug.")
    br_res.add_argument("conclusion", help="Verified finding/decision.")
    br_sub.add_parser("list", help="List tracked branches.")

    # checkpoint
    p_chk = sub.add_parser("checkpoint", help="Evaluate Cache-TTL Break-Even decision & handoff capsule.")
    p_chk.add_argument("--active-tokens", type=int, required=True, help="Current active context tokens.")
    p_chk.add_argument("--reclaimable-tokens", type=int, required=True, help="Foldable/dead tokens in chat.")
    p_chk.add_argument("--remaining-turns", type=int, default=8, help="Expected remaining turns.")
    p_chk.add_argument("--provider", choices=list(PRICING_PRESETS.keys()), default="anthropic-sonnet")

    # budget
    p_bud = sub.add_parser("budget", help="Report remaining context budget and recommended next action.")
    p_bud.add_argument("--window", type=int, required=True, help="Total context window size in tokens.")
    p_bud.add_argument("--used", type=int, required=True, help="Current active tokens used.")
    p_bud.add_argument("--remaining-turns", type=int, default=8, help="Expected remaining turns.")
    p_bud.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # stats
    p_st = sub.add_parser("stats", help="Display live Unbloat token savings telemetry.")
    p_st.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # prune
    p_prune = sub.add_parser("prune", help="Garbage-collect stale vault slots (bounds disk growth).")
    p_prune.add_argument("--max-age-days", type=float, default=None, help="Drop slots older than N days.")
    p_prune.add_argument("--keep-newest", type=int, default=None, help="Always keep the N newest slots.")
    p_prune.add_argument("--max-bytes", type=int, default=None, help="Drop oldest slots until total vault size is <= N bytes.")
    p_prune.add_argument("--dry-run", action="store_true", help="Report what would be deleted.")
    p_prune.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # mcp
    sub.add_parser("mcp", help="Launch the Unbloat stdio MCP server.")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "mcp":
        run_mcp_server(root_dir=args.dir)
        return 0

    vault = UnbloatVault(root_dir=args.dir)

    if args.cmd == "fold":
        if args.file == "-":
            content = sys.stdin.read()
            label = args.label or "stdin"
        else:
            fp = Path(args.file)
            content = fp.read_text(encoding="utf-8", errors="replace")
            label = args.label or fp.name
        res = vault.fold(content=content, label=label)
        print(res.rendered)
        return 0

    if args.cmd == "run":
        cmd_tokens = list(args.command)
        if cmd_tokens and cmd_tokens[0] == "--":
            cmd_tokens = cmd_tokens[1:]
        if not cmd_tokens:
            parser.error("Provide a command after `unbloat run -- <cmd>`")
        # Use the shell only when the command actually needs it; otherwise pass the
        # argv list through untouched so quoting and spaces survive verbatim.
        needs_shell = any(ch in " ".join(cmd_tokens) for ch in "|&;<>$`*?()")
        proc = subprocess.run(
            " ".join(cmd_tokens) if needs_shell else cmd_tokens,
            shell=needs_shell,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        combined = proc.stdout
        if proc.stderr:
            combined = (combined + "\n" if combined else "") + proc.stderr
        label = args.label or f"cmd:{cmd_tokens[0]}"
        res = vault.fold(content=combined, label=label)
        print(f"[exit={proc.returncode}]")
        if res.rendered:
            print(res.rendered)
        return proc.returncode

    if args.cmd == "unfold":
        s, e = _parse_range(args.lines)
        print(vault.unfold(args.slot_id, start_line=s, end_line=e))
        return 0

    if args.cmd == "search":
        print(vault.search(args.slot_id, query=args.query, context_lines=args.context))
        return 0

    if args.cmd == "board":
        if args.board_cmd == "list":
            print(json.dumps(vault.list_boards(), indent=2))
            return 0
        if args.board_cmd == "get":
            print(vault.board_get(args.name, since_version=args.since_version))
            return 0
        if args.board_cmd == "set":
            if args.text is not None:
                txt = args.text
            elif args.file == "-":
                txt = sys.stdin.read()
            else:
                txt = Path(args.file).read_text(encoding="utf-8", errors="replace")
            info = vault.board_set(args.name, content=txt, note=args.note)
            print(info["receipt"])
            return 0

    if args.cmd == "branch":
        if args.branch_cmd == "list":
            print(json.dumps(vault.list_branches(), indent=2))
            return 0
        if args.branch_cmd == "start":
            print(vault.branch_start(args.name, goal=args.goal))
            return 0
        if args.branch_cmd == "note":
            print(vault.branch_note(args.name, attempt=args.attempt))
            return 0
        if args.branch_cmd == "resolve":
            res = vault.branch_resolve(args.name, conclusion=args.conclusion)
            print(res["summary"])
            return 0

    if args.cmd == "checkpoint":
        sched = CacheAwareScheduler(args.provider)
        out = sched.evaluate_from_vault(
            vault=vault,
            active_context_tokens=args.active_tokens,
            reclaimable_tokens=args.reclaimable_tokens,
            expected_remaining_turns=args.remaining_turns,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "budget":
        out = vault.budget(
            window_tokens=args.window,
            used_tokens=args.used,
            expected_remaining_turns=args.remaining_turns,
        )
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(
                f"Unbloat Budget [{out['status']}] -> {out['recommended_action']}\n"
                f"  Context : {out['used_tokens']:,} / {out['window_tokens']:,} tok "
                f"({out['used_pct']:.1f}% used, {out['remaining_tokens']:,} remaining)\n"
                f"  Per-Fold: <= {out['per_fold_digest_budget']} tok/digest "
                f"(over {out['expected_remaining_turns']} remaining turns)\n"
                f"  Vault   : {out['vault_bytes'] / 1024:.0f} KiB"
                + (f" / {out['max_vault_bytes'] / (1024 * 1024):.0f} MiB ({out['vault_used_pct']:.1f}%)" if out["max_vault_bytes"] else " (auto-prune off)")
            )
        return 0

    if args.cmd == "prune":
        out = vault.prune(
            max_age_days=args.max_age_days,
            keep_newest=args.keep_newest,
            max_bytes=args.max_bytes,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(
                f"Unbloat prune{' (dry run)' if out['dry_run'] else ''}: "
                f"{out['slots_removed']} of {out['slots_before']} slots removed, "
                f"{out['slots_remaining']} kept, {out['bytes_freed'] / 1024:.0f} KiB freed"
            )
        return 0

    if args.cmd == "stats":
        st = vault.stats()
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            print(
                f"Unbloat Savings Report ({st['tokenizer']})\n"
                f"  Vault Directory          : {st['vault_dir']}\n"
                f"  Folds / Unfolds / Search : {st['folds_count']} / {st['unfolds_count']} / {st['searches_count']}\n"
                f"  Active Boards / Branches : {st['active_boards']} / {st['branches_tracked']}\n"
                f"  Baseline Equivalent Tok  : {st['total_baseline_equivalent_tokens']:,}\n"
                f"  Unbloat Active Footprint : {st['total_unbloat_footprint_tokens']:,}\n"
                f"  Net Input Tokens Saved   : {st['total_net_tokens_saved']:,} (-{st['net_reduction_pct']:.1f}%)\n"
                f"  Vault On Disk            : {st['vault_bytes'] / 1024:.0f} KiB ({st['slots_stored']} slots)\n"
                f"  Idle Since Last Turn     : {st['seconds_since_last_turn']}s"
            )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
