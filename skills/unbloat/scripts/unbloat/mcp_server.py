"""Zero-dependency Stdio Model Context Protocol (MCP) Server for Unbloat.

Compatible with Antigravity, Claude Code, Claude Desktop, Cursor, Windsurf, Codex,
VS Code Copilot, Cline, and any MCP client speaking JSON-RPC 2.0 over stdio.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import __version__
from .scheduler import CacheAwareScheduler, PRICING_PRESETS
from .vault import UnbloatVault

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "unbloat_fold",
        "description": (
            "Losslessly fold a file on disk (`path`, preferred for true zero-ingress so raw text never enters "
            "tool-call arguments) or inline `content` into the Unbloat vault. Returns a compact line-indexed "
            "structural X-Ray map while preserving 100% of raw lines for on-demand retrieval via unbloat_unfold. "
            "Pass optional `focus` (regex/keyword) to inline matching verbatim snippets in the same round-trip."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to read and fold directly from disk (preferred: keeps raw payload out of chat history)."},
                "content": {"type": "string", "description": "Raw inline payload to fold when no file exists on disk."},
                "label": {"type": "string", "description": "Source filename, command, or label (defaults to basename when `path` is set). Re-folding the same label emits a DELTA digest."},
                "budget_tokens": {"type": "integer", "description": "Optional hard ceiling for the returned digest; the outline shrinks to fit."},
                "focus": {"type": "string", "description": "Optional regex/keyword to auto-inline matching verbatim line windows in this same response (eliminates a second unfold round-trip)."},
                "focus_context": {"type": "integer", "description": "Context lines around each `focus` match (default 3).", "default": 3},
                "focus_max_lines": {"type": "integer", "description": "Max total lines inlined by `focus` (default 40).", "default": 40},
            },
        },
    },
    {
        "name": "unbloat_unfold",
        "description": (
            "Retrieve exact 1-based verbatim lines from a folded Unbloat slot without loading the entire file. "
            "Pass `start_line`/`end_line` for one span, or `ranges` (e.g. [[10,25],[180,210]]) to fetch multiple "
            "non-contiguous spans in a single round-trip (bounded by 500 total lines)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "Vault slot ID (e.g. 's_a1b2c3d4')."},
                "start_line": {"type": "integer", "description": "1-based start line (inclusive).", "default": 1},
                "end_line": {"type": "integer", "description": "1-based end line (inclusive). Defaults to start_line + 79."},
                "ranges": {
                    "type": "array",
                    "description": "Optional list of [start_line, end_line] pairs to fetch multiple non-contiguous spans in one call.",
                    "items": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 1,
                        "maxItems": 2,
                    },
                },
            },
            "required": ["slot_id"],
        },
    },
    {
        "name": "unbloat_search",
        "description": "Search verbatim text inside a folded Unbloat slot by regex or keyword and return matching line windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "Vault slot ID (e.g. 's_a1b2c3d4')."},
                "query": {"type": "string", "description": "Regex or case-insensitive substring to locate."},
                "context_lines": {"type": "integer", "description": "Lines of surrounding context per hit.", "default": 2},
            },
            "required": ["slot_id", "query"],
        },
    },
    {
        "name": "unbloat_board",
        "description": (
            "Manage Single-Version Living Whiteboards (`set`, `patch`, `get`, `list`) for iterative drafts, "
            "plans, or specs. Prefer `path` (for `set`) or `patch` (targeted replacement) so full drafts do "
            "not get re-sent in tool-call arguments."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "patch", "get", "list"]},
                "name": {"type": "string", "description": "Board identifier (required for 'set', 'patch', and 'get')."},
                "path": {"type": "string", "description": "For 'set': read full artifact directly from disk (preferred over `content`)."},
                "content": {"type": "string", "description": "For 'set': latest full artifact content when not on disk."},
                "old_text": {"type": "string", "description": "For 'patch': exact existing text snippet to replace."},
                "new_text": {"type": "string", "description": "For 'patch': replacement text."},
                "replace_all": {"type": "boolean", "description": "For 'patch': replace all occurrences of `old_text`.", "default": False},
                "note": {"type": "string", "description": "Optional one-line revision summary."},
                "since_version": {"type": "integer", "description": "For 'get': return only the diff since this version (last 3 prior generations retained; falls back to full state if older or larger)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "unbloat_branch",
        "description": (
            "Quarantine exploratory trial-and-error attempts (`start`, `note`, `resolve`, `list`) outside primary "
            "context and collapse failed hypotheses into one verified conclusion."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "note", "resolve", "list"]},
                "name": {"type": "string", "description": "Branch slug (e.g. 'fix-db-timeout')."},
                "text": {"type": "string", "description": "Goal (for start), attempt note (for note), or verified conclusion (for resolve)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "unbloat_checkpoint",
        "description": (
            "Run the Cache-TTL Break-Even Scheduler to decide whether to protect a hot 5-minute prompt cache "
            "or compact/handoff now, emitting a lossless Unbloat Handoff Capsule when profitable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "active_context_tokens": {"type": "integer", "description": "Estimated active conversation input tokens."},
                "reclaimable_tokens": {"type": "integer", "description": "Estimated dead-branch / stale-output tokens."},
                "expected_remaining_turns": {"type": "integer", "default": 8},
                "provider": {
                    "type": "string",
                    "enum": list(PRICING_PRESETS.keys()),
                    "default": "anthropic-sonnet",
                },
            },
            "required": ["active_context_tokens", "reclaimable_tokens"],
        },
    },
    {
        "name": "unbloat_budget",
        "description": (
            "Proactively report remaining context-window budget, utilization status "
            "(OK/CAUTION/HIGH/CRITICAL), recommended next action, suggested per-fold digest "
            "budget, vault disk usage, and largest vaulted slots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "window_tokens": {"type": "integer", "description": "Total model context window size in tokens (e.g. 8192, 128000, 200000)."},
                "used_tokens": {"type": "integer", "description": "Estimated active context tokens currently used."},
                "expected_remaining_turns": {"type": "integer", "default": 8},
            },
            "required": ["window_tokens", "used_tokens"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "unbloat_stats",
        "description": "Report live token savings, compression ratio, active slots/whiteboards, seconds since last turn, and vault disk usage.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "unbloat_prune",
        "description": (
            "Garbage-collect stale vault slots so the on-disk store cannot grow without bound. "
            "Pass max_age_days and/or keep_newest; dry_run=true previews the deletion set."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_age_days": {"type": "number", "description": "Drop slots older than N days."},
                "keep_newest": {"type": "integer", "description": "Always keep the N newest slots."},
                "max_bytes": {"type": "integer", "description": "Drop oldest slots until total vault size is <= N bytes."},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": [],
        },
        "annotations": {"destructiveHint": True},
    },
]

INSTRUCTIONS = (
    "Unbloat keeps bulk tool output, logs and files out of the live context window. "
    "Rules: (1) Always pass `path` (not raw `content`) to unbloat_fold when the file is on disk so raw bytes "
    "never enter tool-call arguments; for noisy commands use `unbloat run -- <cmd>` or `unbloat proxy`. "
    "Pass `focus='<regex>'` when you already know what to inspect to inline matching lines in one round-trip. "
    "(2) Before editing or reasoning about specific lines inside a folded slot, call unbloat_unfold "
    "(use `ranges` for multiple spans in one call) or unbloat_search. Never guess contents from a digest. "
    "(3) Iterating on a document: use unbloat_board with `path` or `action='patch'` instead of re-sending full drafts. "
    "(4) Debugging dead ends: unbloat_branch archives failed attempts for handoff/capsule clarity (use a subagent "
    "or compaction when you also need to drop raw turns from linear chat history). "
    "(5) Before compaction or /new, call unbloat_checkpoint to respect the prompt-cache TTL break-even. "
    "(6) Report savings only from unbloat_stats, never estimated percentages."
)

class UnbloatMCPServer:
    """Stdio JSON-RPC 2.0 MCP server supporting both line-delimited JSON and Content-Length framing."""

    def __init__(self, vault: UnbloatVault | None = None) -> None:
        self.vault = vault or UnbloatVault()

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no `id` and expect no response frame.
        if req_id is None:
            return None

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion") or "2024-11-05"
                supported = {"2024-11-05", "2025-03-26", "2025-06-18"}
                negotiated = client_proto if client_proto in supported else "2024-11-05"
                return self._ok(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "unbloat", "version": __version__},
                        "instructions": INSTRUCTIONS,
                    },
                )
            if method == "ping":
                return self._ok(req_id, {})
            if method == "tools/list":
                return self._ok(req_id, {"tools": TOOLS_SCHEMA})
            if method == "tools/call":
                tool_name = params.get("name", "")
                args = params.get("arguments") or {}
                text_out = self._dispatch_tool(tool_name, args)
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": text_out}], "isError": False},
                )
            if method == "resources/list":
                return self._ok(req_id, {"resources": []})
            if method == "prompts/list":
                return self._ok(req_id, {"prompts": []})

            return self._err(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            return self._ok(
                req_id,
                {"content": [{"type": "text", "text": f"Unbloat error: {exc}"}], "isError": True},
            )

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "unbloat_fold":
            budget = args.get("budget_tokens")
            focus = args.get("focus")
            focus_ctx = int(args.get("focus_context", 3))
            focus_max = int(args.get("focus_max_lines", 40))
            file_path = args.get("path")
            if file_path is not None and str(file_path).strip():
                res = self.vault.fold_file(
                    path=str(file_path),
                    label=str(args["label"]) if args.get("label") else None,
                    budget_tokens=int(budget) if budget else None,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                )
            elif "content" in args:
                res = self.vault.fold(
                    content=str(args.get("content", "")),
                    label=str(args.get("label", "payload")),
                    budget_tokens=int(budget) if budget else None,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                )
            else:
                raise ValueError("Provide either `path` (preferred) or `content` to unbloat_fold.")
            return res.rendered

        if name == "unbloat_unfold":
            raw_ranges = args.get("ranges")
            if raw_ranges is not None:
                parsed_ranges: list[tuple[int, int | None]] = []
                for item in raw_ranges:
                    if not isinstance(item, (list, tuple)) or not (1 <= len(item) <= 2):
                        raise ValueError("Each entry in `ranges` must be [start_line, end_line] or [start_line].")
                    s_val = int(item[0])
                    e_val = int(item[1]) if len(item) == 2 and item[1] is not None else None
                    parsed_ranges.append((s_val, e_val))
                return self.vault.unfold_ranges(str(args["slot_id"]), parsed_ranges)
            start = int(args.get("start_line", 1))
            end_raw = args.get("end_line")
            end = int(end_raw) if end_raw is not None else None
            return self.vault.unfold(str(args["slot_id"]), start_line=start, end_line=end)

        if name == "unbloat_search":
            return self.vault.search(
                slot_id=str(args["slot_id"]),
                query=str(args["query"]),
                context_lines=int(args.get("context_lines", 2)),
            )

        if name == "unbloat_board":
            action = str(args.get("action", "list"))
            if action == "list":
                return json.dumps(self.vault.list_boards(), indent=2)
            bname = str(args.get("name", "default"))
            if action == "get":
                since = args.get("since_version")
                return self.vault.board_get(bname, since_version=int(since) if since is not None else None)
            if action == "set":
                file_path = args.get("path")
                if file_path is not None and str(file_path).strip():
                    info = self.vault.board_set_file(
                        name=bname,
                        path=str(file_path),
                        note=str(args.get("note", "")),
                    )
                elif "content" in args:
                    info = self.vault.board_set(
                        name=bname,
                        content=str(args.get("content", "")),
                        note=str(args.get("note", "")),
                    )
                else:
                    raise ValueError("Provide either `path` (preferred) or `content` for unbloat_board action='set'.")
                return info["receipt"]
            if action == "patch":
                info = self.vault.board_patch(
                    name=bname,
                    old_text=str(args.get("old_text", "")),
                    new_text=str(args.get("new_text", "")),
                    note=str(args.get("note", "")),
                    replace_all=bool(args.get("replace_all", False)),
                )
                return info["receipt"]
            raise ValueError(f"Unsupported board action: {action}")

        if name == "unbloat_branch":
            action = str(args.get("action", "list"))
            if action == "list":
                return json.dumps(self.vault.list_branches(), indent=2)
            br_name = str(args.get("name", "exp"))
            txt = str(args.get("text", ""))
            if action == "start":
                return self.vault.branch_start(br_name, goal=txt or "exploration")
            if action == "note":
                return self.vault.branch_note(br_name, attempt=txt)
            if action == "resolve":
                res = self.vault.branch_resolve(br_name, conclusion=txt)
                return res["summary"]
            raise ValueError(f"Unsupported branch action: {action}")

        if name == "unbloat_checkpoint":
            provider = str(args.get("provider", "anthropic-sonnet"))
            sched = CacheAwareScheduler(provider)
            out = sched.evaluate_from_vault(
                vault=self.vault,
                active_context_tokens=int(args["active_context_tokens"]),
                reclaimable_tokens=int(args["reclaimable_tokens"]),
                expected_remaining_turns=int(args.get("expected_remaining_turns", 8)),
            )
            return json.dumps(out, indent=2)

        if name == "unbloat_budget":
            return json.dumps(
                self.vault.budget(
                    window_tokens=int(args["window_tokens"]),
                    used_tokens=int(args["used_tokens"]),
                    expected_remaining_turns=int(args.get("expected_remaining_turns", 8)),
                ),
                indent=2,
            )

        if name == "unbloat_stats":
            return json.dumps(self.vault.stats(), indent=2)

        if name == "unbloat_prune":
            result = self.vault.prune(
                max_age_days=args.get("max_age_days"),
                keep_newest=args.get("keep_newest"),
                max_bytes=args.get("max_bytes"),
                dry_run=bool(args.get("dry_run", False)),
            )
            return json.dumps(result, indent=2)

        raise ValueError(f"Unknown tool: {name}")

    @staticmethod
    def _read_exact(length: int) -> str:
        """Read exactly `length` UTF-8 bytes from stdin, mixing text and byte layers safely."""
        buf = getattr(sys.stdin, "buffer", None)
        if buf is None:
            return sys.stdin.read(length)
        raw = buf.read(length)
        try:
            return raw.decode("utf-8", errors="replace")
        except Exception:
            return ""

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve_stdio(self) -> None:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")

        while True:
            line = sys.stdin.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = False
            if stripped.lower().startswith("content-length:"):
                use_content_length = True
                length = int(stripped.split(":", 1)[1].strip())
                # Consume remaining header lines up to the blank separator, then read
                # exactly `length` BYTES (text-mode read(n) counts characters and would
                # desync on multi-byte payloads).
                while True:
                    hdr = sys.stdin.readline()
                    if not hdr or not hdr.strip():
                        break
                payload_str = self._read_exact(length)
            else:
                payload_str = stripped

            try:
                req = json.loads(payload_str)
            except json.JSONDecodeError:
                continue

            resp = self.handle_request(req)
            if resp is not None:
                encoded = json.dumps(resp, ensure_ascii=False)
                if use_content_length:
                    b_len = len(encoded.encode("utf-8"))
                    sys.stdout.write(f"Content-Length: {b_len}\r\n\r\n{encoded}")
                else:
                    sys.stdout.write(encoded + "\n")
                sys.stdout.flush()


def run_mcp_server(root_dir: str | None = None) -> None:
    vault = UnbloatVault(root_dir=root_dir)
    UnbloatMCPServer(vault=vault).serve_stdio()
