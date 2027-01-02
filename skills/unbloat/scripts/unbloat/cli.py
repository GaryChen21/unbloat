"""Command-line interface for Unbloat (`unbloat` / `python -m unbloat.cli`)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

from . import __version__
from .api_proxy import (
    DEFAULT_API_PROXY_HOST,
    DEFAULT_API_PROXY_PORT,
    DEFAULT_API_PROXY_THRESHOLD,
    DEFAULT_API_PROXY_TTL,
    run_api_proxy,
)
from .audit import audit_transcripts, discover_default_transcripts, format_audit_card, format_audit_report
from .config import PRESET_ALIASES, load_config, render_starter_config
from .errors import UnbloatError
from .hooks import (
    DEFAULT_HOOK_THRESHOLD_TOKENS,
    MAX_HOOK_STDIN_BYTES,
    handle_post_tool,
    handle_pre_tool_bash,
    render_hook_snippet,
)
from .mcp_server import run_mcp_server
from .onboarding import (
    SUPPORTED_SETUP_CLIENTS,
    format_doctor_report,
    format_setup_report,
    run_doctor,
    run_setup,
)
from .proxy import DEFAULT_PROXY_THRESHOLD_TOKENS, run_mcp_proxy
from .scheduler import CacheAwareScheduler, PRICING_PRESETS
from .vault import DEFAULT_FOCUS_MAX_LINES, UnbloatVault, dumps_utf8_safe, redact_secrets_text, resolve_vault_dir



def _prepare_run_command(tokens: list[str]) -> tuple[list[str], str | None]:
    """Decide how to exec a user command without ever re-joining argv.

    Rules (each one exists because the naive version broke):
    * ONE token containing shell syntax (`"pytest -q | tail -20"`) -> hand that exact
      string to the shell. The user wrote a shell line, so shell semantics are theirs.
    * Several tokens -> NEVER `" ".join(argv)`: that destroys quoting and re-parses
      arguments (`--grep "a b"` becomes two args, `$(...)` becomes a command). Pass the
      argv list through untouched.
    * Windows: `npm`, `npx`, `jest`, `tsc` are `npm.cmd` shims; `shell=False` raises
      WinError 2 on them. Resolve with `shutil.which` and run `.cmd`/`.bat` via `cmd /c`.
    """
    import re as _re
    import sys as _sys

    if len(tokens) == 1 and _re.search(r"[|&;<>$`()\n]", tokens[0]):
        return [], tokens[0]
    if _sys.platform == "win32" and tokens:
        resolved = shutil.which(tokens[0])
        if resolved and resolved.lower().endswith((".cmd", ".bat")):
            return ["cmd", "/c", *tokens], None
    return tokens, None


def _read_stdin_text() -> str:
    """Read stdin without newline translation, which silently dropped every CR of a CRLF payload."""
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is None:
        return sys.stdin.read()
    return buffer.read().decode("utf-8", errors="replace")


def _emit(text: str) -> None:
    """Print text whose CRLF line ends survived ingestion.

    A Windows console stream writes CRLF for every LF, so an existing CRLF would become CR CR LF.
    """
    print(text.replace("\r\n", "\n") if os.linesep == "\r\n" else text)


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill a command and everything it started.

    Killing only the direct child leaves the real work running behind `cmd /c`, a `.cmd` shim or
    `sh -c`, and its open pipe kept `unbloat run --timeout` waiting until it finished by itself.
    """
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session made the child a group leader
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_captured(command: list[str] | str, timeout: float | None) -> tuple[int, bytes, bytes, bool]:
    """Run a command and return `(returncode, stdout, stderr, timed_out)` as raw bytes."""
    proc = subprocess.Popen(
        command,
        shell=isinstance(command, str),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=sys.platform != "win32",
    )
    chunks: tuple[list[bytes], list[bytes]] = ([], [])

    def drain(stream: IO[bytes], sink: list[bytes]) -> None:
        try:
            while data := stream.read1(65536):  # type: ignore[attr-defined]
                sink.append(data)
        except (OSError, ValueError):
            pass

    readers = [
        threading.Thread(target=drain, args=(stream, sink), daemon=True)
        for stream, sink in zip((proc.stdout, proc.stderr), chunks)
    ]
    for reader in readers:
        reader.start()
    deadline = None if timeout is None else time.monotonic() + timeout
    timed_out = False
    try:
        try:
            for reader in readers:
                # Short waits keep Ctrl+C responsive on Windows, where a blocking join ignores it.
                while reader.is_alive() and (deadline is None or time.monotonic() < deadline):
                    reader.join(0.2 if deadline is None else max(0.0, min(0.2, deadline - time.monotonic())))
                timed_out = timed_out or reader.is_alive()
            if not timed_out:
                try:
                    proc.wait(None if deadline is None else max(0.05, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
        except BaseException:
            _kill_process_tree(proc)
            for reader in readers:
                reader.join(0.5)
            raise
        if timed_out:
            _kill_process_tree(proc)
            for reader in readers:
                reader.join(1.0)
            try:
                proc.wait(1.0)
            except subprocess.TimeoutExpired:
                pass
    finally:
        # Only close a pipe once its reader thread has exited; closing a BufferedReader while
        # another thread is blocked inside read1() deadlocks on the stream's internal lock.
        for stream, reader in zip((proc.stdout, proc.stderr), readers):
            if stream is not None and not reader.is_alive():
                try:
                    stream.close()
                except OSError:
                    pass
    return proc.returncode or 0, b"".join(chunks[0]), b"".join(chunks[1]), timed_out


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
    p.add_argument("--config", default=None, help="Explicit path to .unbloat.toml configuration file.")
    sub = p.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="Create a starter .unbloat.toml configuration file in the current directory.")
    p_init.add_argument(
        "--preset",
        choices=list(PRESET_ALIASES.keys()),
        default="default",
        help="Built-in domain preset (default, web3/onchain, k8s, security).",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing .unbloat.toml file.")

    # fold
    p_fold = sub.add_parser("fold", help="Fold a file or stdin into the lossless vault.")
    p_fold.add_argument("file", nargs="?", default="-", help="File path to fold, or '-' for stdin.")
    p_fold.add_argument("--label", default=None, help="Display label / filename hint.")
    p_fold.add_argument("--budget", type=int, default=None, help="Optional digest token ceiling.")
    p_fold.add_argument("--focus", default=None, help="Regex/keyword to inline matching verbatim snippets in one shot.")
    p_fold.add_argument("--focus-context", type=int, default=3, help="Context lines around each --focus match.")
    p_fold.add_argument(
        "--focus-max-lines",
        type=int,
        default=DEFAULT_FOCUS_MAX_LINES,
        help="Maximum lines inlined by --focus (default 40).",
    )
    p_fold.add_argument(
        "--redact",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable (--no-redact) API/private key redaction before writing to vault.",
    )
    p_fold.add_argument(
        "--preserve-field",
        action="append",
        dest="preserve_fields",
        default=None,
        help="Repeatable field name (JSON key or log key=value) whose full value is preserved verbatim.",
    )
    p_fold.add_argument(
        "--preserve-pattern",
        action="append",
        dest="preserve_patterns",
        default=None,
        help="Repeatable regex pattern whose full matched values are preserved verbatim.",
    )

    # run
    p_run = sub.add_parser("run", help="Run a command and automatically fold bulky stdout/stderr.")
    p_run.add_argument("--label", default=None, help="Optional label for command output.")
    p_run.add_argument("--budget", type=int, default=None, help="Optional digest token ceiling.")
    p_run.add_argument("--focus", default=None, help="Regex/keyword to inline matching lines from command output.")
    p_run.add_argument("--focus-context", type=int, default=3, help="Context lines around each --focus match.")
    p_run.add_argument(
        "--focus-max-lines",
        type=int,
        default=DEFAULT_FOCUS_MAX_LINES,
        help="Maximum lines inlined by --focus (default 40).",
    )
    p_run.add_argument(
        "--redact",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable (--no-redact) API/private key redaction before writing to vault.",
    )
    p_run.add_argument(
        "--preserve-field",
        action="append",
        dest="preserve_fields",
        default=None,
        help="Repeatable field name (JSON key or log key=value) whose full value is preserved verbatim.",
    )
    p_run.add_argument(
        "--preserve-pattern",
        action="append",
        dest="preserve_patterns",
        default=None,
        help="Repeatable regex pattern whose full matched values are preserved verbatim.",
    )
    p_run.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Command timeout in seconds (default 300; <=0 disables).",
    )
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute (prefix with --).")

    # unfold
    p_unfold = sub.add_parser("unfold", help="Unfold exact 1-based verbatim lines from a slot.")
    p_unfold.add_argument("slot_id", help="Slot ID (e.g. s_1a2b3c4d).")
    p_unfold.add_argument("lines", nargs="?", default="1-80", help="Line span(s) START-END, comma-separated (default 1-80).")
    p_unfold.add_argument("--chars", default=None, help="Optional 0-based char slice START-END for ultra-long lines.")

    # search
    p_search = sub.add_parser("search", help="Search verbatim lines inside a folded slot.")
    p_search.add_argument("slot_id", help="Slot ID.")
    p_search.add_argument("query", help="Regex or keyword query.")
    p_search.add_argument("-C", "--context", type=int, default=2, help="Context lines around hits.")

    # restore
    p_restore = sub.add_parser("restore", help="Reconstruct the exact byte-for-byte UTF-8 text of a slot.")
    p_restore.add_argument("slot_id", help="Slot ID (e.g. s_1a2b3c4d).")
    p_restore.add_argument("-o", "--output", default=None, help="Write restored bytes to file instead of stdout.")

    # board
    p_board = sub.add_parser("board", help="Single-version Living Whiteboard for iterative drafts.")
    b_sub = p_board.add_subparsers(dest="board_cmd", required=True)
    b_set = b_sub.add_parser("set", help="Set/update a named whiteboard.")
    b_set.add_argument("name", help="Board name.")
    b_set.add_argument("file", nargs="?", default="-", help="File containing content, or '-' for stdin.")
    b_set.add_argument("--text", default=None, help="Inline text content instead of file/stdin.")
    b_set.add_argument("--note", default="", help="One-line revision note.")
    b_patch = b_sub.add_parser("patch", help="Patch a whiteboard via targeted text replacement.")
    b_patch.add_argument("name", help="Board name.")
    b_patch.add_argument("--old", required=True, help="Exact existing snippet to replace.")
    b_patch.add_argument("--new", required=True, help="Replacement text.")
    b_patch.add_argument("--all", dest="replace_all", action="store_true", help="Replace all occurrences.")
    b_patch.add_argument("--note", default="", help="One-line revision note.")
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
    p_bud.add_argument("--provider", choices=list(PRICING_PRESETS.keys()), default=None, help="Optional provider TTL preset.")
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

    # mcp-proxy (with legacy `proxy` alias)
    p_proxy = sub.add_parser(
        "mcp-proxy",
        aliases=["proxy"],
        help="Wrap any stdio MCP server and auto-fold bulky tool responses.",
    )
    p_proxy.add_argument("--threshold", type=int, default=DEFAULT_PROXY_THRESHOLD_TOKENS, help="Min tokens before folding (default 400).")
    p_proxy.add_argument("--passthrough", default="", help="Comma-separated downstream tool names to never fold.")
    p_proxy.add_argument("--label", default=None, help="Optional server label prefix for folded slots.")
    p_proxy.add_argument("--tool-prefix", default="", help="Optional prefix for injected unbloat_unfold/search/stats tools.")
    p_proxy.add_argument("command", nargs=argparse.REMAINDER, help="Downstream MCP server command (prefix with --).")

    # api-proxy
    p_ap = sub.add_parser("api-proxy", help="Run a cache-TTL-aware HTTP reverse proxy for OpenAI/Anthropic APIs.")
    p_ap.add_argument("--upstream", default="https://api.anthropic.com", help="Upstream API base URL.")
    p_ap.add_argument("--host", default=DEFAULT_API_PROXY_HOST, help="Bind host (default 127.0.0.1).")
    p_ap.add_argument("--port", type=int, default=DEFAULT_API_PROXY_PORT, help="Bind port (default 8787).")
    p_ap.add_argument("--mode", choices=["cache-safe", "aggressive", "observe"], default="cache-safe")
    p_ap.add_argument("--threshold", type=int, default=DEFAULT_API_PROXY_THRESHOLD, help="Min tokens before folding (default 400).")
    p_ap.add_argument("--ttl", type=int, default=DEFAULT_API_PROXY_TTL, help="Prompt-cache TTL in seconds (default 300).")

    # hook
    p_hook = sub.add_parser("hook", help="Zero-touch PreToolUse/PostToolUse hook handlers and config snippets.")
    h_sub = p_hook.add_subparsers(dest="hook_cmd", required=True)
    h_pre = h_sub.add_parser("pre-tool", help="Read PreToolUse JSON on stdin; wrap bulky Bash commands.")
    h_pre.add_argument("--runner", default="unbloat", help="Command prefix used to invoke unbloat.")
    h_post = h_sub.add_parser("post-tool", help="Read PostToolUse JSON on stdin; fold bulky MCP responses.")
    h_post.add_argument("--threshold", type=int, default=DEFAULT_HOOK_THRESHOLD_TOKENS, help="Min tokens before folding.")
    h_snip = h_sub.add_parser("snippet", help="Print ready-to-paste JSON hook or MCP proxy config.")
    h_snip.add_argument("--client", choices=["claude-code", "mcp-proxy"], default="claude-code")
    h_snip.add_argument("--runner", default="unbloat", help="Command prefix used to invoke unbloat.")

    # audit
    p_audit = sub.add_parser("audit", help="Offline session bloat & prompt-cache waste auditor for local agent transcripts.")
    p_audit.add_argument(
        "paths",
        nargs="*",
        help="Transcript files/dirs or Hermes state.db. Default: auto-discover Claude Code, Antigravity, Codex, Hermes.",
    )
    p_audit.add_argument(
        "--provider",
        choices=["auto", *PRICING_PRESETS.keys()],
        default="auto",
        help="Pricing preset (default: auto-detect from session model).",
    )
    p_audit.add_argument("--threshold", type=int, default=400, help="Min tokens for an item to count as foldable.")
    p_audit.add_argument("--top", type=int, default=5, help="Number of top bloat bombs to list.")
    p_audit.add_argument("--limit", type=int, default=25, help="Max transcripts when scanning default directory.")
    p_audit.add_argument(
        "--card",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Render shareable terminal card (default: auto on interactive TTY; --no-card for plain report).",
    )
    p_audit.add_argument("--no-color", action="store_true", help="Disable ANSI colors in terminal card output.")
    p_audit.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # doctor
    p_doc = sub.add_parser("doctor", help="Read-only diagnostics for runtime, vault, .unbloat.toml, and MCP clients.")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # setup
    p_setup = sub.add_parser(
        "setup",
        help="Preview (dry-run) or safely install/remove Unbloat MCP config for an AI coding client.",
    )
    p_setup.add_argument(
        "--client",
        choices=list(SUPPORTED_SETUP_CLIENTS),
        required=True,
        help="Target AI coding client (or 'generic' to print a standard JSON snippet).",
    )
    p_setup.add_argument(
        "--apply",
        action="store_true",
        help="Write changes atomically (with backup). Without --apply, runs as a safe dry-run preview.",
    )
    p_setup.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove only the 'unbloat' MCP entry while keeping all other servers intact.",
    )
    p_setup.add_argument(
        "--command",
        dest="command_mode",
        choices=["python", "unbloat"],
        default="python",
        help="Executable style for MCP entry ('python' -> python -m unbloat.cli mcp, or 'unbloat' -> unbloat mcp).",
    )
    p_setup.add_argument(
        "--config-path",
        default=None,
        help="Override target client configuration file path.",
    )

    # Accept `--dir` and `--config` after the subcommand too: it used to work only before it, and
    # `unbloat fold --dir X file` swallowed the file path into "unrecognized arguments".
    for _sp in set(sub.choices.values()):
        if not any(a.dest == "dir" for a in _sp._actions):
            _sp.add_argument("--dir", default=argparse.SUPPRESS, help="Override .unbloat vault directory.")
        if not any(a.dest == "config" for a in _sp._actions):
            _sp.add_argument("--config", default=argparse.SUPPRESS, help="Explicit path to .unbloat.toml.")
    return p


