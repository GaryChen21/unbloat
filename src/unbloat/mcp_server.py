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
        "description": (
            "Losslessly fold a bulky file (via `path`, preferred) or inline text (via `content`) into the "
            "local Unbloat vault and return a compact, line-indexed X-Ray map with a `slot_id`. "
            "Use for logs, diffs, JSON, test outputs, or source files over ~1,000 tokens; skip for small "
            "files that are cheaper to read directly. Pass `focus` to inline matching lines in the same turn, "
            "and reuse `label` to emit a delta digest. Writes a content-addressed slot to local disk "
            "(non-destructive, no network); credential dirs (~/.ssh, ~/.aws, ~/.gnupg) are blocked unless "
            "explicitly allowed via UNBLOAT_ALLOWED_ROOTS. Follow up with `unbloat_search` or `unbloat_unfold` "
            "using the returned `slot_id`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Local file path to fold directly from disk (preferred over `content` to avoid raw token ingress). Provide either `path` or `content`.",
                },
                "content": {
                    "type": "string",
                    "description": "Inline UTF-8 text payload to fold when the data is not stored on disk. Provide either `path` or `content`.",
                },
                "label": {
                    "type": "string",
                    "description": "Human-readable source label (e.g. 'pytest.log'). Reusing an existing label produces a compact delta digest against the previous fold.",
                },
                "budget_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum target token budget for the returned X-Ray digest (integer >= 1).",
                },
                "focus": {
                    "type": "string",
                    "description": "Optional regex or keyword query to inline matching lines and surrounding context directly inside this fold reply.",
                },
                "focus_context": {
                    "type": "integer",
                    "default": 3,
                    "minimum": 0,
                    "description": "Number of context lines to include before and after each `focus` match (integer >= 0, default 3).",
                },
                "focus_max_lines": {
                    "type": "integer",
                    "default": 40,
                    "minimum": 1,
                    "description": "Maximum total lines to inline for `focus` matches (integer >= 1, default 40).",
                },
                "redact_secrets": {
                    "type": "boolean",
                    "description": "If true, masks detected API keys, tokens, and private keys before storing in the vault.",
                },
                "preserve_fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional JSON key names or log key=value field names whose full values are preserved verbatim with line anchors.",
                },
                "preserve_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional regex patterns whose full matched substrings are preserved verbatim with line anchors.",
                },
            },
        },
        "annotations": {
            "title": "Fold Payload Into Vault",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_unfold",
        "description": (
            "Read exact, byte-faithful 1-based lines or character slices from a previously folded vault slot. "
            "Use after `unbloat_fold` or `unbloat_search` to inspect exact code, errors, or values before "
            "answering or editing; do not use to dump entire large files (capped at 500 lines per call). "
            "Returns line-numbered verbatim text, or an error if `slot_id` is unknown or `ranges` is combined "
            "with `start_line`/`end_line`/`char_start`/`char_end`. Strictly read-only, idempotent, and local."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {
                    "type": "string",
                    "description": "Vault slot identifier returned by `unbloat_fold` (e.g. 's_0123456789ab').",
                },
                "start_line": {
                    "type": "integer",
                    "default": 1,
                    "minimum": 1,
                    "description": "1-based inclusive starting line number (default 1). Cannot be combined with `ranges`.",
                },
                "end_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based inclusive ending line number. Omit to read up to `max_lines` from `start_line`. Cannot be combined with `ranges`.",
                },
                "ranges": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                        "maxItems": 2,
                    },
                    "description": "Batch of `[start_line, end_line]` (or `[start_line]`) 1-based spans to read in one call. Cannot be combined with `start_line`, `end_line`, `char_start`, or `char_end`.",
                },
                "char_start": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "0-based inclusive character offset for slicing very long single lines (e.g. minified JSON). Cannot be combined with `ranges`.",
                },
                "char_end": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "0-based exclusive character offset for slicing very long lines. Cannot be combined with `ranges`.",
                },
                "max_lines": {
                    "type": "integer",
                    "default": 500,
                    "minimum": 1,
                    "maximum": 500,
                    "description": "Maximum total lines to return in this call (integer 1..500, default 500).",
                },
            },
            "required": ["slot_id"],
        },
        "annotations": {
            "title": "Unfold Exact Lines",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_search",
        "description": (
            "Search inside a folded vault slot using a regular expression (falling back to case-insensitive "
            "substring matching) and return matching lines with line numbers and surrounding context. "
            "Use to locate exact line spans before calling `unbloat_unfold`; skip if you already know the "
            "exact line numbers. Returns formatted match hunks or a no-match notice; errors if `slot_id` "
            "does not exist. Strictly read-only, idempotent, and local."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {
                    "type": "string",
                    "description": "Vault slot identifier returned by `unbloat_fold` (e.g. 's_0123456789ab').",
                },
                "query": {
                    "type": "string",
                    "description": "Regex pattern or case-insensitive keyword to search for within the slot.",
                },
                "context_lines": {
                    "type": "integer",
                    "default": 2,
                    "minimum": 0,
                    "description": "Number of context lines to include before and after each match (integer >= 0, default 2).",
                },
                "max_matches": {
                    "type": "integer",
                    "default": 12,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum matching lines to return (integer 1..200, default 12).",
                },
            },
            "required": ["slot_id", "query"],
        },
        "annotations": {
            "title": "Search Folded Slot",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_board",
        "description": (
            "Manage single-version local whiteboards in the Unbloat vault to avoid repeating stale document "
            "revisions in chat context. Use for specs, plans, or iterative drafts revised across multiple "
            "turns; skip for one-off immutable files (use `unbloat_fold` instead). Actions: `set` saves a "
            "new version (requires `path` or `content`), `patch` applies an exact string replacement "
            "(requires `old_text` and `new_text`), `get` reads the latest version (or a delta since "
            "`since_version`), and `list` returns JSON metadata of all boards. Local disk state only "
            "(no network); `set` and `patch` update current board text while keeping revision history."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["set", "patch", "get", "list"],
                    "description": "Operation to perform: `set` (create/replace board), `patch` (in-place text replacement), `get` (read current content or version delta), or `list` (list all boards as JSON).",
                },
                "name": {
                    "type": "string",
                    "description": "Board identifier (defaults to 'default'). Used by `set`, `patch`, and `get`.",
                },
                "path": {
                    "type": "string",
                    "description": "Local file path to load into the board when `action='set'` (preferred over `content`).",
                },
                "content": {
                    "type": "string",
                    "description": "Inline UTF-8 text to store when `action='set'` and `path` is not provided.",
                },
                "old_text": {
                    "type": "string",
                    "description": "Exact existing substring to replace when `action='patch'`.",
                },
                "new_text": {
                    "type": "string",
                    "description": "Replacement text when `action='patch'`.",
                },
                "replace_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "When `action='patch'`, replace all occurrences of `old_text` instead of only the first (default false).",
                },
                "note": {
                    "type": "string",
                    "description": "Optional short revision note recorded with `set` or `patch`.",
                },
                "since_version": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional previous version integer for `action='get'` to return only changes since that revision.",
                },
            },
            "required": ["action"],
        },
        "annotations": {
            "title": "Manage Versioned Whiteboard",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_branch",
        "description": (
            "Quarantine exploratory debugging or hypothesis attempts into named local vault branches so "
            "failed trials do not bloat the main conversation. Use when testing uncertain fixes or "
            "multi-step investigations; skip for straightforward single-step edits. Actions: `start` opens "
            "a branch with a goal in `text`, `note` appends an attempt in `text`, `resolve` archives the "
            "branch with a final conclusion in `text` and returns a compact summary, and `list` returns "
            "JSON metadata of all branches. Writes local vault state only (non-destructive, no network)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["start", "note", "resolve", "list"],
                    "description": "Branch lifecycle action: `start` (open branch), `note` (log an attempt), `resolve` (close and summarize), or `list` (list all branches as JSON).",
                },
                "name": {
                    "type": "string",
                    "description": "Short branch identifier (defaults to 'exp'). Used by `start`, `note`, and `resolve`.",
                },
                "text": {
                    "type": "string",
                    "description": "Goal description for `start`, attempt details for `note`, or final conclusion for `resolve`.",
                },
            },
            "required": ["action"],
        },
        "annotations": {
            "title": "Quarantine Exploration Branch",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_checkpoint",
        "description": (
            "Evaluate 5-minute prompt-cache break-even economics before running context compaction (`/compact`) "
            "and generate a handoff capsule when compaction is net-profitable. Use before compacting a long "
            "session to avoid paying a cold cache-write penalty on a hot prefix; skip for routine file "
            "reading. Returns a JSON decision report (recommendation, break-even turns, estimated cost "
            "impact, and handoff capsule when profitable). Read-only calculation over local vault state "
            "(no network, does not compact automatically)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "active_context_tokens": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Estimated total tokens currently in the active prompt context window.",
                },
                "reclaimable_tokens": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Estimated tokens that would be removed by compacting now.",
                },
                "expected_remaining_turns": {
                    "type": "integer",
                    "default": 8,
                    "minimum": 1,
                    "description": "Expected number of upcoming turns in this session (integer >= 1, default 8).",
                },
                "provider": {
                    "type": "string",
                    "enum": list(PRICING_PRESETS.keys()),
                    "default": "anthropic-sonnet",
                    "description": "Model provider pricing and prompt-cache TTL preset (default 'anthropic-sonnet').",
                },
            },
            "required": ["active_context_tokens", "reclaimable_tokens"],
        },
        "annotations": {
            "title": "Evaluate Cache-Aware Checkpoint",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_budget",
        "description": (
            "Report current context window utilization tier (OK, CAUTION, HIGH, or CRITICAL), recommended "
            "next action, and local vault disk usage. Use periodically during long coding sessions to monitor "
            "context pressure before hitting limits; use `unbloat_checkpoint` for exact cache break-even math "
            "before compacting. Returns a JSON status object. Strictly read-only, idempotent, and local."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "window_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Total context window capacity of the active model in tokens (e.g. 200000).",
                },
                "used_tokens": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Current number of tokens consumed in the active context window.",
                },
                "expected_remaining_turns": {
                    "type": "integer",
                    "default": 8,
                    "minimum": 1,
                    "description": "Expected remaining turns in this session for action sizing (integer >= 1, default 8).",
                },
                "provider": {
                    "type": "string",
                    "enum": list(PRICING_PRESETS.keys()),
                    "description": "Optional provider pricing and cache-TTL preset to include cost guidance.",
                },
            },
            "required": ["window_tokens", "used_tokens"],
        },
        "annotations": {
            "title": "Check Context Budget",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_stats",
        "description": (
            "Return measured session token savings, fold/unfold/search counts, active vault slots and boards, "
            "idle time since the last turn, and vault disk usage as JSON. Use whenever reporting concrete "
            "Unbloat savings or inspecting vault health; never estimate savings without calling this tool. "
            "Takes no parameters. Strictly read-only, idempotent, and local."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {
            "title": "Get Vault Savings Stats",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "unbloat_prune",
        "description": (
            "Permanently delete older folded vault slots according to age, count, or byte-size retention "
            "rules (at least one of `max_age_days`, `keep_newest`, or `max_bytes` must be provided). "
            "Use when vault disk usage grows large; preview first with `dry_run=true` before deleting, and "
            "do not call while actively referencing older `slot_id` values. Returns a JSON summary of deleted "
            "(or candidate) slots and bytes reclaimed. Destructive local disk operation when `dry_run=false` "
            "(no network); preserves slots referenced by active/resolved branches and never deletes boards or branches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_age_days": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Delete slots older than this many days (non-negative number).",
                },
                "keep_newest": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Retain at most this many newest slots and delete older ones (integer >= 0).",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Delete oldest slots until total vault slot size is at or below this byte limit (integer >= 0).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, preview which slots would be removed without deleting any files (default false).",
                },
            },
            "required": [],
        },
        "annotations": {
            "title": "Prune Old Vault Slots",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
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
