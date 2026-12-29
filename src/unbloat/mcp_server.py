"""Zero-dependency Stdio Model Context Protocol (MCP) Server for Unbloat.

Compatible with Antigravity, Claude Code, Claude Desktop, Cursor, Windsurf, Codex,
VS Code Copilot, Cline, and any MCP client speaking JSON-RPC 2.0 over stdio.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import UnbloatConfig
from .errors import UnbloatError
from .scheduler import CacheAwareScheduler, PRICING_PRESETS
from .vault import MAX_UNFOLD_LINES, UnbloatVault, dumps_utf8_safe, resolve_vault_dir


_LOCAL_HOST_NAMES = {"localhost", "127.0.0.1", "::1", "0--1.ipv6-literal.net", "."}


def _canonical_windows_path(path: Path) -> Path:
    """Rewrite the other spellings of a local Windows path to plain `C:\\...` form.

    `\\\\?\\C:\\x` and `\\\\localhost\\C$\\x` open the same file as `C:\\x` but do not compare equal to it.
    """
    text = str(path)
    if text.startswith(("\\\\?\\", "\\\\.\\")):
        rest = text[4:]
        if rest[:4].upper() == "UNC\\":
            text = "\\\\" + rest[4:]
        elif rest[1:3] == ":\\":
            text = rest
    share = re.match(r"^\\\\([^\\]+)\\([A-Za-z])\$(?:\\|$)(.*)", text, re.DOTALL)
    if share and share.group(1).lower() in _LOCAL_HOST_NAMES | {os.environ.get("COMPUTERNAME", "").lower()}:
        text = f"{share.group(2)}:\\{share.group(3)}"
    return Path(text)


def _resolve_real_path(path: Path) -> Path:
    """Resolve symlinks and junctions, then normalise Windows path spellings."""
    if sys.platform != "win32":
        return Path(os.path.realpath(path))
    # Twice: the first pass can turn a UNC spelling into a drive path that still holds a link.
    return _canonical_windows_path(Path(os.path.realpath(_canonical_windows_path(Path(os.path.realpath(path))))))


def _is_inside(target: Path, directory: Path) -> bool:
    """True when `target` is `directory` or below it, by name or by file identity.

    Identity (device + inode) also covers what no name check can list: mapped drives, volume GUID
    paths, and a different letter case on a case-insensitive macOS disk.
    """
    if target == directory or target.is_relative_to(directory):
        return True
    try:
        wanted = os.stat(directory)
    except OSError:
        return False
    if not wanted.st_ino:
        return False
    for candidate in (target, *target.parents):
        try:
            st = os.stat(candidate)
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) == (wanted.st_dev, wanted.st_ino):
            return True
    return False


def _validate_mcp_file_path(raw_path: str) -> Path:
    """Enforce optional `UNBLOAT_ALLOWED_ROOTS` allowlist and block sensitive credential dirs by default.

    Resolves symlinks and Windows junctions so a symlink inside an allowed root cannot escape
    outside the root or into `~/.ssh`, `~/.aws`, or `~/.gnupg`.
    """
    expanded = Path(raw_path).expanduser()
    target = _resolve_real_path(expanded)
    home = _resolve_real_path(Path.home())
    sensitive_dirs = tuple(_resolve_real_path(home / name) for name in (".ssh", ".aws", ".gnupg"))

    env_roots = os.environ.get("UNBLOAT_ALLOWED_ROOTS", "").strip()
    if env_roots:
        allowed = [
            _resolve_real_path(Path(part.strip()).expanduser())
            for part in env_roots.split(os.pathsep)
            if part.strip()
        ]
        if allowed:
            if not any(target == root or target.is_relative_to(root) for root in allowed):
                raise PermissionError(
                    f"Access denied for path '{raw_path}': outside UNBLOAT_ALLOWED_ROOTS."
                )
            for sensitive in sensitive_dirs:
                if _is_inside(target, sensitive):
                    explicitly_allowed = any(_is_inside(root, sensitive) for root in allowed)
                    if not explicitly_allowed:
                        raise PermissionError(
                            f"Access denied for sensitive path '{raw_path}' via symlink or parent root."
                        )
            return target

    if str(target).startswith(("\\\\?\\", "\\\\.\\")):
        # A raw device path (a shadow copy, for instance) that has no drive-letter form.
        raise PermissionError(f"Access denied for device path '{raw_path}'. Use a normal drive path.")
    for sensitive in sensitive_dirs:
        if _is_inside(target, sensitive):
            raise PermissionError(
                f"Access denied for sensitive path '{raw_path}'. "
                "Set UNBLOAT_ALLOWED_ROOTS to explicitly allow reading credential directories."
            )
    return target


def encode_jsonrpc(message: Any) -> bytes:
    """Encode one JSON-RPC frame; never fails on a lone surrogate inside a tool result."""
    return dumps_utf8_safe(message).encode("utf-8")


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
                "preserve_fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional field names (JSON keys or log key=value) whose full values are preserved verbatim with line anchors.",
                },
                "preserve_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional regex patterns whose full matched values are preserved verbatim with line anchors.",
                },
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
                "max_lines": {"type": "integer", "description": "Maximum lines to return (1..500)."},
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
                "max_matches": {"type": "integer", "default": 12, "description": "Maximum matching lines to return (1..200)."},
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
                "provider": {
                    "type": "string",
                    "enum": list(PRICING_PRESETS.keys()),
                    "description": "Optional provider pricing/TTL preset.",
                },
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

    def handle_message(self, message: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Handle one decoded frame: a request, a batch, or something that is neither.

        The 2025-03-26 revision requires servers to accept JSON-RPC batches. Anything that is not
        an object gets an Invalid Request error, so a stray `42` cannot end the server.
        """
        if isinstance(message, list) and message:
            replies = [reply for item in message if (reply := self._handle_single(item)) is not None]
            return replies or None
        return self._handle_single(message)

    def _handle_single(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return self._err(None, -32600, "Invalid Request: expected a JSON object")
        return self.handle_request(message)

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

    @staticmethod
    def _parse_str_list_arg(raw: Any, arg_name: str) -> list[str] | None:
        if raw is None:
            return None
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, list):
            out: list[str] = []
            for item in raw:
                if not isinstance(item, str):
                    raise UnbloatError(f"`{arg_name}` items must be strings, got {type(item).__name__}.")
                out.append(item)
            return out
        raise UnbloatError(f"`{arg_name}` must be a string or list of strings, got {type(raw).__name__}.")

    @staticmethod
    def _parse_int_arg(
        raw: Any,
        arg_name: str,
        *,
        default: int | None = None,
        min_val: int | None = None,
        max_val: int | None = None,
    ) -> int | None:
        if raw is None:
            return default
        if isinstance(raw, bool):
            raise UnbloatError(f"`{arg_name}` must be an integer, got boolean.")
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise UnbloatError(f"`{arg_name}` must be an integer, got {raw!r}.") from exc
        if min_val is not None and val < min_val:
            if max_val is not None:
                raise UnbloatError(f"`{arg_name}` must be between {min_val} and {max_val}.")
            raise UnbloatError(f"`{arg_name}` must be >= {min_val}.")
        if max_val is not None and val > max_val:
            if min_val is not None:
                raise UnbloatError(f"`{arg_name}` must be between {min_val} and {max_val}.")
            raise UnbloatError(f"`{arg_name}` must be <= {max_val}.")
        return val

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "unbloat_fold":
            budget = self._parse_int_arg(args.get("budget_tokens"), "budget_tokens", min_val=1)
            focus = args.get("focus")
            focus_ctx = self._parse_int_arg(args.get("focus_context"), "focus_context", default=3, min_val=0)
            assert focus_ctx is not None
            focus_max = self._parse_int_arg(args.get("focus_max_lines"), "focus_max_lines", default=40, min_val=1)
            assert focus_max is not None
            redact = args.get("redact_secrets")
            if redact is not None and not isinstance(redact, bool):
                raise UnbloatError("`redact_secrets` must be a boolean.")
            pfields = self._parse_str_list_arg(args.get("preserve_fields"), "preserve_fields")
            ppats = self._parse_str_list_arg(args.get("preserve_patterns"), "preserve_patterns")
            file_path = args.get("path")
            if file_path is not None and str(file_path).strip():
                safe_path = _validate_mcp_file_path(str(file_path))
                res = self.vault.fold_file(
                    path=safe_path,
                    label=str(args["label"]) if args.get("label") else None,
                    budget_tokens=budget,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                    redact_secrets=redact,
                    preserve_fields=pfields,
                    preserve_patterns=ppats,
                )
            elif "content" in args:
                res = self.vault.fold(
                    content=str(args.get("content", "")),
                    label=str(args.get("label", "payload")),
                    budget_tokens=budget,
                    focus=str(focus) if focus is not None else None,
                    focus_context=focus_ctx,
                    focus_max_lines=focus_max,
                    redact_secrets=redact,
                    preserve_fields=pfields,
                    preserve_patterns=ppats,
                )
            else:
                raise UnbloatError("Provide either `path` (preferred) or `content` to unbloat_fold.")
            return res.rendered

        if name == "unbloat_unfold":
            raw_ranges = args.get("ranges")
            max_lines_val = self._parse_int_arg(
                args.get("max_lines"),
                "max_lines",
                default=MAX_UNFOLD_LINES,
                min_val=1,
                max_val=MAX_UNFOLD_LINES,
            )
            assert max_lines_val is not None

            if raw_ranges is not None:
                conflicting = [
                    k
                    for k in ("start_line", "end_line", "char_start", "char_end")
                    if args.get(k) is not None
                ]
                if conflicting:
                    raise UnbloatError(
                        f"Cannot combine `ranges` with {', '.join(conflicting)} in unbloat_unfold."
                    )
                if not isinstance(raw_ranges, list):
                    raise UnbloatError("`ranges` must be a list of [start_line, end_line] pairs.")
                parsed_ranges: list[tuple[int, int | None]] = []
                for item in raw_ranges:
                    if not isinstance(item, (list, tuple)) or not (1 <= len(item) <= 2):
                        raise UnbloatError("Each entry in `ranges` must be [start_line, end_line] or [start_line].")
                    s_val = self._parse_int_arg(item[0], "ranges.start_line")
                    if s_val is None:
                        raise UnbloatError("Each entry in `ranges` requires an integer start_line.")
                    e_val = self._parse_int_arg(item[1], "ranges.end_line") if len(item) == 2 else None
                    parsed_ranges.append((s_val, e_val))
                return self.vault.unfold_ranges(str(args["slot_id"]), parsed_ranges, max_lines=max_lines_val)
            start = self._parse_int_arg(args.get("start_line"), "start_line", default=1)
            assert start is not None
            end = self._parse_int_arg(args.get("end_line"), "end_line")
            cs = self._parse_int_arg(args.get("char_start"), "char_start")
            ce = self._parse_int_arg(args.get("char_end"), "char_end")
            return self.vault.unfold(
                str(args["slot_id"]),
                start_line=start,
                end_line=end,
                max_lines=max_lines_val,
                char_start=cs,
                char_end=ce,
            )

        if name == "unbloat_search":
            max_matches_val = self._parse_int_arg(
                args.get("max_matches"),
                "max_matches",
                default=12,
                min_val=1,
                max_val=200,
            )
            assert max_matches_val is not None
            ctx_val = self._parse_int_arg(args.get("context_lines"), "context_lines", default=2, min_val=0)
            assert ctx_val is not None
            return self.vault.search(
                slot_id=str(args["slot_id"]),
                query=str(args["query"]),
                context_lines=ctx_val,
                max_matches=max_matches_val,
            )

        if name == "unbloat_board":
            action = str(args.get("action", "list"))
            if action == "list":
                return dumps_utf8_safe(self.vault.list_boards(), indent=2)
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
                return dumps_utf8_safe(self.vault.list_branches(), indent=2)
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
            prov = args.get("provider")
            return json.dumps(
                self.vault.budget(
                    window_tokens=int(args["window_tokens"]),
                    used_tokens=int(args["used_tokens"]),
                    expected_remaining_turns=int(args.get("expected_remaining_turns", 8)),
                    provider=str(prov) if prov is not None else None,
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

            resp = self.handle_message(req)
            if resp is None:
                continue
            encoded = encode_jsonrpc(resp)
            try:
                if use_content_length:
                    write(b"Content-Length: " + str(len(encoded)).encode("ascii") + b"\r\n\r\n" + encoded)
                else:
                    write(encoded + b"\n")
            except OSError:
                break  # the client closed the pipe; nobody is left to answer


def run_mcp_server(root_dir: str | None = None, config: UnbloatConfig | None = None) -> None:
    vault = UnbloatVault(
        root_dir=resolve_vault_dir(root_dir, prefer_user_dir=True),
        config=config,
        auto_config=config is None,
    )
    UnbloatMCPServer(vault=vault).serve_stdio()
