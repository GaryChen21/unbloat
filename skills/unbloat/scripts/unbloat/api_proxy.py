"""Cache-TTL-aware HTTP/API reverse proxy (`unbloat api-proxy`).

Sits between any LLM client/agent and an upstream OpenAI-compatible or Anthropic
Messages API endpoint (e.g. `ANTHROPIC_BASE_URL=http://127.0.0.1:8787` or
`OPENAI_BASE_URL=http://127.0.0.1:8787/v1`). Unlike MCP/CLI hooks, this layer can
physically rewrite historical `messages[]` payloads before they reach the provider.

Modes:
  - `cache-safe` (default): While the provider's prompt cache is HOT
    (`elapsed < ttl_seconds`), only folds brand-new bulky tool results *after* the
    last assistant message so the cached prefix is never invalidated. Once the cache
    cools (`elapsed >= ttl_seconds`) or on the first request, folds all eligible
    bulky tool results across the conversation.
  - `aggressive`: Folds all bulky tool results on every request (best for uncached
    endpoints or when approaching the context window ceiling).
  - `observe`: Never mutates requests; records and returns what would be folded.

Security & streaming:
  - Binds to `127.0.0.1` by default (loopback only).
  - Never logs or persists request headers (`Authorization`, `x-api-key`, etc.).
  - Streams response bytes (including SSE `text/event-stream`) directly without buffering.
  - Zero external dependencies (Python stdlib only).
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from typing import Any, Iterator

from . import __version__
from .tokenizer import count_tokens
from .vault import UnbloatVault, dumps_utf8_safe

DEFAULT_API_PROXY_HOST = "127.0.0.1"
DEFAULT_API_PROXY_PORT = 8787
DEFAULT_API_PROXY_THRESHOLD = 400
DEFAULT_API_PROXY_TTL = 300

MAX_PROXY_BODY_BYTES = 64 * 1024 * 1024  # refuse absurd Content-Length instead of buffering it


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Relay 3xx instead of following it.

    The default handler followed a redirect with a GET to whatever host the upstream named
    while replaying the caller's Authorization / x-api-key headers, leaking the key to a
    third origin. A 3xx now surfaces as HTTPError and is passed through verbatim.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})


class _BadRequestError(ValueError):
    """Raised when a client request fails HTTP framing validation (HTTP 400)."""


def _hop_by_hop_headers(headers: Any) -> frozenset[str]:
    """Return static RFC 9110 hop-by-hop headers plus any nominated in `Connection`."""
    dynamic: set[str] = set()
    get_all = getattr(headers, "get_all", None)
    conn_vals = get_all("Connection") if callable(get_all) else None
    if conn_vals is None:
        single = headers.get("Connection") if hasattr(headers, "get") else None
        conn_vals = [single] if single else []
    for raw_val in conn_vals:
        if not isinstance(raw_val, str):
            continue
        for token in raw_val.split(","):
            tok = token.strip().lower()
            if tok:
                dynamic.add(tok)
    return _HOP_BY_HOP | dynamic if dynamic else _HOP_BY_HOP


def _is_safe_request_target(target: str) -> bool:
    """Validate an HTTP request target against SSRF, authority confusion, and path traversal."""
    if not target or not target.startswith("/") or target.startswith("//"):
        return False
    if "\\" in target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return False
    path_part = urlsplit(target).path
    if "@" in path_part or "\\" in path_part:
        return False
    decoded = path_part
    for _ in range(2):
        if "\\" in decoded or "@" in decoded or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
            return False
        if any(seg == ".." for seg in decoded.split("/")):
            return False
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if "\\" in decoded or "@" in decoded or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
        return False
    if any(seg == ".." for seg in decoded.split("/")):
        return False
    return True


def _extract_tool_names(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map tool_use_id / tool_call_id / call_id -> tool name for clean slot labels."""
    mapping: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        # OpenAI Responses API: {"type": "function_call", "call_id": "...", "name": "..."}
        if msg.get("type") == "function_call":
            cid = str(msg.get("call_id") or msg.get("id") or "")
            name = str(msg.get("name") or "")
            if cid and name:
                mapping[cid] = name
            continue
        # Anthropic tool_use blocks
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    tid = str(blk.get("id") or "")
                    name = str(blk.get("name") or "")
                    if tid and name:
                        mapping[tid] = name
        # OpenAI tool_calls array
        tcalls = msg.get("tool_calls")
        if isinstance(tcalls, list):
            for tc in tcalls:
                if isinstance(tc, dict):
                    tid = str(tc.get("id") or "")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or "")
                    if tid and name:
                        mapping[tid] = name
    return mapping


