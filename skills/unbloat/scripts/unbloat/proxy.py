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
import os
import shutil
import subprocess
import sys
import threading
from typing import Any, BinaryIO

from .mcp_server import TOOLS_SCHEMA, UnbloatMCPServer, encode_jsonrpc
from .tokenizer import count_tokens
from .vault import UnbloatVault

DEFAULT_PROXY_THRESHOLD_TOKENS = 400
LOCAL_TOOL_NAMES = {"unbloat_unfold", "unbloat_search", "unbloat_stats"}


Message = dict[str, Any]
Frame = Message | list[Any]  # a single message or a JSON-RPC batch


MAX_JSONRPC_BODY_BYTES = 64 * 1024 * 1024


def _is_valid_jsonrpc_id(req_id: Any) -> bool:
    """True for hashable JSON-RPC scalar ids, excluding bool (since True == 1 in Python dicts)."""
    return req_id is not None and not isinstance(req_id, bool) and isinstance(req_id, (str, int, float))


def _decode_frame(raw: bytes) -> Frame | None:
    """Decode one frame, or return None for text that is not a JSON-RPC message.

    A server that prints `8080` or `null` to stdout emits valid JSON that is not a message. It is
    skipped like any other log line; `null` in particular must not look like end of file.
    """
    try:
        frame = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return frame if isinstance(frame, (dict, list)) else None


