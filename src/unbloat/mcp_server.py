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
            "Losslessly fold large text, file contents, logs, or JSON into the Unbloat vault. "
            "Returns a compact line-indexed structural X-Ray map while preserving 100% of raw lines "
            "for on-demand retrieval via unbloat_unfold."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Raw payload to fold losslessly."},
                "label": {"type": "string", "description": "Source filename, command, or label (e.g. 'server.log' or 'auth.py'). Re-folding the same label emits a DELTA digest instead of a full outline."},
                "budget_tokens": {"type": "integer", "description": "Optional hard ceiling for the returned digest; the outline shrinks to fit."},
            },
            "required": ["content"],
        },
    },
    {
        "name": "unbloat_unfold",
        "description": "Retrieve exact 1-based verbatim lines from a folded Unbloat slot without loading the entire file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "Vault slot ID (e.g. 's_a1b2c3d4')."},
                "start_line": {"type": "integer", "description": "1-based start line (inclusive).", "default": 1},
                "end_line": {"type": "integer", "description": "1-based end line (inclusive). Defaults to start_line + 79."},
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
            "Manage Single-Version Living Whiteboards (`set`, `get`, `list`) for iterative drafts, plans, or specs "
            "so superseded versions v1..vk do not accumulate in chat context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "get", "list"]},
                "name": {"type": "string", "description": "Board identifier (required for 'set' and 'get')."},
                "content": {"type": "string", "description": "Latest full artifact content (required for 'set')."},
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
    "Rules: (1) Anything over ~140 tokens (command output, file reads, JSON dumps) goes through "
    "unbloat_fold instead of being pasted raw; the returned digest is a line-indexed map, not the data. "
    "(2) Before editing or reasoning about specific lines inside a folded slot, call unbloat_unfold "
    "with exact [Lstart-Lend] coordinates, or unbloat_search. Never guess file contents from a digest. "
    "(3) Iterating on a document: unbloat_board(action='set') keeps one authoritative version instead of "
    "stacking drafts in chat. (4) Debugging dead ends: unbloat_branch start/note/resolve quarantines failed "
    "attempts. (5) Before compaction or /new, call unbloat_checkpoint to respect the prompt-cache TTL "
    "break-even. (6) Report savings only from unbloat_stats, never estimated percentages."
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
            res = self.vault.fold(
                content=str(args.get("content", "")),
                label=str(args.get("label", "payload")),
                budget_tokens=int(budget) if budget else None,
            )
            return res.rendered

        if name == "unbloat_unfold":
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
                info = self.vault.board_set(
                    name=bname,
                    content=str(args.get("content", "")),
                    note=str(args.get("note", "")),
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