def _last_assistant_index(messages: list[dict[str, Any]]) -> int:
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if isinstance(m, dict) and (
            m.get("role") == "assistant" or m.get("type") in ("function_call", "reasoning")
        ):
            return i
    return -1


_VOLATILE_KEYS = ("cache_control",)


def _strip_volatile(obj: Any) -> Any:
    """Drop fields that change between otherwise identical requests.

    `cache_control` markers are attached/removed by the client per turn; hashing them made
    the session key rotate every turn, so a "sticky" rewrite never matched and the hot
    prefix cache broke.
    """
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in _VOLATILE_KEYS}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _first_user_text(msgs: list[Any]) -> Any:
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            return m.get("content")
    return None


def derive_session_key(payload: dict[str, Any], header_session: str | None = None) -> str:
    """Derive a stable per-conversation session key without requiring custom client headers.

    Anchored on the system prompt (Anthropic top-level `system`, OpenAI Chat Completions
    `system`/`developer` messages, or OpenAI Responses API `instructions`) **and the first user
    turn**, so separate conversations never collide even if they start with the same user greeting.
    Volatile keys (`cache_control`) are stripped before hashing.
    """
    if header_session and header_session.strip():
        return header_session.strip()
    sys_part = _strip_volatile(payload.get("system"))
    if sys_part is None and payload.get("instructions") is not None:
        sys_part = _strip_volatile(payload.get("instructions"))
    msgs = payload.get("messages")
    inp = payload.get("input")
    seq = msgs if isinstance(msgs, list) else (inp if isinstance(inp, list) else None)
    if sys_part is None and isinstance(seq, list):
        sys_msgs = [
            _strip_volatile(m.get("content"))
            for m in seq
            if isinstance(m, dict) and m.get("role") in ("system", "developer")
        ]
        if sys_msgs:
            sys_part = sys_msgs
    first_user = _first_user_text(seq) if isinstance(seq, list) else None
    if first_user is None:
        if isinstance(inp, str):
            first_user = inp
        elif isinstance(seq, list) and seq:
            first_user = _strip_volatile(seq[0])
    raw = json.dumps(
        {"system": sys_part, "first_user": _strip_volatile(first_user)},
        sort_keys=True,
        ensure_ascii=False,
    )
    return "sess_" + hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _content_key(tool_id: str, text: str) -> str:
    h = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{tool_id}:{h}"