def main(argv: list[str] | None = None) -> int:
    # stdin/stderr too: piped UTF-8 into `fold` was decoded with the Windows locale codec
    # (cp1252), so non-ASCII payloads were stored corrupted while stdout looked fine.
    for stream in (sys.stdout, sys.stdin, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    try:
        return _run(argv)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        # Usage and environment errors are not crashes: print one line, exit 2.
        detail = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"unbloat: error: {detail}", file=sys.stderr)
        return 2


def _run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_arg = getattr(args, "config", None)

    if args.cmd == "init":
        target_cfg = Path(cfg_arg).expanduser() if cfg_arg else (Path.cwd() / ".unbloat.toml")
        if target_cfg.exists() and not args.force:
            raise UnbloatError(
                f"Config file '{target_cfg}' already exists; pass --force to overwrite."
            )
        rendered = render_starter_config(preset=args.preset)
        target_cfg.parent.mkdir(parents=True, exist_ok=True)
        target_cfg.write_text(rendered, encoding="utf-8")
        print(f"Created {target_cfg} (preset={args.preset})")
        return 0

    if args.cmd == "doctor":
        doc_report = run_doctor(vault_dir=args.dir, config_path=cfg_arg)
        print(json.dumps(doc_report, indent=2) if args.json else format_doctor_report(doc_report))
        return int(doc_report["exit_code"])

    if args.cmd == "setup":
        setup_res = run_setup(
            client=args.client,
            apply=bool(args.apply),
            uninstall=bool(args.uninstall),
            command_mode=args.command_mode,
            config_path=args.config_path,
            vault_dir=args.dir,
        )
        print(format_setup_report(setup_res))
        return 0

    if args.cmd == "hook":
        if args.hook_cmd == "snippet":
            print(render_hook_snippet(client=args.client, runner=args.runner))
            return 0
        # Live PreToolUse / PostToolUse hooks must ALWAYS fail-open (exit 0, no stderr crash)
        # even on oversized stdin or a malformed .unbloat.toml in the current directory.
        try:
            in_buf = getattr(sys.stdin, "buffer", None)
            if in_buf is not None:
                raw_bytes = in_buf.read(MAX_HOOK_STDIN_BYTES + 1)
                if isinstance(raw_bytes, str):
                    raw_bytes = raw_bytes.encode("utf-8", errors="replace")
                if len(raw_bytes) > MAX_HOOK_STDIN_BYTES:
                    return 0
                raw_in = raw_bytes.decode("utf-8", errors="replace").strip()
            else:
                raw_txt = sys.stdin.read(MAX_HOOK_STDIN_BYTES + 1)
                if len(raw_txt) > MAX_HOOK_STDIN_BYTES:
                    return 0
                raw_in = raw_txt.strip()
            if not raw_in:
                return 0
            payload = json.loads(raw_in)
            if not isinstance(payload, dict):
                return 0
            if args.hook_cmd == "pre-tool":
                out = handle_pre_tool_bash(payload, runner=args.runner)
            else:
                try:
                    hook_cfg = load_config(config_path=cfg_arg)
                except Exception:
                    hook_cfg = None
                vault = UnbloatVault(root_dir=args.dir, config=hook_cfg)
                out = handle_post_tool(payload, vault=vault, threshold_tokens=args.threshold)
            if out is not None:
                print(json.dumps(out, ensure_ascii=False))
        except Exception:
            return 0
        return 0

    cfg = load_config(config_path=cfg_arg)

    if args.cmd == "mcp":
        run_mcp_server(root_dir=args.dir, config=cfg)
        return 0

    if args.cmd in ("mcp-proxy", "proxy"):
        cmd_tokens = list(args.command)
        if cmd_tokens and cmd_tokens[0] == "--":
            cmd_tokens = cmd_tokens[1:]
        if not cmd_tokens:
            parser.error("Provide a downstream MCP server command after `unbloat mcp-proxy -- <cmd>`")
        passthrough = {t.strip() for t in args.passthrough.split(",") if t.strip()}
        return run_mcp_proxy(
            command=cmd_tokens,
            root_dir=args.dir,
            threshold_tokens=args.threshold,
            passthrough_tools=passthrough,
            server_label=args.label,
            tool_prefix=args.tool_prefix,
        )

    if args.cmd == "api-proxy":
        return run_api_proxy(
            host=args.host,
            port=args.port,
            upstream=args.upstream,
            root_dir=args.dir,
            threshold_tokens=args.threshold,
            mode=args.mode,
            ttl_seconds=args.ttl,
        )

    if args.cmd == "audit":
        targets: list[Path] = []
        if args.paths:
            for raw_p in args.paths:
                p = Path(raw_p).expanduser()
                if p.is_dir():
                    # Directories are passed through: audit groups multi-file sessions
                    # (e.g. Antigravity transcript chunks) and skips transcript_full mirrors.
                    targets.append(p)
                elif p.is_file():
                    targets.append(p)
        else:
            targets = discover_default_transcripts(limit=args.limit)
        vault_dir = resolve_vault_dir(args.dir)
        report = audit_transcripts(
            targets,
            provider=args.provider,
            threshold_tokens=args.threshold,
            top_n=args.top,
            vault_dir=vault_dir,
        )
        if args.json:
            print(json.dumps(report, indent=2))
            return 0
        isatty_fn = getattr(sys.stdout, "isatty", None)
        is_tty = bool(isatty_fn and isatty_fn())
        use_card = is_tty if args.card is None else bool(args.card)
        if use_card:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            try:
                "╭─╮│├┤╰╯█░·".encode(enc)
                unicode_ok = True
            except (UnicodeEncodeError, LookupError):
                unicode_ok = False
            use_color = (
                is_tty
                and not bool(args.no_color)
                and not bool(os.environ.get("NO_COLOR"))
                and os.environ.get("TERM", "") != "dumb"
            )
            print(format_audit_card(report, color=use_color, unicode_box=unicode_ok))
        else:
            print(format_audit_report(report))
        return 0

    vault = UnbloatVault(root_dir=args.dir, config=cfg)

    if args.cmd == "fold":
        if args.file == "-":
            content = _read_stdin_text()
            res = vault.fold(
                content=content,
                label=args.label or "stdin",
                budget_tokens=args.budget,
                focus=args.focus,
                focus_context=args.focus_context,
                focus_max_lines=args.focus_max_lines,
                redact_secrets=args.redact,
                preserve_fields=args.preserve_fields,
                preserve_patterns=args.preserve_patterns,
            )
        else:
            res = vault.fold_file(
                path=args.file,
                label=args.label,
                budget_tokens=args.budget,
                focus=args.focus,
                focus_context=args.focus_context,
                focus_max_lines=args.focus_max_lines,
                redact_secrets=args.redact,
                preserve_fields=args.preserve_fields,
                preserve_patterns=args.preserve_patterns,
            )
        _emit(res.rendered)
        return 0

    if args.cmd == "run":
        cmd_tokens = list(args.command)
        if cmd_tokens and cmd_tokens[0] == "--":
            cmd_tokens = cmd_tokens[1:]
        if not cmd_tokens:
            parser.error("Provide a command after `unbloat run -- <cmd>`")
        try:
            if args.preserve_fields:
                UnbloatVault._validate_preserve_fields(
                    list(dict.fromkeys([*vault.default_preserve_fields, *args.preserve_fields]))
                )
            if args.preserve_patterns:
                UnbloatVault._validate_preserve_patterns(
                    list(dict.fromkeys([*vault.default_preserve_patterns, *args.preserve_patterns]))
                )
        except ValueError as exc:
            print(f"unbloat error: {exc}", file=sys.stderr)
            return 2
        argv_list, shell_cmd = _prepare_run_command(cmd_tokens)
        timeout_val = args.timeout if (args.timeout is not None and args.timeout > 0) else None
        code, out_bytes, err_bytes, timed_out = _run_captured(
            shell_cmd if shell_cmd is not None else argv_list, timeout_val
        )
        combined = out_bytes.decode("utf-8", errors="replace")
        if err_bytes:
            combined = (combined + "\n" if combined else "") + err_bytes.decode("utf-8", errors="replace")
        do_redact = vault.redact_secrets if args.redact is None else bool(args.redact)
        if do_redact:
            # Before any branch below: the timeout and too-large paths print output directly.
            combined, _ = redact_secrets_text(combined)
        if timed_out:
            print("[exit=124]")
            print(f"[unbloat: command timed out after {args.timeout:g}s]")
            if combined:
                _emit("\n".join(combined.split("\n")[-200:]))
            return 124
        label = args.label or f"cmd:{cmd_tokens[0]}"
        print(f"[exit={code}]")
        try:
            res = vault.fold(
                content=combined,
                label=label,
                budget_tokens=args.budget,
                focus=args.focus,
                focus_context=args.focus_context,
                focus_max_lines=args.focus_max_lines,
                redact_secrets=args.redact,
                preserve_fields=args.preserve_fields,
                preserve_patterns=args.preserve_patterns,
            )
        except ValueError as exc:
            # Folding is best-effort: a build that succeeded must not exit 1 because its
            # output was too large to fold. Fall back to a bounded tail.
            tail = "\n".join(combined.split("\n")[-200:])
            print(f"[unbloat: not folded ({exc}); showing last 200 lines verbatim]")
            if tail:
                _emit(tail)
            return code
        if res.rendered:
            _emit(res.rendered)
        return code

    if args.cmd == "unfold":
        cs = ce = None
        if args.chars:
            if "-" in args.chars:
                l_c, r_c = args.chars.split("-", 1)
                cs = int(l_c.strip() or "0")
                ce = int(r_c.strip()) if r_c.strip() else None
            else:
                cs = int(args.chars.strip())
        parts = [p.strip() for p in args.lines.split(",") if p.strip()]
        if len(parts) > 1:
            if cs is not None or ce is not None:
                raise UnbloatError("--chars applies to a single range; pass one START-END span.")
            parsed = [_parse_range(p) for p in parts]
            print(vault.unfold_ranges(args.slot_id, parsed))
        else:
            s, e = _parse_range(args.lines)
            print(vault.unfold(args.slot_id, start_line=s, end_line=e, char_start=cs, char_end=ce))
        return 0

    if args.cmd == "search":
        print(vault.search(args.slot_id, query=args.query, context_lines=args.context))
        return 0

    if args.cmd == "restore":
        restored = vault.restore(args.slot_id)
        raw = restored.encode("utf-8", errors="surrogatepass")
        if args.output:
            Path(args.output).write_bytes(raw)
        else:
            buf = getattr(sys.stdout, "buffer", None)
            if buf is not None:
                buf.write(raw)
                buf.flush()
            else:
                sys.stdout.write(restored)
        return 0

    if args.cmd == "board":
        if args.board_cmd == "list":
            print(dumps_utf8_safe(vault.list_boards(), indent=2))
            return 0
        if args.board_cmd == "get":
            _emit(vault.board_get(args.name, since_version=args.since_version))
            return 0
        if args.board_cmd == "patch":
            info = vault.board_patch(
                args.name,
                old_text=args.old,
                new_text=args.new,
                note=args.note,
                replace_all=args.replace_all,
            )
            print(info["receipt"])
            return 0
        if args.board_cmd == "set":
            if args.text is not None:
                txt = args.text
            elif args.file == "-":
                txt = _read_stdin_text()
            else:
                txt = Path(args.file).read_bytes().decode("utf-8", errors="replace")
            info = vault.board_set(args.name, content=txt, note=args.note)
            print(info["receipt"])
            return 0

    if args.cmd == "branch":
        if args.branch_cmd == "list":
            print(dumps_utf8_safe(vault.list_branches(), indent=2))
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
            provider=args.provider,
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
