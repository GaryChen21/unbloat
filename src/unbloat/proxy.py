"""Transparent stdio MCP Folding Proxy (`unbloat proxy -- <server-cmd>`).

Sits in front of *any* stdio Model Context Protocol (MCP) server without modifying
the host client or the downstream server. Bulky `tools/call` text responses above
`threshold_tokens` are folded losslessly into the shared Unbloat vault before they
ever enter the LLM context window, while `unbloat_unfold` and `unbloat_search` are
exposed inline so the agent can pull exact verbatim lines on demand.

Works with Claude Code, Antigravity, Cursor, Claude Desktop, Windsurf, Cline,
Codex, Zed, and VS Code Copilot. Zero external dependencies.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from typing import Any, BinaryIO

from .mcp_server import TOOLS_SCHEMA, UnbloatMCPServer
from .tokenizer import count_tokens
from .vault import UnbloatVault

DEFAULT_PROXY_THRESHOLD_TOKENS = 400
LOCAL_TOOL_NAMES = {"unbloat_unfold", "unbloat_search", "unbloat_stats"}


def read_jsonrpc_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, bool]:
    """Read one JSON-RPC message from a binary stream.

    Returns `(message, use_content_length)`. Returns `(None, False)` on EOF.
    Supports both LSP-style `Content-Length` framing and newline-delimited JSON.
    """
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, False
        stripped = raw_line.strip()
        if not stripped:
            continue

        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = stream.readline()
                if not hdr or not hdr.strip():
                    break
            body = b""
            while len(body) < length:
                chunk = stream.read(length - len(body))
                if not chunk:
                    return None, True
                body += chunk
            try:
                return json.loads(body.decode("utf-8", errors="replace")), True
            except json.JSONDecodeError:
                continue

        try:
            return json.loads(stripped.decode("utf-8", errors="replace")), False
        except json.JSONDecodeError:
            continue


def write_jsonrpc_message(stream: BinaryIO, message: dict[str, Any], use_content_length: bool) -> None:
    """Write one JSON-RPC message to a binary stream in the requested framing."""
    encoded = json.dumps(message, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


class MCPFoldingProxy:
    """Stateful message transformer and stdio forwarder for one downstream MCP server."""

    def __init__(
        self,
        vault: UnbloatVault | None = None,
        threshold_tokens: int = DEFAULT_PROXY_THRESHOLD_TOKENS,
        passthrough_tools: set[str] | None = None,
        server_label: str | None = None,
        tool_prefix: str = "",
    ) -> None:
        self.vault = vault or UnbloatVault()
        self.local_server = UnbloatMCPServer(vault=self.vault)
        self.threshold_tokens = max(60, int(threshold_tokens))
        self.passthrough_tools = set(passthrough_tools or ())
        self.server_label = server_label
        self.tool_prefix = tool_prefix

        self._lock = threading.Lock()
        self._pending: dict[Any, tuple[str, str]] = {}
        self._max_pending = 1024
        self._output_schemas: dict[str, Any] = {}

        # Map exposed local tool name -> canonical Unbloat tool name.
        self._local_map: dict[str, str] = {}
        self._local_schemas: list[dict[str, Any]] = []
        for schema in TOOLS_SCHEMA:
            canon = schema["name"]
            if canon in LOCAL_TOOL_NAMES:
                exposed = f"{tool_prefix}{canon}"
                self._local_map[exposed] = canon
                cloned = dict(schema)
                cloned["name"] = exposed
                self._local_schemas.append(cloned)

    def handle_client_message(self, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Process a message from the MCP host client.

        Returns `(direct_reply, forward_to_server)`.
        """
        method = str(msg.get("method", ""))
        req_id = msg.get("id")
        params = msg.get("params") or {}
        # JSON-RPC ids are usually strings or numbers, but the spec leaves the type open.
        # A list or dict id is unhashable and used to raise TypeError inside the proxy's I/O
        # loop, killing the reader thread or the whole bridge.
        hashable_id = req_id is not None and isinstance(req_id, (str, int, float))

        if method == "tools/call":
            tool_name = str(params.get("name", "")) if isinstance(params, dict) else ""
            if tool_name in self._local_map:
                rewritten = dict(msg)
                rewritten_params = dict(params)
                rewritten_params["name"] = self._local_map[tool_name]
                rewritten["params"] = rewritten_params
                return self.local_server.handle_request(rewritten), None
            if hashable_id:
                with self._lock:
                    if len(self._pending) >= self._max_pending and req_id not in self._pending:
                        self._pending.pop(next(iter(self._pending)), None)
                    self._pending[req_id] = ("tools/call", tool_name)
            return None, msg

        if method == "tools/list" and hashable_id:
            with self._lock:
                if len(self._pending) >= self._max_pending and req_id not in self._pending:
                    self._pending.pop(next(iter(self._pending)), None)
                self._pending[req_id] = ("tools/list", "")

        return None, msg

    def handle_server_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Process a message from the downstream MCP server before sending to the host client."""
        req_id = msg.get("id")
        if req_id is None or not isinstance(req_id, (str, int, float)):
            return msg

        # Pop BEFORE the error check: a downstream `{"error": ...}` never carried a
        # `result`, so its pending entry leaked forever (one dict entry per failed call).
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if "result" not in msg or pending is None:
            return msg

        method, tool_name = pending
        result = msg.get("result")
        if not isinstance(result, dict):
            return msg

        if method == "tools/list":
            tools = list(result.get("tools") or [])
            with self._lock:
                for tool in tools:
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                        self._output_schemas[tool["name"]] = tool.get("outputSchema")
            existing_names = {t.get("name") for t in tools if isinstance(t, dict)}
            for schema in self._local_schemas:
                if schema["name"] not in existing_names:
                    tools.append(schema)
            out = dict(msg)
            out["result"] = dict(result, tools=tools)
            return out

        if method == "tools/call":
            return self._maybe_fold_tool_result(msg, result, tool_name)

        return msg

    def _maybe_fold_tool_result(
        self, msg: dict[str, Any], result: dict[str, Any], tool_name: str
    ) -> dict[str, Any]:
        if tool_name in self.passthrough_tools or tool_name in self._local_map:
            return msg

        content = result.get("content")
        if not isinstance(content, list) or not content:
            return msg

        text_parts: list[str] = []
        non_text_blocks: list[Any] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
            else:
                non_text_blocks.append(item)

        if not text_parts:
            return msg

        combined = "\n".join(text_parts)
        if combined.lstrip().startswith("[UNBLOAT:"):
            return msg

        if count_tokens(combined) < self.threshold_tokens:
            return msg

        prefix = f"{self.server_label}:" if self.server_label else ""
        label = f"mcp:{prefix}{tool_name or 'tool'}"
        try:
            folded = self.vault.fold(content=combined, label=label)
        except Exception:
            return msg

        if not folded.folded:
            return msg

        new_content: list[Any] = [{"type": "text", "text": folded.rendered}, *non_text_blocks]
        new_result = dict(result, content=new_content)
        # Drop huge duplicate structuredContent so hosts do not double-bill the raw JSON payload.
        structured = new_result.get("structuredContent")
        if structured is not None:
            with self._lock:
                known = (tool_name or "") in self._output_schemas
                has_schema = bool(self._output_schemas.get(tool_name or ""))
            try:
                if has_schema:
                    # The tool promised this shape via outputSchema; dropping it makes
                    # strict MCP clients reject the CALL, not just the payload.
                    pass
                elif not known and len(json.dumps(structured, ensure_ascii=False)) >= self.threshold_tokens * 4:
                    # Schema never observed (client called tools/call before this proxy saw
                    # tools/list): keep it rather than strip a field we cannot vouch for.
                    pass
                elif len(json.dumps(structured, ensure_ascii=False)) >= self.threshold_tokens * 4:
                    new_result.pop("structuredContent", None)
            except Exception:
                pass
        return dict(msg, result=new_result)

    def serve(
        self,
        command: list[str],
        client_in: BinaryIO | None = None,
        client_out: BinaryIO | None = None,
    ) -> int:
        """Spawn the downstream MCP server and bridge stdin/stdout until EOF."""
        if not command:
            raise ValueError("Provide a downstream MCP server command after `unbloat proxy -- <cmd>`.")

        cin = client_in or sys.stdin.buffer
        cout = client_out or sys.stdout.buffer
        out_lock = threading.Lock()
        client_framing = {"content_length": False}
        framing_set = {"done": False}
        server_framing = {"content_length": False}

        spawn = _resolve_command(command)
        err_stream = getattr(sys.stderr, "buffer", None)
        proc = subprocess.Popen(
            spawn,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err_stream,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def send_client(payload: dict[str, Any]) -> None:
            with out_lock:
                try:
                    write_jsonrpc_message(cout, payload, client_framing["content_length"])
                except BrokenPipeError:
                    pass

        def pump_server() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    msg, server_cl = read_jsonrpc_message(proc.stdout)
                    if msg is None:
                        break
                    if server_cl:
                        server_framing["content_length"] = True
                    transformed = self.handle_server_message(msg)
                    send_client(transformed)
            except Exception as exc:  # a malformed downstream frame must not kill the bridge
                print(f"unbloat proxy: downstream read failed: {exc}", file=sys.stderr)
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        server_thread = threading.Thread(target=pump_server, daemon=True)
        server_thread.start()

        try:
            while True:
                msg, use_cl = read_jsonrpc_message(cin)
                if msg is None:
                    break
                if not framing_set["done"]:
                    client_framing["content_length"] = use_cl
                    framing_set["done"] = True
                try:
                    direct_reply, forward = self.handle_client_message(msg)
                except Exception as exc:
                    # A single unparseable client frame used to escape the loop and end the
                    # bridge with a traceback; answer and keep serving instead.
                    print(f"unbloat proxy: client message failed: {exc}", file=sys.stderr)
                    continue
                if direct_reply is not None:
                    send_client(direct_reply)
                if forward is not None:
                    try:
                        write_jsonrpc_message(proc.stdin, forward, server_framing["content_length"])
                    except BrokenPipeError:
                        break
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            server_thread.join(timeout=2.0)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return int(proc.returncode or 0)


def _resolve_command(command: list[str]) -> list[str]:
    """Windows cannot exec `npx.cmd`/`npm.cmd` shims directly (WinError 2) - route via cmd /c."""
    if not command or sys.platform != "win32":
        return list(command)
    resolved = shutil.which(command[0])
    if resolved and resolved.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", *command]
    return list(command)


def run_mcp_proxy(
    command: list[str],
    root_dir: str | None = None,
    threshold_tokens: int = DEFAULT_PROXY_THRESHOLD_TOKENS,
    passthrough_tools: set[str] | None = None,
    server_label: str | None = None,
    tool_prefix: str = "",
) -> int:
    vault = UnbloatVault(root_dir=root_dir)
    proxy = MCPFoldingProxy(
        vault=vault,
        threshold_tokens=threshold_tokens,
        passthrough_tools=passthrough_tools,
        server_label=server_label,
        tool_prefix=tool_prefix,
    )
    return proxy.serve(command)
