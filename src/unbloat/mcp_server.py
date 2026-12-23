"""Zero-dependency Stdio Model Context Protocol (MCP) Server for Unbloat.

Compatible with Antigravity, Claude Code, Claude Desktop, Cursor, Windsurf, Codex,
VS Code Copilot, Cline, and any MCP client speaking JSON-RPC 2.0 over stdio.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .scheduler import CacheAwareScheduler, PRICING_PRESETS
from .vault import UnbloatVault, resolve_vault_dir


def _validate_mcp_file_path(raw_path: str) -> Path:
    """Enforce optional `UNBLOAT_ALLOWED_ROOTS` allowlist and block sensitive credential dirs by default.

    Resolves symlinks and Windows junctions via `os.path.realpath` so a symlink inside an allowed
    root cannot escape outside the root or into `~/.ssh`, `~/.aws`, or `~/.gnupg`.
    """
    expanded = Path(raw_path).expanduser()
    target = Path(os.path.realpath(expanded))
    home = Path(os.path.realpath(Path.home()))
    sensitive_dirs = (
        Path(os.path.realpath(home / ".ssh")),
        Path(os.path.realpath(home / ".aws")),
        Path(os.path.realpath(home / ".gnupg")),
    )

    env_roots = os.environ.get("UNBLOAT_ALLOWED_ROOTS", "").strip()
    if env_roots:
        allowed = [
            Path(os.path.realpath(Path(part.strip()).expanduser()))
            for part in env_roots.split(os.pathsep)
            if part.strip()
        ]
        if allowed:
            if not any(target == root or target.is_relative_to(root) for root in allowed):
                raise PermissionError(
                    f"Access denied for path '{raw_path}': outside UNBLOAT_ALLOWED_ROOTS."
                )
            for sensitive in sensitive_dirs:
                if target == sensitive or target.is_relative_to(sensitive):
                    explicitly_allowed = any(
                        root == sensitive or root.is_relative_to(sensitive) for root in allowed
                    )
                    if not explicitly_allowed:
                        raise PermissionError(
                            f"Access denied for sensitive path '{raw_path}' via symlink or parent root."
                        )
            return target

    for sensitive in sensitive_dirs:
        if target == sensitive or target.is_relative_to(sensitive):
            raise PermissionError(
                f"Access denied for sensitive path '{raw_path}'. "
                "Set UNBLOAT_ALLOWED_ROOTS to explicitly allow reading credential directories."
            )
    return target

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "unbloat_fold",
        "description": "Losslessly fold a file (`path`, preferred) or `content` into the vault; returns a line-indexed X-Ray map. Optional `focus` inlines matching lines in one turn.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path on disk (preferred; avoids raw ingress)."},
                "content": {"type": "string", "description": "Inline payload when not on disk."},
                "label": {"type": "string", "description": "Source label; reusing a label emits a delta digest."},
                "budget_tokens": {"type": "integer", "description": "Max digest tokens."},
                "focus": {"type": "string", "description": "Regex/keyword to inline matching lines in this reply."},
                "focus_context": {"type": "integer", "default": 3},
                "focus_max_lines": {"type": "integer", "default": 40},
                "redact_secrets": {"type": "boolean", "description": "Mask API/private keys before vaulting."},
            },
        },
    },
    {
        "name": "unbloat_unfold",
        "description": "Read exact 1-based lines (`start_line`/`end_line`, or `ranges` for multi-span batch, max 500 lines) or `char_start`/`char_end` slice on long lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer"},
                "ranges": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 2}},
                "char_start": {"type": "integer"},
                "char_end": {"type": "integer"},
            },
            "required": ["slot_id"],
        },
    },
    {
        "name": "unbloat_search",
        "description": "Regex or case-insensitive search inside a folded slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "query": {"type": "string"},
                "context_lines": {"type": "integer", "default": 2},
            },
            "required": ["slot_id", "query"],
        },
    },
    {
        "name": "unbloat_board",
        "description": "Single-version whiteboard (`set` via `path`/`content`, `patch` via `old_text`/`new_text`, `get` with optional `since_version`, `list`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "patch", "get", "list"]},
                "name": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean", "default": False},
                "note": {"type": "string"},
                "since_version": {"type": "integer"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "unbloat_branch",
        "description": "Track exploratory attempts (`start`, `note`, `resolve`, `list`) in vault slots for clean handoffs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "note", "resolve", "list"]},
                "name": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "unbloat_checkpoint",
        "description": "Compute 5-min prompt-cache break-even before compacting; emits handoff capsule when profitable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "active_context_tokens": {"type": "integer"},
                "reclaimable_tokens": {"type": "integer"},
                "expected_remaining_turns": {"type": "integer", "default": 8},
                "provider": {"type": "string", "enum": list(PRICING_PRESETS.keys()), "default": "anthropic-sonnet"},
            },
            "required": ["active_context_tokens", "reclaimable_tokens"],
        },
    },
    {
        "name": "unbloat_budget",
        "description": "Report context utilization (OK/CAUTION/HIGH/CRITICAL), recommended action, and vault disk usage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window_tokens": {"type": "integer"},
                "used_tokens": {"type": "integer"},
                "expected_remaining_turns": {"type": "integer", "default": 8},
            },
            "required": ["window_tokens", "used_tokens"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "unbloat_stats",
        "description": "Return measured token savings, active slots/boards, idle time, and vault disk size.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "unbloat_prune",
        "description": "Prune old vault slots by `max_age_days`, `keep_newest`, or `max_bytes` (`dry_run=true` previews).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_age_days": {"type": "number"},
                "keep_newest": {"type": "integer"},
                "max_bytes": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": [],
        },
        "annotations": {"destructiveHint": True},
    },
]

INSTRUCTIONS = (
    "Use Unbloat for bulky files/logs/diffs/JSON (>1k tok); read tiny files directly. "
    "Pass `path` (not raw `content`) to unbloat_fold, and `focus` when the target is known. "
    "Always unfold/search exact lines before answering or editing. "
    "Use unbloat_board (`path`/`patch`) for multi-revision drafts, unbloat_checkpoint before /compact, "
    "and quote savings only from unbloat_stats."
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
        if not isinstance(params, dict):
            # JSON-RPC asks for -32602 here; a tools-shaped result on `initialize` made the
            # client fail to initialise with an unrelated "has no attribute 'get'" message.
            return self._err(req_id, -32602, "Invalid params: expected an object")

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
            if method == "tools/call":
                # Only a tool call gets the tools-shaped error; protocol methods get JSON-RPC.
                return self._ok(
                    req_id,
                    {"content": [{"type": "text", "text": f"Unbloat error: {exc}"}], "isError": True},
                )
            return self._err(req_id, -32603, f"Unbloat error: {exc}")

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "unbloat_fold":
            budget = args.get("budget_tokens")
            focus = args.get("focus")
            focus_ctx = int(args.get("focus_context", 3))
            focus_max = int(args.get("focus_max_lines", 40))
            redact = args.get("redact_secrets")
            file_path = args.get("path")
            if file_path is not None and str(file_path).strip():
                safe_path = _validate_mcp_file_path(str(file_path))
                res = self.vault.fold_file(
                    path=safe_path,
                    label=str(args["label"]) if args.get("label") else None,
                    budget_tokens=int(budget) if budget else None,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                    redact_secrets=bool(redact) if redact is not None else None,
                )
            elif "content" in args:
                res = self.vault.fold(
                    content=str(args.get("content", "")),
                    label=str(args.get("label", "payload")),
                    budget_tokens=int(budget) if budget else None,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                    redact_secrets=bool(redact) if redact is not None else None,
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
            cs_raw = args.get("char_start")
            ce_raw = args.get("char_end")
            return self.vault.unfold(
                str(args["slot_id"]),
                start_line=start,
                end_line=end,
                char_start=int(cs_raw) if cs_raw is not None else None,
                char_end=int(ce_raw) if ce_raw is not None else None,
            )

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
                    safe_path = _validate_mcp_file_path(str(file_path))
                    info = self.vault.board_set_file(
                        name=bname,
                        path=safe_path,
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
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve_stdio(self) -> None:
        """Serve JSON-RPC over stdio.

        Framing is done in BYTES only. The previous version mixed `sys.stdin.readline()`
        (text layer) with `sys.stdin.buffer.read(n)` (byte layer): the text layer buffers
        ahead, so the byte read could sit waiting for data the text layer had already
        consumed — a permanent hang on `Content-Length` framing. Writing the header through
        the text layer also let Windows convert LF to CRLF, so the blank-line terminator was emitted doubled.
        """
        in_stream = getattr(sys.stdin, "buffer", sys.stdin)
        out_stream = getattr(sys.stdout, "buffer", sys.stdout)

        def read_line() -> bytes | None:
            raw = in_stream.readline()
            if raw in (b"", ""):
                return None
            return raw.encode("utf-8") if isinstance(raw, str) else raw

        def read_exact(n: int) -> bytes:
            raw = in_stream.read(n)
            if isinstance(raw, str):
                return raw.encode("utf-8")
            return raw or b""

        def write(payload: bytes) -> None:
            try:
                out_stream.write(payload)
            except TypeError:  # text stream fallback
                out_stream.write(payload.decode("utf-8", errors="replace"))
            out_stream.flush()

        while True:
            line = read_line()
            if line is None:
                break
            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = False
            if stripped.lower().startswith(b"content-length:"):
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except (IndexError, ValueError):
                    continue
                use_content_length = True
                while True:
                    hdr = read_line()
                    if hdr is None or not hdr.strip():
                        break
                payload_bytes = read_exact(length) if length > 0 else b""
            else:
                payload_bytes = stripped

            try:
                req = json.loads(payload_bytes.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue

            resp = self.handle_request(req)
            if resp is None:
                continue
            encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if use_content_length:
                write(b"Content-Length: " + str(len(encoded)).encode("ascii") + b"\r\n\r\n" + encoded)
            else:
                write(encoded + b"\n")


def run_mcp_server(root_dir: str | None = None) -> None:
    vault = UnbloatVault(root_dir=resolve_vault_dir(root_dir, prefer_user_dir=True))
    UnbloatMCPServer(vault=vault).serve_stdio()