def read_jsonrpc_message(stream: BinaryIO) -> tuple[Frame | None, bool]:
    """Read one JSON-RPC message or batch from a binary stream.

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
            if length < 0 or length > MAX_JSONRPC_BODY_BYTES:
                raise ValueError(
                    f"Invalid Content-Length {length}: must be between 0 and {MAX_JSONRPC_BODY_BYTES}."
                )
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
            frame = _decode_frame(body)
            if frame is not None:
                return frame, True
            continue

        frame = _decode_frame(stripped)
        if frame is not None:
            return frame, False


def write_jsonrpc_message(stream: BinaryIO, message: Frame, use_content_length: bool) -> None:
    """Write one JSON-RPC message or batch to a binary stream in the requested framing."""
    encoded = encode_jsonrpc(message)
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
        self.client_still_open = False  # set by `serve`: the client's stdin was still open on return

        self._lock = threading.Lock()
        self._pending: dict[Any, tuple[str, str]] = {}
        self._max_pending = 1024
        # Every request forwarded downstream and not answered yet, so each one can be failed
        # explicitly if the server exits. `None` once the server is gone.
        self._inflight: dict[Any, None] | None = {}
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
        hashable_id = _is_valid_jsonrpc_id(req_id)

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
            cursor = params.get("cursor") if isinstance(params, dict) else None
            with self._lock:
                if len(self._pending) >= self._max_pending and req_id not in self._pending:
                    self._pending.pop(next(iter(self._pending)), None)
                self._pending[req_id] = ("tools/list", "" if cursor is None else "next-page")

        return None, msg

    def handle_server_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Process a message from the downstream MCP server before sending to the host client."""
        req_id = msg.get("id")
        if not _is_valid_jsonrpc_id(req_id):
            return msg
        if "method" in msg:
            # The server's own request (`roots/list`, `sampling/createMessage`). Both sides number
            # their requests independently, so it may share an id with a pending client call.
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
            if tool_name == "next-page":
                return msg  # page one already listed the unbloat tools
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

    def handle_client_frame(self, frame: Frame) -> tuple[Frame | None, Frame | None]:
        """`handle_client_message` for a message or a batch.

        Local tools and the downstream server answer separately, so a batch that mixes both gets
        two reply frames. Clients match replies by id.
        """
        if isinstance(frame, dict):
            return self.handle_client_message(frame)
        replies: list[Any] = []
        forwards: list[Any] = []
        for item in frame:
            reply, forward = self.handle_client_message(item) if isinstance(item, dict) else (None, item)
            if reply is not None:
                replies.append(reply)
            if forward is not None:
                forwards.append(forward)
        return replies or None, forwards or None

    def handle_server_frame(self, frame: Frame) -> Frame:
        """`handle_server_message` for a message or a batch."""
        if isinstance(frame, dict):
            return self.handle_server_message(frame)
        return [self.handle_server_message(item) if isinstance(item, dict) else item for item in frame]

    def _track_inflight(self, frame: Frame) -> list[Message]:
        """Register the requests in a frame about to be forwarded.

        Returns error replies instead when the downstream server has already exited.
        """
        ids = [
            item["id"]
            for item in (frame if isinstance(frame, list) else [frame])
            if isinstance(item, dict) and "method" in item and _is_valid_jsonrpc_id(item.get("id"))
        ]
        with self._lock:
            if self._inflight is None:
                return [_server_gone_error(req_id) for req_id in ids]
            for req_id in ids:
                if len(self._inflight) >= self._max_pending:
                    self._inflight.pop(next(iter(self._inflight)))
                self._inflight[req_id] = None
        return []

    def _settle_inflight(self, frame: Frame) -> None:
        with self._lock:
            for item in frame if isinstance(frame, list) else [frame]:
                if self._inflight and isinstance(item, dict) and "method" not in item:
                    if _is_valid_jsonrpc_id(item.get("id")):
                        self._inflight.pop(item["id"], None)

    def _fail_inflight(self) -> list[Message]:
        """Mark the server as gone and return one error reply per unanswered request."""
        with self._lock:
            waiting = list(self._inflight or ())
            self._inflight = None
        return [_server_gone_error(req_id) for req_id in waiting]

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

        def send_client(payload: Frame) -> None:
            with out_lock:
                try:
                    write_jsonrpc_message(cout, payload, client_framing["content_length"])
                except (OSError, ValueError):
                    pass  # client closed the pipe (Windows raises OSError, not BrokenPipeError)

        finished = threading.Event()

        def pump_server() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    try:
                        msg, server_cl = read_jsonrpc_message(proc.stdout)
                    except (OSError, ValueError) as exc:
                        print(f"unbloat proxy: downstream read failed: {exc}", file=sys.stderr)
                        break
                    if msg is None:
                        break
                    if server_cl:
                        server_framing["content_length"] = True
                    self._settle_inflight(msg)
                    try:
                        msg = self.handle_server_frame(msg)
                    except Exception as exc:
                        # Folding is optional, the reply is not: relay it unchanged.
                        print(f"unbloat proxy: relaying a message unmodified: {exc}", file=sys.stderr)
                    send_client(msg)
            finally:
                for error in self._fail_inflight():
                    send_client(error)
                finished.set()

        def pump_client() -> None:
            assert proc.stdin is not None
            try:
                while True:
                    try:
                        msg, use_cl = read_jsonrpc_message(cin)
                    except (OSError, ValueError):
                        break
                    if msg is None:
                        break
                    if not framing_set["done"]:
                        client_framing["content_length"] = use_cl
                        framing_set["done"] = True
                    try:
                        direct_reply, forward = self.handle_client_frame(msg)
                    except Exception as exc:
                        # A single unparseable client frame used to escape the loop and end the
                        # bridge with a traceback; forward it untouched and keep serving instead.
                        print(f"unbloat proxy: forwarding a message unmodified: {exc}", file=sys.stderr)
                        direct_reply, forward = None, msg
                    if direct_reply is not None:
                        send_client(direct_reply)
                    if forward is None:
                        continue
                    errors = self._track_inflight(forward)
                    for error in errors:
                        send_client(error)
                    if errors:
                        continue
                    try:
                        write_jsonrpc_message(proc.stdin, forward, server_framing["content_length"])
                    except (OSError, ValueError):
                        break  # the server stopped reading; pump_server answers what is left
            finally:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
                # Let the server finish the requests it already has before shutting down.
                server_thread.join(timeout=2.0)
                finished.set()

        # Either side can end the session. Reading the client on the main thread left the proxy
        # blocked on stdin after the server had died, with the client waiting for a reply.
        server_thread = threading.Thread(target=pump_server, daemon=True)
        client_thread = threading.Thread(target=pump_client, daemon=True)
        server_thread.start()
        client_thread.start()
        try:
            while not finished.wait(0.5):
                pass  # a wait without a timeout ignores Ctrl+C on Windows
        finally:
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    _kill_proxy_process_tree(proc)
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    _kill_proxy_process_tree(proc)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            server_thread.join(timeout=2.0)
            client_thread.join(timeout=0.2)
        self.client_still_open = client_thread.is_alive()
        return int(proc.returncode or 0)


def _kill_proxy_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the downstream MCP server and any child processes (important for Windows cmd /c shims)."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _server_gone_error(req_id: Any) -> Message:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32000, "message": "The MCP server behind `unbloat proxy` exited before answering."},
    }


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
    code = proxy.serve(command)
    if proxy.client_still_open:
        # The server died first and a daemon thread is still blocked on stdin. A normal interpreter
        # shutdown can abort on that thread's buffer lock, so leave directly. Vault writes are done.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
        os._exit(code)
    return code