def rewrite_request_payload(
    payload: dict[str, Any],
    vault: UnbloatVault,
    threshold_tokens: int = DEFAULT_API_PROXY_THRESHOLD,
    mode: str = "cache-safe",
    cache_is_hot: bool = False,
    sticky_digests: dict[str, str] | None = None,
) -> tuple[dict[str, Any], int, int]:
    """Rewrite eligible bulky tool results in an OpenAI or Anthropic request payload.

    Preserves byte-identical prompt prefixes across stateless multi-request clients:
    any `(tool_id, content_hash)` previously rewritten in `sticky_digests` is ALWAYS
    re-applied with the exact same full structural digest on every subsequent request
    (never reverting to raw and never degrading to `(cached-ref)`).

    Returns `(updated_payload, folded_count, saved_tokens)`.
    """
    if isinstance(payload.get("messages"), list) and payload["messages"]:
        container_key = "messages"
        messages = payload["messages"]
    elif isinstance(payload.get("input"), list) and payload["input"]:
        container_key = "input"
        messages = payload["input"]
    else:
        return payload, 0, 0
    if mode not in ("cache-safe", "aggressive", "observe"):
        raise ValueError(f"Unsupported mode '{mode}'. Choose cache-safe, aggressive, or observe.")

    threshold = max(60, int(threshold_tokens))
    last_asst = _last_assistant_index(messages)
    new_fold_start = (last_asst + 1) if (mode == "cache-safe" and cache_is_hot) else 0
    sticky = sticky_digests if sticky_digests is not None else {}

    tool_names = _extract_tool_names(messages)
    updated: dict[str, Any] | None = None
    folded_count = 0
    saved_tokens = 0

    def ensure_copy() -> list[dict[str, Any]]:
        nonlocal updated
        if updated is None:
            updated = copy.deepcopy(payload)
        return updated[container_key]

    def resolve_rewrite(idx: int, tid: str, label: str, text: str) -> tuple[str | None, int]:
        """Return `(replacement_text, saved_tokens)` or `(None, 0)` if untouched."""
        if text.lstrip().startswith("[UNBLOAT:"):
            return None, 0
        ckey = _content_key(tid, text)
        # 1. Sticky consistency: replay exact prior digest so prompt prefix NEVER mutates.
        if mode != "observe" and ckey in sticky:
            prior = sticky[ckey]
            return prior, max(0, count_tokens(text) - count_tokens(prior))
        # 2. Only fold newly-eligible turns (respecting hot-cache boundary in cache-safe mode).
        if idx < new_fold_start:
            return None, 0
        raw_tok = count_tokens(text)
        if raw_tok < threshold:
            return None, 0
        if mode == "observe":
            return "", max(0, int(raw_tok * 0.80))
        try:
            res = vault.fold(content=text, label=label, allow_cached_ref=False)
        except Exception:
            return None, 0
        if not res.folded:
            return None, 0
        sticky[ckey] = res.rendered
        return res.rendered, res.saved_tokens

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", ""))

        # OpenAI Responses API format: {"type": "function_call_output", "call_id": "...", "output": "..."}
        if container_key == "input" and msg.get("type") == "function_call_output":
            out_val = msg.get("output")
            if isinstance(out_val, str):
                text = out_val
                is_list = False
            elif isinstance(out_val, list):
                text_parts = [
                    c.get("text", "")
                    for c in out_val
                    if isinstance(c, dict)
                    and c.get("type") in ("input_text", "output_text", "text")
                    and isinstance(c.get("text"), str)
                ]
                if not text_parts or len(text_parts) != len(out_val):
                    continue
                text = "\n".join(text_parts)
                is_list = True
            else:
                continue
            tid = str(msg.get("call_id") or "")
            label = f"api:{tool_names.get(tid) or 'function_call_output'}"
            repl, saved = resolve_rewrite(idx, tid, label, text)
            if repl is not None:
                if mode != "observe":
                    target_item = ensure_copy()[idx]
                    target_item["output"] = [{"type": "input_text", "text": repl}] if is_list else repl
                folded_count += 1
                saved_tokens += saved
            continue

        # OpenAI format: {"role": "tool", "tool_call_id": "...", "content": "..."}
        if role == "tool" and isinstance(msg.get("content"), str):
            text = msg["content"]
            tid = str(msg.get("tool_call_id") or "")
            label = f"api:{tool_names.get(tid) or msg.get('name') or 'tool'}"
            repl, saved = resolve_rewrite(idx, tid, label, text)
            if repl is not None:
                if mode != "observe":
                    ensure_copy()[idx]["content"] = repl
                folded_count += 1
                saved_tokens += saved
            continue

        # Anthropic format: {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "...", "content": ...}]}
        content = msg.get("content")
        if role == "user" and isinstance(content, list):
            for b_idx, blk in enumerate(content):
                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                    continue
                inner = blk.get("content")
                if isinstance(inner, str):
                    text = inner
                    is_list = False
                elif isinstance(inner, list):
                    text_parts = [
                        c.get("text", "")
                        for c in inner
                        if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
                    ]
                    if not text_parts or len(text_parts) != len(inner):
                        continue  # preserve mixed image/document tool_result blocks untouched
                    text = "\n".join(text_parts)
                    is_list = True
                else:
                    continue

                tid = str(blk.get("tool_use_id") or "")
                label = f"api:{tool_names.get(tid) or 'tool_result'}"
                repl, saved = resolve_rewrite(idx, tid, label, text)
                if repl is not None:
                    if mode != "observe":
                        target_blk = ensure_copy()[idx]["content"][b_idx]
                        target_blk["content"] = [{"type": "text", "text": repl}] if is_list else repl
                    folded_count += 1
                    saved_tokens += saved

    return (updated if updated is not None else payload), folded_count, saved_tokens


class APIProxyState:
    """Thread-safe shared state for the HTTP reverse proxy."""

    MAX_STICKY_SESSIONS = 128

    def __init__(
        self,
        upstream: str,
        vault: UnbloatVault,
        threshold_tokens: int = DEFAULT_API_PROXY_THRESHOLD,
        mode: str = "cache-safe",
        ttl_seconds: int = DEFAULT_API_PROXY_TTL,
        max_sessions: int = MAX_STICKY_SESSIONS,
        session_ttl_seconds: int | None = None,
    ) -> None:
        if not upstream.startswith(("http://", "https://")):
            raise ValueError(f"Upstream URL must start with http:// or https://, got: {upstream}")
        if mode not in ("cache-safe", "aggressive", "observe"):
            raise ValueError(f"Unsupported mode '{mode}'. Choose cache-safe, aggressive, or observe.")
        self.upstream = upstream.rstrip("/")
        self.vault = vault
        self.threshold_tokens = max(60, int(threshold_tokens))
        self.mode = mode
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.max_sessions = max(1, int(max_sessions))
        self.session_ttl_seconds = (
            max(0, int(session_ttl_seconds))
            if session_ttl_seconds is not None
            else max(self.ttl_seconds * 4, 1800)
        )
        self._lock = threading.Lock()
        self._last_seen: dict[str, float] = {}
        self._sticky_digests: dict[str, dict[str, str]] = {}
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_waiters: dict[str, int] = {}
        self.requests_proxied = 0
        self.messages_folded = 0
        self.tokens_saved = 0

    def _is_session_busy_locked(self, key: str) -> bool:
        if self._session_waiters.get(key, 0) > 0:
            return True
        lk = self._session_locks.get(key)
        return lk is not None and lk.locked()

    def _prune_stale_sessions_locked(self, now: float) -> int:
        """Evict sessions idle past `session_ttl_seconds`. Caller must hold `self._lock`."""
        if self.session_ttl_seconds <= 0:
            return 0
        stale = [
            key
            for key, seen_at in self._last_seen.items()
            if (now - seen_at) >= self.session_ttl_seconds
            and not self._is_session_busy_locked(key)
        ]
        for key in stale:
            self._last_seen.pop(key, None)
            self._sticky_digests.pop(key, None)
            self._session_locks.pop(key, None)
            self._session_waiters.pop(key, None)
        return len(stale)

    def session_lock_for(self, session_key: str) -> threading.Lock:
        """Return a per-session lock so concurrent turns of the same session never race."""
        with self._lock:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
            return lock

    @contextmanager
    def hold_session_lock(self, session_key: str) -> Iterator[None]:
        """Acquire a per-session lock while tracking active waiters so pruning never races."""
        with self._lock:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
            self._session_waiters[session_key] = self._session_waiters.get(session_key, 0) + 1
        try:
            with lock:
                yield
        finally:
            with self._lock:
                rem = self._session_waiters.get(session_key, 1) - 1
                if rem <= 0:
                    self._session_waiters.pop(session_key, None)
                else:
                    self._session_waiters[session_key] = rem

    def sticky_map_for(self, session_key: str, now: float | None = None) -> dict[str, str]:
        """Per-session rewrite memory with TTL sweep and bounded LRU eviction under lock."""
        ts = now if now is not None else time.time()
        with self._lock:
            self._prune_stale_sessions_locked(ts)
            entry = self._sticky_digests.get(session_key)
            if entry is None:
                entry = {}
                while len(self._sticky_digests) >= self.max_sessions:
                    candidates = [
                        k
                        for k in self._sticky_digests
                        if k != session_key and not self._is_session_busy_locked(k)
                    ]
                    if not candidates:
                        break
                    oldest = min(candidates, key=lambda k: self._last_seen.get(k, 0.0))
                    self._sticky_digests.pop(oldest, None)
                    self._last_seen.pop(oldest, None)
                    self._session_locks.pop(oldest, None)
                    self._session_waiters.pop(oldest, None)
                self._sticky_digests[session_key] = entry
            return entry

    def is_cache_hot_and_touch(self, session_key: str, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        with self._lock:
            self._prune_stale_sessions_locked(ts)
            prev = self._last_seen.get(session_key)
            self._last_seen[session_key] = ts
            if prev is None or self.ttl_seconds <= 0:
                return False
            return (ts - prev) < self.ttl_seconds

    def record(self, folded: int, saved: int) -> None:
        with self._lock:
            self.requests_proxied += 1
            self.messages_folded += folded
            self.tokens_saved += saved

    def stats(self, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._lock:
            self._prune_stale_sessions_locked(ts)
            proxy_info = {
                "upstream": self.upstream,
                "mode": self.mode,
                "threshold_tokens": self.threshold_tokens,
                "cache_ttl_seconds": self.ttl_seconds,
                "session_ttl_seconds": self.session_ttl_seconds,
                "requests_proxied": self.requests_proxied,
                "messages_folded": self.messages_folded,
                "tokens_saved_by_proxy": self.tokens_saved,
                "active_sessions": len(self._last_seen),
            }
        return {"proxy": proxy_info, "vault": self.vault.stats()}


def create_api_proxy_server(
    host: str = DEFAULT_API_PROXY_HOST,
    port: int = DEFAULT_API_PROXY_PORT,
    upstream: str = "https://api.anthropic.com",
    root_dir: str | None = None,
    threshold_tokens: int = DEFAULT_API_PROXY_THRESHOLD,
    mode: str = "cache-safe",
    ttl_seconds: int = DEFAULT_API_PROXY_TTL,
    vault: UnbloatVault | None = None,
) -> ThreadingHTTPServer:
    """Create (without starting) a `ThreadingHTTPServer` for `unbloat api-proxy`."""
    state = APIProxyState(
        upstream=upstream,
        vault=vault or UnbloatVault(root_dir=root_dir),
        threshold_tokens=threshold_tokens,
        mode=mode,
        ttl_seconds=ttl_seconds,
    )

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Stay quiet and never risk logging sensitive headers or paths.
            return

        def _read_request_body(self) -> bytes:
            """Read a request body, honouring `Transfer-Encoding: chunked`.

            Reading only Content-Length meant a chunked request looked like an empty body:
            the proxy forwarded `{}` and every fold was skipped without a word.
            """
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                total_read = 0
                while True:
                    size_line = self.rfile.readline(65537)
                    if not size_line:
                        break
                    size_txt = size_line.strip().split(b";", 1)[0]
                    try:
                        size = int(size_txt, 16)
                    except ValueError:
                        # A bad size line used to return the partial body while the rest of
                        # the chunked stream stayed in rfile, where HTTP/1.1 keep-alive parsed
                        # it as the next request line.
                        self.close_connection = True
                        raise ValueError("malformed chunked request body")
                    if size < 0 or total_read + size > MAX_PROXY_BODY_BYTES:
                        self.close_connection = True
                        raise ValueError(f"chunked request body above the {MAX_PROXY_BODY_BYTES} byte proxy ceiling")
                    if size == 0:
                        while True:
                            trailer = self.rfile.readline(65537)
                            if not trailer or trailer in (b"\r\n", b"\n"):
                                break
                        break
                    buf = bytearray()
                    remaining = size
                    while remaining > 0:
                        part = self.rfile.read(remaining)
                        if not part:
                            self.close_connection = True
                            raise ValueError("premature EOF in chunked request body")
                        buf.extend(part)
                        remaining -= len(part)
                    total_read += len(buf)
                    chunks.append(bytes(buf))
                    trailer_crlf = self.rfile.readline(4)
                    if trailer_crlf not in (b"\r\n", b"\n"):
                        self.close_connection = True
                        raise ValueError("malformed chunked request body: missing chunk terminator")
                return b"".join(chunks)
            raw_cl = self.headers.get("Content-Length")
            if raw_cl is None:
                content_len = 0
            else:
                try:
                    content_len = int(raw_cl.strip())
                except ValueError:
                    self.close_connection = True
                    raise _BadRequestError("invalid Content-Length")
            if content_len < 0:
                self.close_connection = True
                raise _BadRequestError("invalid negative Content-Length")
            if content_len > MAX_PROXY_BODY_BYTES:
                self.close_connection = True
                raise ValueError(f"request body above the {MAX_PROXY_BODY_BYTES} byte proxy ceiling")
            return self.rfile.read(content_len) if content_len > 0 else b""

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _proxy(self, method: str) -> None:
            # One handler instance serves every request of a keep-alive connection, so a value left
            # over from the previous response made an upstream failure close the socket silently.
            self._headers_sent = False
            raw_target = ""
            raw_rl = getattr(self, "raw_requestline", b"")
            if isinstance(raw_rl, bytes) and raw_rl:
                parts = raw_rl.decode("iso-8859-1", errors="replace").split()
                if len(parts) >= 2:
                    raw_target = parts[1]
            if not _is_safe_request_target(self.path) or (raw_target and not _is_safe_request_target(raw_target)):
                self.close_connection = True
                self._send_json(400, {"error": "Bad Request: invalid or unsafe request target"})
                return
            if method == "GET" and self.path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "version": __version__,
                    "upstream": state.upstream,
                    "mode": state.mode,
                })
                return
            if method == "GET" and self.path == "/_unbloat/stats":
                self._send_json(200, state.stats())
                return

            try:
                body = self._read_request_body()
            except _BadRequestError as exc:
                self.close_connection = True
                self._send_json(400, {"error": f"Bad Request: {exc}"})
                return
            except ValueError as exc:
                self.close_connection = True
                self._send_json(413, {"error": f"Unbloat upstream proxy error: {exc}"})
                return
            folded_count = 0
            saved_tokens = 0
            # Clients that compress request bodies (some SDKs and proxies send
            # Content-Encoding: gzip) used to sail through unparsed: json.loads threw, the
            # error was swallowed, and folding silently no-oped on every request.
            decompressed = False
            if body:
                encoding = (self.headers.get("Content-Encoding") or "").lower()
                if "gzip" in encoding:
                    try:
                        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
                            inflated = gz.read(MAX_PROXY_BODY_BYTES + 1)
                    except Exception:
                        inflated = None
                    if inflated is not None:
                        if len(inflated) > MAX_PROXY_BODY_BYTES:
                            self.close_connection = True
                            self._send_json(
                                413,
                                {
                                    "error": (
                                        "Unbloat upstream proxy error: decompressed request body "
                                        f"above the {MAX_PROXY_BODY_BYTES} byte proxy ceiling"
                                    )
                                },
                            )
                            return
                        body = inflated
                        decompressed = True

            # Match on the PATH, never on the raw request target: Claude Code sends
            # `POST /v1/messages?beta=true`, so `.endswith("/messages")` was always false
            # and the proxy silently folded nothing.
            req_path = urlsplit(self.path).path
            ctype = (self.headers.get("Content-Type") or "").lower()
            is_chat_post = method == "POST" and "application/json" in ctype and (
                req_path.rstrip("/").endswith("/messages")
                or req_path.rstrip("/").endswith("/chat/completions")
                or req_path.rstrip("/").endswith("/responses")
            )
            if is_chat_post and body:
                try:
                    parsed = json.loads(body.decode("utf-8"))
                    if isinstance(parsed, dict):
                        sess = derive_session_key(parsed, self.headers.get("X-Unbloat-Session"))
                        with state.hold_session_lock(sess):
                            hot = state.is_cache_hot_and_touch(sess)
                            sticky = state.sticky_map_for(sess)
                            rewritten, folded_count, saved_tokens = rewrite_request_payload(
                                parsed,
                                vault=state.vault,
                                threshold_tokens=state.threshold_tokens,
                                mode=state.mode,
                                cache_is_hot=hot,
                                sticky_digests=sticky,
                            )
                        if rewritten is not parsed:
                            body = dumps_utf8_safe(rewritten).encode("utf-8")
                except Exception:
                    pass

            req_hop = _hop_by_hop_headers(self.headers)
            fwd_headers: dict[str, str] = {}
            for k, v in self.headers.items():
                if k.lower() in req_hop or k.lower() == "x-unbloat-session":
                    continue
                fwd_headers[k] = v
            if body:
                fwd_headers["Content-Length"] = str(len(body))
            if decompressed:
                # The body on the wire is now plain JSON, so the original encoding must not
                # be advertised to the upstream.
                for key in [k for k in fwd_headers if k.lower() == "content-encoding"]:
                    fwd_headers.pop(key, None)

            # `ANTHROPIC_BASE_URL` already ends in /v1 for some clients; joining blindly
            # produced /v1/v1/messages.
            target_path = self.path
            if state.upstream.endswith("/v1") and target_path.startswith("/v1/"):
                target_path = target_path[3:]
            target_url = state.upstream + target_path
            req = urllib.request.Request(
                target_url,
                data=body if body else None,
                headers=fwd_headers,
                method=method,
            )

            try:
                state.vault.mark_api_activity()
                with _NO_REDIRECT_OPENER.open(req, timeout=300) as upstream_resp:
                    state.record(folded_count, 0 if state.mode == "observe" else saved_tokens)
                    self._relay_response(upstream_resp, upstream_resp.status, folded_count, saved_tokens)
            except urllib.error.HTTPError as err:
                state.record(folded_count, 0 if state.mode == "observe" else saved_tokens)
                self._relay_response(err, err.code, folded_count, saved_tokens)
            except Exception as exc:
                # A client disconnect mid-stream is not a proxy failure. Once the response
                # headers are on the wire we cannot send 502 anyway: writing one corrupts
                # the in-flight response body.
                if getattr(self, "_headers_sent", False):
                    self.close_connection = True
                    return
                self._send_json(502, {"error": f"Unbloat upstream proxy error: {exc}"})

        def _relay_response(self, resp: Any, status: int, folded: int, saved: int) -> None:
            resp_headers = resp.headers
            is_sse = "text/event-stream" in (resp_headers.get("Content-Type") or "").lower()
            # Read a buffered body BEFORE emitting any status line. The old order sent
            # `200 OK` plus headers first and only then read the body, so an upstream that
            # died mid-body made the error handler append a second `HTTP/1.1 502` into the
            # same response (doubled status line, corrupt stream).
            data = b""
            if not is_sse:
                data = resp.read(MAX_PROXY_BODY_BYTES + 1)
                if len(data) > MAX_PROXY_BODY_BYTES:
                    self.close_connection = True
                    self._send_json(
                        502,
                        {
                            "error": (
                                "Unbloat upstream proxy error: response body above the "
                                f"{MAX_PROXY_BODY_BYTES} byte proxy ceiling"
                            )
                        },
                    )
                    return
            resp_hop = _hop_by_hop_headers(resp_headers)
            self.send_response(status)
            for k, v in resp_headers.items():
                if k.lower() in resp_hop:
                    continue
                self.send_header(k, v)
            self.send_header("X-Unbloat-Mode", state.mode)
            self.send_header("X-Unbloat-Folded", str(folded))
            self.send_header("X-Unbloat-Saved-Tokens", str(saved))
            if is_sse:
                self.send_header("Connection", "close")
                self.send_header("Cache-Control", "no-cache")
                self._headers_sent = True
                self.end_headers()
                # `read()` on a streaming response blocks until it has 4096 BYTES, which
                # stalls real-time token streaming. `read1()` returns whatever arrived.
                reader = getattr(resp, "read1", None)
                while True:
                    chunk = reader(8192) if reader else resp.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                self.close_connection = True
            else:
                self.send_header("Content-Length", str(len(data)))
                self._headers_sent = True
                self.end_headers()
                if data:
                    self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self._proxy("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._proxy("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._proxy("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._proxy("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._proxy("DELETE")

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), ProxyHandler)


def run_api_proxy(
    host: str = DEFAULT_API_PROXY_HOST,
    port: int = DEFAULT_API_PROXY_PORT,
    upstream: str = "https://api.anthropic.com",
    root_dir: str | None = None,
    threshold_tokens: int = DEFAULT_API_PROXY_THRESHOLD,
    mode: str = "cache-safe",
    ttl_seconds: int = DEFAULT_API_PROXY_TTL,
) -> int:
    server = create_api_proxy_server(
        host=host,
        port=port,
        upstream=upstream,
        root_dir=root_dir,
        threshold_tokens=threshold_tokens,
        mode=mode,
        ttl_seconds=ttl_seconds,
    )
    print(
        f"Unbloat API proxy v{__version__} listening on http://{host}:{port}\n"
        f"  Upstream  : {upstream}\n"
        f"  Mode      : {mode} (threshold={threshold_tokens} tok, cache_ttl={ttl_seconds}s)\n"
        f"  Health    : http://{host}:{port}/health\n"
        f"  Stats     : http://{host}:{port}/_unbloat/stats",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
