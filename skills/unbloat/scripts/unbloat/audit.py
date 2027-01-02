"""Offline, privacy-preserving session bloat & prompt-cache auditor (`unbloat audit`).

Reads local agent session transcripts completely offline and estimates:
  - Cumulative O(N^2) input tokens replayed across turns
  - Top "bloat bombs" ranked by cumulative replay (`tokens * remaining_turns`)
  - Hot-cache invalidation / thrash events (prefix drops within provider TTL)
  - Pre-recall upper-bound savings measured via Unbloat's real parser on bulky tool outputs

Supported local transcript sources, auto-detected per record:
  - Claude Code JSONL (~/.claude/projects/**/*.jsonl)
  - Google Antigravity step transcripts
    (~/.gemini/antigravity*/brain/*/.system_generated/logs/chunks/transcript/*.jsonl)
  - Codex CLI rollout JSONL (~/.codex/sessions/**/*.jsonl)
  - Hermes state.db (SQLite `messages` table)
  - Generic {"role", "content", "timestamp"} JSONL

Never sends data over the network and never prints raw transcript contents.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import _is_inside, _resolve_real_path
from .parser import build_structural_digest, pretty_json_verbatim
from .scheduler import PRICING_PRESETS
from .tokenizer import count_tokens, tokenizer_backend
from .vault import redact_secrets_text, resolve_vault_dir
from . import __version__

MAX_AUDIT_FILE_BYTES = 128 * 1024 * 1024   # 128 MiB cap per JSONL transcript file
MAX_AUDIT_LINE_CHARS = 8 * 1024 * 1024     # 8 Mi chars cap per JSONL record line
MAX_AUDIT_DB_BYTES = 256 * 1024 * 1024     # 256 MiB cap per Hermes SQLite database
MAX_AUDIT_DB_ROWS = 200_000                # max SQLite message rows scanned per DB
MAX_AUDIT_SCAN_FILES = 2_500               # max JSONL files enumerated per directory scan
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _measure_real_fold_tokens(
    content: str,
    label: str,
    raw_tokens: int,
    cache: dict[tuple[str, str], int],
) -> int:
    """Run the real Unbloat structural digest parser in memory (no disk writes) and return
    the exact token count of the folded output. Returns `raw_tokens` if folding does not shrink it."""
    key = (hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:16], label)
    cached = cache.get(key)
    if cached is not None:
        return cached

    digest_text = content
    raw_lines = content.split("\n")
    n_lines = len(raw_lines)
    if n_lines <= 3 and content.lstrip().startswith(("{", "[")):
        try:
            pretty = pretty_json_verbatim(content)
            pretty_lines = pretty.split("\n")
            if len(pretty_lines) > n_lines:
                digest_text = pretty
                n_lines = len(pretty_lines)
        except Exception:
            pass

    digest = build_structural_digest(digest_text, source_hint=label)
    slot_id = f"s_{key[0][:12]}"
    header = (
        f"[UNBLOAT:{slot_id} | label={label} | type={digest.content_type} "
        f"| {n_lines} lines | {raw_tokens} -> 0 tok]"
    )
    footer = f"Recall: `unbloat_unfold('{slot_id}', start, end)` or `unbloat_search('{slot_id}', query)`"
    rendered = "\n".join([header, *digest.summary_lines, footer])
    emitted = count_tokens(rendered)
    result = emitted if emitted < raw_tokens else raw_tokens
    cache[key] = result
    return result


@dataclass
class BloatItem:
    session: str
    label: str
    tokens: int
    remaining_turns: int
    replay_tokens: int
    folded_tokens: int = 0
    saved_replay_tokens: int = 0


@dataclass
class _Record:
    """One normalized transcript record, independent of which agent wrote it."""

    role: str  # "user" | "assistant" | "tool" | "system"
    items: list[tuple[str, str]] = field(default_factory=list)
    ts: float | None = None
    usage: dict[str, Any] | None = None
    # True for Antigravity model steps, which report no cache writes (thrash is not measurable).
    antigravity: bool = False
    model: str | None = None
    compaction_boundary: bool = False


_COMPACTION_MARKERS = ("<context_summary>", "[context_summary]")


def _has_compaction_marker(items: list[tuple[str, str]]) -> bool:
    """True when a record IS a compaction summary, not when it merely mentions one.

    Reading a file or log that contains the marker used to reset the replay count. A summary is
    written into the conversation as a message that starts with the tag.
    """
    return any(
        not label.startswith(("tool_result:", "tool_use:")) and txt.lstrip().lower().startswith(_COMPACTION_MARKERS)
        for label, txt in items
    )


def _sanitize_audit_identifier(raw: Any, *, fallback: str = "unknown", max_len: int = 80) -> str:
    """Redact secrets and strip control/ANSI sequences from labels, model names, and session IDs."""
    if not isinstance(raw, str):
        raw = str(raw) if raw is not None else ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw).strip()
    if not cleaned:
        return fallback
    redacted, _ = redact_secrets_text(cleaned)
    redacted = _CONTROL_CHARS_RE.sub(" ", redacted).strip()
    if not redacted:
        return fallback
    return redacted[:max_len]


def _is_sensitive_audit_path(path: Path) -> bool:
    try:
        real_target = _resolve_real_path(path)
        home = _resolve_real_path(Path.home())
        for name in (".ssh", ".aws", ".gnupg"):
            if _is_inside(real_target, _resolve_real_path(home / name)):
                return True
    except OSError:
        return True
    return False


def _is_safe_regular_file(path: Path, max_bytes: int) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return False
    if _is_sensitive_audit_path(path):
        return False
    return True


def _iter_safe_jsonl_files(root: Path, filename_prefix: str = "", limit: int = MAX_AUDIT_SCAN_FILES) -> list[Path]:
    """Walk `root` without following symlinked directories or entering credential dirs."""
    results: list[Path] = []
    if _is_sensitive_audit_path(root):
        return results
    stack = [root]
    visited_dirs: set[tuple[int, int]] = set()
    while stack and len(results) < limit:
        cur = stack.pop()
        try:
            st_dir = cur.stat()
            if st_dir.st_ino:
                ident = (st_dir.st_dev, st_dir.st_ino)
                if ident in visited_dirs:
                    continue
                visited_dirs.add(ident)
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name == "transcript_full":
                        continue
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    if entry.name.endswith(".jsonl") and (
                        not filename_prefix or entry.name.startswith(filename_prefix)
                    ):
                        fp = Path(entry.path)
                        if _is_safe_regular_file(fp, MAX_AUDIT_FILE_BYTES):
                            results.append(fp)
                            if len(results) >= limit:
                                break
            except OSError:
                continue
    return sorted(results)


def _clean_model_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    return _sanitize_audit_identifier(val, fallback="unknown-model", max_len=96)


def _infer_provider_from_model(model: str | None) -> str | None:
    if not model:
        return None
    low = model.lower()
    if "opus" in low:
        return "anthropic-opus"
    if "claude" in low or "sonnet" in low or "haiku" in low:
        return "anthropic-sonnet"
    if "gemini" in low:
        return "gemini-frontier"
    if (
        "gpt" in low
        or "codex" in low
        or low.startswith(("o1", "o3", "o4"))
        or "/o1" in low
        or "/o3" in low
        or "/o4" in low
    ):
        return "openai-frontier"
    return "uncached-generic"


@dataclass
class _Turn:
    ts: float | None
    items: list[tuple[str, str]]
    reported_prefix: int
    compaction_boundary: bool = False


def _as_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        fv = float(value)
        if not math.isfinite(fv) or fv < 0:
            return 0
        return int(fv)
    except (TypeError, ValueError, OverflowError):
        return 0


def _parse_timestamp(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        fv = float(raw)
        return fv if (math.isfinite(fv) and fv > 0) else None
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            ts = datetime.fromisoformat(s).timestamp()
            return ts if (math.isfinite(ts) and ts > 0) else None
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _claude_content_items(role: str, content: Any, tool_names: dict[str, str]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(content, str):
        if content:
            label = "tool_result:tool" if role == "tool" else f"{role}:message"
            items.append((label, content))
        return items
    if not isinstance(content, list):
        return items
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type", ""))
        if btype == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                txt = inner
            elif isinstance(inner, list):
                txt = "\n".join(
                    str(c.get("text", "")) for c in inner if isinstance(c, dict) and c.get("type") == "text"
                )
            else:
                txt = _stringify(inner)
            if txt:
                tid = str(block.get("tool_use_id", ""))
                label = tool_names.get(tid) or tid or "anon"
                items.append((f"tool_result:{label}", txt))
        elif btype == "tool_use":
            inp = block.get("input")
            name = str(block.get("name", "tool"))
            if inp is not None:
                items.append((f"tool_use:{name}", _stringify(inp)))
        elif btype in ("text", "input_text", "output_text"):
            txt = str(block.get("text", ""))
            if txt:
                items.append((f"{role}:text", txt))
    return items


def _normalize_claude_entry(
    entry: dict[str, Any],
    tool_names: dict[str, str],
    seen_msg_ids: set[str] | None = None,
) -> tuple[str, list[tuple[str, str]], dict[str, Any] | None, str | None] | None:
    if entry.get("isSidechain") is True:
        return None
    msg = entry.get("message")
    if isinstance(msg, dict) and entry.get("type") in ("user", "assistant"):
        role = str(msg.get("role") or entry.get("type"))
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        msg_id = msg.get("id")
        if usage is not None and isinstance(msg_id, str) and msg_id and seen_msg_ids is not None:
            if msg_id in seen_msg_ids:
                usage = None
            else:
                seen_msg_ids.add(msg_id)
        model = _clean_model_name(msg.get("model") or entry.get("model"))
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    bid = str(blk.get("id", ""))
                    bname = str(blk.get("name", ""))
                    if bid and bname:
                        tool_names[bid] = bname
        return role, _claude_content_items(role, content, tool_names), usage, model
    if "role" in entry and "content" in entry:
        role = str(entry["role"])
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else None
        model = _clean_model_name(entry.get("model"))
        return role, _claude_content_items(role, entry.get("content"), tool_names), usage, model
    return None


def _normalize_codex_entry(entry: dict[str, Any], tool_names: dict[str, str] | None = None) -> _Record | None:
    """Codex CLI rollout JSONL: {"type": "response_item"|"event_msg", "payload": {...}}."""
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    ts = _parse_timestamp(entry.get("timestamp"))
    etype = str(entry.get("type") or "")
    ptype = str(payload.get("type") or "")

    if etype == "event_msg":
        if ptype not in ("token_count", "token_usage"):
            return None
        info = payload.get("info") if isinstance(payload.get("info"), dict) else payload
        last = info.get("last_token_usage")
        if not isinstance(last, dict):
            return None
        total_in = _as_int(last.get("input_tokens"))
        cached = _as_int(last.get("cached_input_tokens"))
        cache_write = _as_int(last.get("cache_write_input_tokens"))
        if total_in <= 0 and cached <= 0:
            return None
        usage = {
            "input_tokens": max(total_in - cached - cache_write, 0),
            "cache_read_input_tokens": cached,
            # Newer Codex builds report cache writes separately; subtract from total_in so
            # reported_prefix = input_tokens + cw + cr does not double-count cache writes.
            "cache_creation_input_tokens": cache_write,
        }
        return _Record(role="assistant", ts=ts, usage=usage)

    if etype != "response_item":
        return None

    if ptype == "message":
        role = str(payload.get("role") or "user")
        if role in ("developer", "system"):
            role = "system"
        items: list[tuple[str, str]] = []
        content = payload.get("content")
        if isinstance(content, str) and content:
            items.append((f"{role}:message", content))
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict):
                    txt = str(blk.get("text", ""))
                    if txt:
                        items.append((f"{role}:text", txt))
        if not items:
            return None
        return _Record(role=role, items=items, ts=ts)

    if ptype == "function_call":
        args = payload.get("arguments")
        name = str(payload.get("name") or "tool")
        call_id = str(payload.get("call_id") or payload.get("id") or "")
        if tool_names is not None and call_id:
            tool_names[call_id] = name
        if args is None:
            return None
        return _Record(role="assistant", items=[(f"tool_use:{name}", _stringify(args))], ts=ts)

    if ptype == "function_call_output":
        out = payload.get("output")
        if out is None:
            return None
        call_id = str(payload.get("call_id") or "anon")
        label = (tool_names or {}).get(call_id) or call_id
        return _Record(role="tool", items=[(f"tool_result:{label}", _stringify(out))], ts=ts)

    if ptype == "reasoning":
        summary = payload.get("summary")
        if isinstance(summary, list):
            txt = "\n".join(_stringify(s.get("text", s)) if isinstance(s, dict) else _stringify(s) for s in summary)
        else:
            txt = _stringify(summary) if summary else ""
        if not txt:
            return None
        return _Record(role="assistant", items=[("assistant:reasoning", txt)], ts=ts)
    return None


def _normalize_antigravity_entry(entry: dict[str, Any]) -> _Record | None:
    """Antigravity step transcript: {"source", "type", "content", "created_at", ...}.

    MODEL/PLANNER_RESPONSE is one API step and carries real `input_tokens` /
    `cache_read_tokens`, so it is both the request boundary and the assistant output.
    MODEL/GENERIC records are the tool results the step produced.
    """
    if "source" not in entry or "type" not in entry:
        return None
    source = str(entry.get("source") or "")
    etype = str(entry.get("type") or "")
    ts = _parse_timestamp(entry.get("created_at") or entry.get("timestamp"))

    if etype == "PLANNER_RESPONSE":
        items: list[tuple[str, str]] = []
        thinking = entry.get("thinking")
        if thinking:
            items.append(("assistant:thinking", str(thinking)))
        content = entry.get("content")
        if isinstance(content, str) and content:
            items.append(("assistant:text", content))
        for call in entry.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("args") is not None:
                items.append((f"tool_use:{call.get('name') or 'tool'}", _stringify(call.get("args"))))
        usage = {
            "input_tokens": _as_int(entry.get("input_tokens")),
            "cache_read_input_tokens": _as_int(entry.get("cache_read_tokens") or entry.get("cache_read_input_tokens")),
            "cache_creation_input_tokens": 0,
        }
        model = _clean_model_name(entry.get("model") or entry.get("model_id"))
        return _Record(role="assistant", items=items, ts=ts, usage=usage, antigravity=True, model=model)

    if source == "USER_EXPLICIT" or etype == "USER_INPUT":
        content = entry.get("content")
        if not content:
            return None
        return _Record(role="user", items=[("user:message", _stringify(content))], ts=ts)

    if etype == "GENERIC":
        content = entry.get("content")
        if content is None:
            return None
        # Antigravity has no tool names on these records; classify by the fields it keeps.
        if entry.get("exit_code") is not None:
            label = "command"
        elif entry.get("truncated_fields") or entry.get("media") or entry.get("error"):
            label = "file"
        else:
            label = "tool"
        if entry.get("tool_name"):
            label = str(entry["tool_name"])
        return _Record(role="tool", items=[(f"tool_result:{label}", _stringify(content))], ts=ts)
    return None


def _records_from_jsonl(path: Path) -> tuple[list[_Record], bool]:
    """Parse one JSONL file (any supported record shape). Returns (records, saw_antigravity)."""
    records: list[_Record] = []
    tool_names: dict[str, str] = {}
    seen_msg_ids: set[str] = set()
    saw_antigravity = False
    codex_model: str | None = None
    codex_total: Any = None
    if not _is_safe_regular_file(path, MAX_AUDIT_FILE_BYTES):
        return records, saw_antigravity
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            while True:
                chunk = fh.readline(MAX_AUDIT_LINE_CHARS + 1)
                if not chunk:
                    break
                if len(chunk) > MAX_AUDIT_LINE_CHARS and not chunk.endswith("\n"):
                    # Drain oversized corrupt single line in bounded 64 KiB pieces without OOM
                    while True:
                        tail = fh.readline(65536)
                        if not tail or tail.endswith("\n"):
                            break
                    continue
                raw_line = chunk.strip()
                if not raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except (json.JSONDecodeError, ValueError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    continue

                ag = _normalize_antigravity_entry(entry)
                if ag is not None:
                    saw_antigravity = True
                    records.append(ag)
                    continue
                if "source" in entry and "type" in entry:
                    saw_antigravity = True
                    continue

                codex_payload = entry.get("payload")
                if isinstance(codex_payload, dict) and entry.get("type") in ("turn_context", "session_meta"):
                    cm = _clean_model_name(codex_payload.get("model"))
                    if cm:
                        codex_model = cm
                    continue
                if isinstance(codex_payload, dict) and entry.get("type") in ("response_item", "event_msg"):
                    info = codex_payload.get("info")
                    total = info.get("total_token_usage") if isinstance(info, dict) else None
                    if total is not None:
                        if total == codex_total:
                            continue  # Codex repeats the event on rate-limit updates; no new request
                        codex_total = total
                    codex = _normalize_codex_entry(entry, tool_names)
                    if codex is not None:
                        if codex.model is None and codex_model:
                            codex.model = codex_model
                        records.append(codex)
                    continue

                if entry.get("type") in ("summary", "compact_boundary") or entry.get("subtype") == "compact_boundary":
                    records.append(
                        _Record(
                            role="system",
                            items=[],
                            ts=_parse_timestamp(entry.get("timestamp") or entry.get("created_at")),
                            compaction_boundary=True,
                        )
                    )
                    continue

                claude = _normalize_claude_entry(entry, tool_names, seen_msg_ids)
                if claude is None:
                    continue
                role, items, usage, model = claude
                if not items and not usage:
                    continue
                is_compact = _has_compaction_marker(items)
                records.append(
                    _Record(
                        role=role,
                        items=items,
                        ts=_parse_timestamp(entry.get("timestamp")),
                        usage=usage,
                        model=model,
                        compaction_boundary=is_compact,
                    )
                )
    except OSError:
        return records, saw_antigravity
    return records, saw_antigravity


def _is_sqlite_file(path: Path) -> bool:
    if not _is_safe_regular_file(path, MAX_AUDIT_DB_BYTES):
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _records_from_hermes_db_with_usage(path: Path) -> list[tuple[str, list[_Record], dict[str, int]]]:
    """Read Hermes `state.db` (messages + sessions tables) offline.

    Returns `[(session_id, records, session_usage), ...]`. Session-level token counters
    from `sessions` (`input_tokens`, `cache_read_tokens`, `cache_write_tokens`) are kept
    separate from per-message records so they are never multiplied across turns.
    """
    import sqlite3

    if not _is_safe_regular_file(path, MAX_AUDIT_DB_BYTES):
        return []
    quoted_posix = urllib.parse.quote(path.resolve().as_posix(), safe="/:")
    try:
        con = sqlite3.connect(f"file:{quoted_posix}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        tables = {row[0] for row in con.execute("select name from sqlite_master where type='table'")}
        if "messages" not in tables:
            return []
        cols = {row[1] for row in con.execute("pragma table_info(messages)")}
        if not {"session_id", "role", "content"} <= cols:
            return []
        session_models: dict[str, str] = {}
        session_usages: dict[str, dict[str, int]] = {}
        if "sessions" in tables:
            scols = {row[1] for row in con.execute("pragma table_info(sessions)")}
            if "id" in scols:
                s_wanted = [
                    c
                    for c in ("id", "model", "input_tokens", "cache_read_tokens", "cache_write_tokens")
                    if c in scols
                ]
                for row in con.execute(f"select {', '.join(s_wanted)} from sessions"):
                    sdata = dict(zip(s_wanted, row))
                    sid_row = sdata.get("id")
                    if sid_row is None:
                        continue
                    sid_str = str(sid_row)
                    cm = _clean_model_name(sdata.get("model"))
                    if cm:
                        session_models[sid_str] = cm
                    in_tok = _as_int(sdata.get("input_tokens"))
                    cr_tok = _as_int(sdata.get("cache_read_tokens"))
                    cw_tok = _as_int(sdata.get("cache_write_tokens"))
                    if in_tok or cr_tok or cw_tok:
                        session_usages[sid_str] = {
                            "input_tokens": in_tok,
                            "cache_read_tokens": cr_tok,
                            "cache_write_tokens": cw_tok,
                        }

        wanted = [c for c in ("session_id", "id", "role", "content", "tool_name", "tool_calls", "timestamp") if c in cols]
        order = "message_id" if "message_id" in cols else ("id" if "id" in cols else "rowid")
        query = f"select {', '.join(wanted)} from messages order by session_id, {order} limit {MAX_AUDIT_DB_ROWS}"
        sessions: dict[str, list[_Record]] = {}
        total_chars = 0
        for row in con.execute(query):
            if total_chars > MAX_AUDIT_DB_BYTES:
                break
            data = dict(zip(wanted, row))
            role = str(data.get("role") or "")
            if role not in ("user", "assistant", "tool", "system"):
                continue
            sid = str(data.get("session_id") or "hermes")
            ts = _parse_timestamp(data.get("timestamp"))
            items: list[tuple[str, str]] = []
            content = data.get("content")
            if content:
                s_content = _stringify(content)[:MAX_AUDIT_LINE_CHARS]
                total_chars += len(s_content)
                if role == "tool":
                    items.append((f"tool_result:{data.get('tool_name') or 'tool'}", s_content))
                else:
                    items.append((f"{role}:message", s_content))
            calls = data.get("tool_calls")
            if calls:
                parsed = calls
                if isinstance(calls, str):
                    try:
                        parsed = json.loads(calls)
                    except json.JSONDecodeError:
                        parsed = None
                if isinstance(parsed, list):
                    for call in parsed:
                        if not isinstance(call, dict):
                            continue
                        fn = call.get("function") if isinstance(call.get("function"), dict) else call
                        name = fn.get("name") or "tool"
                        args = fn.get("arguments")
                        if args is not None:
                            items.append((f"tool_use:{name}", _stringify(args)))
            if not items:
                continue
            is_compact = _has_compaction_marker(items)
            sessions.setdefault(sid, []).append(
                _Record(
                    role=role,
                    items=items,
                    ts=ts,
                    model=session_models.get(sid),
                    compaction_boundary=is_compact,
                )
            )
        return [(sid, recs, session_usages.get(sid, {})) for sid, recs in sessions.items()]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _records_from_hermes_db(path: Path) -> list[tuple[str, list[_Record]]]:
    """Read Hermes `state.db` (messages table) offline. Returns one record list per session."""
    return [(sid, recs) for sid, recs, _ in _records_from_hermes_db_with_usage(path)]


def _antigravity_conversation_id(path: Path) -> tuple[str, str] | None:
    """Identify an Antigravity transcript file: ("chunks"|"flat", conversation_id)."""
    name = path.name
    parts = path.parts
    if any("transcript_full" in part for part in parts):
        return None
    for i, part in enumerate(parts):
        if part == "transcript" and i >= 4 and parts[i - 1] == "chunks" and parts[i - 2] == "logs":
            return "chunks", parts[i - 4]
    if name in ("transcript.jsonl",):
        # Older layout: one flat file per conversation under .system_generated/logs/.
        for i, part in enumerate(parts):
            if part == ".system_generated" and i >= 1:
                return "flat", parts[i - 1]
    return None


def _load_sessions_with_usage(path: Path) -> list[tuple[str, list[_Record], dict[str, int]]]:
    """Return [(session_label, records, session_usage), ...] for one file or directory source."""
    if path.is_dir():
        # transcript_full mirrors the same steps as transcript; reading both double counts.
        files = _iter_safe_jsonl_files(path)
        if not files:
            return []
        out: list[tuple[str, list[_Record], dict[str, int]]] = []
        # Antigravity stores one conversation as numbered chunk files in one directory, so
        # files sharing a conversation id are merged into one session. When both layouts exist
        # for the same conversation the chunk files win; the flat file is the same steps again.
        ag_groups: dict[str, dict[str, list[Path]]] = {}
        rest: list[Path] = []
        for f in files:
            ident = _antigravity_conversation_id(f)
            if ident:
                kind, conv_id = ident
                ag_groups.setdefault(conv_id, {"chunks": [], "flat": []})[kind].append(f)
            else:
                rest.append(f)
        for conv_id, kinds in ag_groups.items():
            group = kinds["chunks"] or kinds["flat"]
            recs: list[_Record] = []
            for f in sorted(group):
                got, _ = _records_from_jsonl(f)
                recs.extend(got)
            if recs:
                out.append((f"{conv_id[:8]}.antigravity", recs, {}))
        for f in rest:
            recs, _ = _records_from_jsonl(f)
            if recs:
                out.append((f.name, recs, {}))
        return out

    if _is_sqlite_file(path):
        return [
            (f"{sid[:8]}.hermes", recs, usage)
            for sid, recs, usage in _records_from_hermes_db_with_usage(path)
            if recs
        ]

    recs, saw_antigravity = _records_from_jsonl(path)
    if not recs:
        return []
    ident = _antigravity_conversation_id(path) if saw_antigravity else None
    conv_id = ident[1] if ident else None
    label = f"{conv_id[:8]}.antigravity" if conv_id else path.name
    return [(label, recs, {})]


def _load_sessions(path: Path) -> list[tuple[str, list[_Record]]]:
    """Return [(session_label, records), ...] for one file or directory source."""
    return [(label, recs) for label, recs, _ in _load_sessions_with_usage(path)]


def _reported_prefix(rec: _Record) -> int:
    """Server-reported prompt size of the request behind this record, or 0."""
    if not rec.usage:
        return 0
    return sum(
        _as_int(rec.usage.get(key))
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


def _build_turns(records: list[_Record], ttl_s: float) -> tuple[list[_Turn], int, int, int]:
    """Fold normalized records into one turn per API request, plus cache accounting.

    A transcript line is not an API request. Counting each `tool_result` line as one billed a
    request with four parallel tool calls four times; counting only user messages billed a
    30-step agent loop once. Two rules cover every format:

    * The assistant reported token usage (Claude Code, Codex, Antigravity): each report is one
      request, and everything collected since the previous report is what it added to the prompt.
    * No usage (Hermes, generic JSONL): a user message is a request, and so is every assistant
      record that follows tool results, because those had to be sent back to the model first.
    """
    turns: list[_Turn] = []
    pending: list[tuple[str, str]] = []
    pending_tools = False  # `pending` holds tool results no request has carried yet
    pending_user = False  # ... or a user message
    pending_compaction = False
    has_usage = any(rec.role == "assistant" and _reported_prefix(rec) > 0 for rec in records)
    thrash = 0
    cache_writes = 0
    cache_reads = 0
    prev_ts: float | None = None
    last_ts: float | None = None
    prev_input_est = 0

    def close_turn(ts: float | None, prefix: int) -> None:
        nonlocal pending, pending_tools, pending_user, pending_compaction
        turns.append(_Turn(ts=ts, items=pending, reported_prefix=prefix, compaction_boundary=pending_compaction))
        pending = []
        pending_tools = pending_user = pending_compaction = False

    for rec in records:
        if rec.ts is not None:
            last_ts = rec.ts
        prefix = _reported_prefix(rec)
        if rec.usage:
            cw = _as_int(rec.usage.get("cache_creation_input_tokens"))
            cr = _as_int(rec.usage.get("cache_read_input_tokens"))
            cache_writes += cw
            cache_reads += cr
            if prev_ts is not None and rec.ts is not None and (rec.ts - prev_ts) < ttl_s:
                if prev_input_est > 2000 and cw > 1500 and cr < prev_input_est * 0.5:
                    thrash += 1
            if prefix > 0:
                prev_input_est = prefix
            if rec.ts is not None:
                prev_ts = rec.ts

        if rec.compaction_boundary:
            pending_compaction = True

        if rec.role == "assistant":
            # What was collected so far is this request's prompt. The assistant's own output is
            # sent back only with the next one.
            if prefix > 0 or (not has_usage and pending_tools):
                close_turn(rec.ts, prefix)
            pending.extend(rec.items)
            continue

        pending.extend(rec.items)
        if rec.role == "tool" or (rec.items and all(lb.startswith("tool_result:") for lb, _ in rec.items)):
            pending_tools = True
        elif rec.role == "user":
            pending_user = True
        # Formats that attach usage to the user record, or have none at all.
        if rec.role == "user" and (prefix > 0 or (pending_user and not has_usage)):
            close_turn(rec.ts, prefix)

    # A last question or tool result without a recorded answer was still sent. A final assistant
    # message was not: nothing followed it.
    if pending_tools or pending_user:
        close_turn(last_ts, 0)

    return turns, thrash, cache_writes, cache_reads


def discover_default_transcripts(limit: int = 25) -> list[Path]:
    """Find recent local agent transcripts from every supported agent that is installed."""
    try:
        home = Path.home()
    except OSError:
        return []
    found: list[Path] = []

    claude = home / ".claude" / "projects"
    if claude.is_dir() and not claude.is_symlink():
        found.extend(_iter_safe_jsonl_files(claude))

    try:
        ag_brains = list(home.glob(".gemini/antigravity*/brain"))
    except OSError:
        ag_brains = []
    for brain in ag_brains:
        if brain.is_symlink():
            continue
        try:
            conversations = [d for d in brain.iterdir() if d.is_dir() and not d.is_symlink()]
        except OSError:
            continue
        for conv in conversations:
            transcript = conv / ".system_generated" / "logs" / "chunks" / "transcript"
            flat_transcript = conv / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if transcript.is_dir() and not transcript.is_symlink() and any(transcript.glob("*.jsonl")):
                    found.append(transcript)
                elif (
                    flat_transcript.is_file()
                    and not flat_transcript.is_symlink()
                    and _is_safe_regular_file(flat_transcript, MAX_AUDIT_FILE_BYTES)
                ):
                    found.append(flat_transcript)
            except OSError:
                continue

    codex_env = os.environ.get("CODEX_HOME", "").strip()
    codex_home = Path(codex_env).expanduser() if codex_env else (home / ".codex")
    for sub in ("sessions", "archived_sessions"):
        codex_dir = codex_home / sub
        if codex_dir.is_dir() and not codex_dir.is_symlink():
            found.extend(_iter_safe_jsonl_files(codex_dir, filename_prefix="rollout-"))

    hermes_candidates: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        hermes_candidates.append(Path(local_app) / "hermes" / "state.db")
    hermes_candidates.append(home / "AppData" / "Local" / "hermes" / "state.db")
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        hermes_candidates.append(Path(xdg_data).expanduser() / "hermes" / "state.db")
    hermes_candidates.append(home / ".local" / "share" / "hermes" / "state.db")
    hermes_candidates.append(home / ".hermes" / "state.db")

    seen_dbs: set[Path] = set()
    for db in hermes_candidates:
        try:
            if db.is_symlink() or not _is_safe_regular_file(db, MAX_AUDIT_DB_BYTES):
                continue
            resolved_db = db.resolve()
            if resolved_db not in seen_dbs:
                seen_dbs.add(resolved_db)
                found.append(db)
        except OSError:
            continue

    def _mtime(p: Path) -> float:
        if p.is_file():
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0
        newest = 0.0
        for f in p.glob("*.jsonl"):
            try:
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                continue
        return newest

    found.sort(key=_mtime, reverse=True)
    return found[:limit]


def load_live_vault_stats(vault_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Read live savings from `.unbloat/ledger.json` if it exists and has activity."""
    vdir = resolve_vault_dir(vault_dir)
    ledger_path = vdir / "ledger.json"
    if not ledger_path.is_file():
        return None
    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(ledger, dict):
        return None

    folds = _as_int(ledger.get("folds_count"))
    unfolds = _as_int(ledger.get("unfolds_count"))
    searches = _as_int(ledger.get("searches_count"))
    raw_in = _as_int(ledger.get("raw_tokens_ingested"))
    emitted = _as_int(ledger.get("folded_tokens_emitted"))
    unfold_spent = _as_int(ledger.get("unfold_tokens_spent"))
    search_spent = _as_int(ledger.get("search_tokens_spent"))
    board_avoided = _as_int(ledger.get("board_tokens_avoided"))
    board_spent = _as_int(ledger.get("board_tokens_spent"))
    branch_quarantined = _as_int(ledger.get("branch_tokens_quarantined"))
    branch_spent = _as_int(ledger.get("branch_tokens_spent"))

    if folds == 0 and board_avoided == 0 and branch_quarantined == 0:
        return None

    footprint = emitted + unfold_spent + search_spent + board_spent + branch_spent
    fold_net_saved = raw_in - (emitted + unfold_spent + search_spent)
    baseline = raw_in + board_avoided + branch_quarantined + branch_spent
    net_saved = fold_net_saved + board_avoided - board_spent + branch_quarantined
    pct_saved = (net_saved / baseline) * 100.0 if baseline > 0 else 0.0

    return {
        "vault_dir": str(vdir),
        "folds_count": folds,
        "unfolds_count": unfolds,
        "searches_count": searches,
        "raw_tokens_ingested": raw_in,
        "folded_tokens_emitted": emitted,
        "unfold_tokens_spent": unfold_spent,
        "search_tokens_spent": search_spent,
        "total_baseline_equivalent_tokens": baseline,
        "total_unbloat_footprint_tokens": footprint,
        "total_net_tokens_saved": net_saved,
        "net_reduction_pct": round(pct_saved, 2),
    }


def audit_transcripts(
    paths: list[Path],
    provider: str = "auto",
    threshold_tokens: int = 400,
    top_n: int = 5,
    vault_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Audit transcript files, directories or Hermes state.db files; return bloat metrics."""
    if provider != "auto" and provider not in PRICING_PRESETS:
        raise ValueError(f"Unknown provider '{provider}'. Choose from: auto, {', '.join(PRICING_PRESETS)}")

    paths = [Path(p) for p in paths]  # accept str paths from CLI/tests without an AttributeError

    loaded_sessions: list[tuple[str, list[_Record], dict[str, int]]] = []
    model_counts: Counter[str] = Counter()
    for path in paths:
        if not path.exists():
            continue
        for session_label, records, session_usage in _load_sessions_with_usage(path):
            loaded_sessions.append((session_label, records, session_usage))
            for rec in records:
                if rec.model:
                    model_counts[rec.model] += 1

    detected_models = [m for m, _ in model_counts.most_common()]
    dominant_model = detected_models[0] if detected_models else None

    if provider == "auto":
        resolved_provider = _infer_provider_from_model(dominant_model) or "anthropic-sonnet"
    else:
        resolved_provider = provider

    pricing = PRICING_PRESETS[resolved_provider]
    base_rate = pricing.input_per_mtok / 1_000_000.0
    write_mult = pricing.cache_write_multiplier
    read_mult = pricing.cache_read_multiplier
    ttl_s = float(pricing.ttl_seconds)

    sessions_audited = 0
    total_turns = 0
    total_cumulative_replay = 0
    total_foldable_replay = 0
    total_estimated_saved_replay = 0
    hot_cache_thrash_events = 0
    any_antigravity_session = False
    any_thrash_measurable_session = False
    reported_cache_writes = 0
    reported_cache_reads = 0
    all_bombs: list[BloatItem] = []
    fold_cache: dict[tuple[str, str], int] = {}

    for session_label, records, session_usage in loaded_sessions:
        is_antigravity = any(rec.antigravity for rec in records) or session_label.endswith(".antigravity")
        turns, thrash, cw, cr = _build_turns(records, ttl_s)
        if is_antigravity:
            any_antigravity_session = True
        else:
            if cw > 0 or cr > 0 or any(rec.usage for rec in records):
                any_thrash_measurable_session = True
            hot_cache_thrash_events += thrash
        if cw == 0 and cr == 0 and session_usage:
            cw = session_usage.get("cache_write_tokens", 0)
            cr = session_usage.get("cache_read_tokens", 0)
        reported_cache_writes += cw
        reported_cache_reads += cr
        if not turns:
            continue

        sessions_audited += 1
        n_turns = len(turns)
        total_turns += n_turns

        # Precompute compaction reset boundaries: when reported_prefix drops below 60%
        # of the previous prefix, earlier items are no longer replayed past that turn.
        counted_per_turn: list[list[tuple[str, str, int]]] = [
            [(label, txt, count_tokens(txt)) for label, txt in turn.items]
            for turn in turns
        ]
        compaction_indices: list[int] = []
        scan_prefix = 0
        for idx, turn in enumerate(turns):
            turn_sum = sum(tok for _, _, tok in counted_per_turn[idx])
            if turn.compaction_boundary and idx > 0:
                compaction_indices.append(idx)
                scan_prefix = turn.reported_prefix if turn.reported_prefix > 0 else turn_sum
            elif turn.reported_prefix > 0:
                if scan_prefix > 0 and turn.reported_prefix < scan_prefix * 0.6:
                    compaction_indices.append(idx)
                scan_prefix = turn.reported_prefix
            else:
                scan_prefix += turn_sum

        compaction_set = set(compaction_indices)
        running_prefix = 0
        session_cumulative_replay = 0
        for idx, turn in enumerate(turns):
            next_compaction = next((c for c in compaction_indices if c > idx), None)
            remaining = (next_compaction - idx) if next_compaction is not None else (n_turns - idx)
            counted = counted_per_turn[idx]
            counted_sum = sum(tok for _, _, tok in counted)
            if turn.reported_prefix > 0:
                running_prefix = turn.reported_prefix
            elif idx in compaction_set:
                running_prefix = counted_sum
            else:
                running_prefix += counted_sum
            for label, txt, tok in counted:
                if not label.startswith("tool_result:"):
                    continue
                if txt.lstrip().startswith("[UNBLOAT:"):
                    continue
                if tok >= threshold_tokens:
                    replay = tok * remaining
                    folded_tok = _measure_real_fold_tokens(txt, label, tok, fold_cache)
                    saved_replay = max(0, (tok - folded_tok) * remaining)
                    total_foldable_replay += replay
                    total_estimated_saved_replay += saved_replay
                    all_bombs.append(
                        BloatItem(
                            session=_sanitize_audit_identifier(session_label, fallback="session", max_len=80),
                            label=_sanitize_audit_identifier(label, fallback="tool_result:tool", max_len=80),
                            tokens=tok,
                            remaining_turns=remaining,
                            replay_tokens=replay,
                            folded_tokens=folded_tok,
                            saved_replay_tokens=saved_replay,
                        )
                    )
            session_cumulative_replay += running_prefix
        if session_usage:
            # Hermes stores cumulative session totals in `sessions.input_tokens` and
            # `sessions.cache_read_tokens` (providers differ on whether input_tokens includes
            # cache_read_tokens). Taking max() at the session level is a conservative lower
            # bound that never double-counts across turns or providers.
            session_cumulative_replay = max(
                session_cumulative_replay,
                session_usage.get("input_tokens", 0),
                session_usage.get("cache_read_tokens", 0),
            )
        total_cumulative_replay += session_cumulative_replay

    all_bombs.sort(key=lambda b: b.replay_tokens, reverse=True)
    top_bombs = [
        {
            "session": b.session,
            "label": b.label,
            "tokens": b.tokens,
            "remaining_turns": b.remaining_turns,
            "cumulative_replay_tokens": b.replay_tokens,
            "folded_tokens": b.folded_tokens,
            "saved_replay_tokens": b.saved_replay_tokens,
        }
        for b in all_bombs[:top_n]
    ]

    if total_cumulative_replay > 0 and total_estimated_saved_replay > total_cumulative_replay:
        total_estimated_saved_replay = total_cumulative_replay

    est_uncached_cost = total_cumulative_replay * base_rate
    est_cached_cost = total_cumulative_replay * base_rate * read_mult
    est_uncached_saved = total_estimated_saved_replay * base_rate
    est_cached_saved = total_estimated_saved_replay * base_rate * read_mult
    est_with_unbloat = max(0, total_cumulative_replay - total_estimated_saved_replay)
    reduction_pct = (
        (total_estimated_saved_replay / total_cumulative_replay) * 100.0
        if total_cumulative_replay
        else 0.0
    )
    remaining_pct = round(100.0 - round(reduction_pct, 1), 1) if total_cumulative_replay else 0.0

    result: dict[str, Any] = {
        "provider": resolved_provider,
        "show_pricing": provider != "auto",
        "measurement_mode": "real_parser",
        "model": dominant_model,
        "detected_models": detected_models,
        "tokenizer": tokenizer_backend(),
        "threshold_tokens": threshold_tokens,
        "sessions_audited": sessions_audited,
        "total_turns": total_turns,
        "cumulative_replay_tokens": total_cumulative_replay,
        "estimated_with_unbloat_tokens": est_with_unbloat,
        "estimated_remaining_pct": remaining_pct,
        "foldable_replay_tokens": total_foldable_replay,
        "estimated_saved_replay_tokens": total_estimated_saved_replay,
        "estimated_reduction_pct": round(reduction_pct, 1),
        "estimated_uncached_cost_usd": round(est_uncached_cost, 4),
        "estimated_cached_cost_usd": round(est_cached_cost, 4),
        "estimated_uncached_savings_usd": round(est_uncached_saved, 4),
        "estimated_cached_savings_usd": round(est_cached_saved, 4),
        "reported_cache_write_tokens": reported_cache_writes,
        "reported_cache_read_tokens": reported_cache_reads,
        "hot_cache_thrash_events": (
            None
            if (any_antigravity_session and not any_thrash_measurable_session)
            else hot_cache_thrash_events
        ),
        "top_bloat_bombs": top_bombs,
        "cache_write_multiplier": write_mult,
        "cache_read_multiplier": read_mult,
    }
    if vault_dir is not None:
        live_stats = load_live_vault_stats(vault_dir)
        if live_stats is not None:
            result["live_vault_stats"] = live_stats
    return result


def _format_live_vault_block(live: dict[str, Any]) -> list[str]:
    return [
        "",
        "Live Unbloat Vault Stats (actual):",
        f"  Vault                 : {live['vault_dir']}",
        f"  Folds / Unfolds / Srch: {live['folds_count']} / {live['unfolds_count']} / {live['searches_count']}",
        f"  Raw Ingested          : {live['raw_tokens_ingested']:,} tok",
        f"  Unbloat Footprint     : {live['total_unbloat_footprint_tokens']:,} tok "
        f"(digest {live['folded_tokens_emitted']:,} + unfold {live['unfold_tokens_spent']:,} + search {live['search_tokens_spent']:,})",
        f"  Net Saved (actual)    : {live['total_net_tokens_saved']:,} tok (-{live['net_reduction_pct']:.1f}%)",
    ]


def format_audit_report(report: dict[str, Any]) -> str:
    """Render a crisp, shareable terminal audit report (no raw content exposed)."""
    live = report.get("live_vault_stats")
    if report["sessions_audited"] == 0:
        base = (
            "Unbloat Audit: no readable JSONL/SQLite transcripts found.\n"
            "Pass one or more files/directories explicitly, e.g.: `unbloat audit ~/.claude/projects`\n"
            "Supported: Claude Code, Antigravity, Codex CLI, Hermes state.db, generic {role, content} JSONL"
        )
        if isinstance(live, dict):
            return base + "\n" + "\n".join(_format_live_vault_block(live))
        return base

    show_pricing = bool(report.get("show_pricing", False))
    detected = report.get("detected_models") or ([] if not report.get("model") else [report["model"]])
    meta_parts: list[str] = []
    if detected:
        model_tag = detected[0] if len(detected) == 1 else f"{detected[0]} +{len(detected) - 1} more"
        meta_parts.append(model_tag)
    if show_pricing:
        meta_parts.append(f"pricing={report['provider']}")
    meta_parts.append(f"tokenizer={report['tokenizer']}")
    header = f"Unbloat Offline Session Audit ({', '.join(meta_parts)})"

    raw_tok = int(report["cumulative_replay_tokens"])
    saved_tok = int(report["estimated_saved_replay_tokens"])
    with_unbloat_tok = int(report.get("estimated_with_unbloat_tokens", max(0, raw_tok - saved_tok)))
    red_pct = float(report["estimated_reduction_pct"])
    rem_pct = float(report.get("estimated_remaining_pct", round(100.0 - red_pct, 1) if raw_tok else 0.0))

    lines = [
        header,
        f"  Sessions / Turns      : {report['sessions_audited']} / {report['total_turns']:,}",
        f"  Raw Replay Tokens     : {raw_tok:,} (100.0%)",
        f"  With Unbloat (folded) : {with_unbloat_tok:,} ({rem_pct:.1f}%)",
        f"  Saved Replay Tokens   : {saved_tok:,} "
        f"(-{red_pct:.1f}%, pre-recall upper bound on tool outputs >= {report['threshold_tokens']} tok)",
    ]
    if show_pricing:
        lines.extend(
            [
                f"  Est. Uncached Spend   : ${report['estimated_uncached_cost_usd']:.4f} "
                f"(est. save ${report['estimated_uncached_savings_usd']:.4f})",
                f"  Est. Cached Spend     : ${report['estimated_cached_cost_usd']:.4f} "
                f"(est. save ${report['estimated_cached_savings_usd']:.4f})",
            ]
        )
    if report["reported_cache_write_tokens"] or report["reported_cache_read_tokens"]:
        thrash_val = report.get("hot_cache_thrash_events")
        thrash_display = "n/a" if thrash_val is None else str(thrash_val)
        lines.append(
            f"  Reported Cache W / R  : {report['reported_cache_write_tokens']:,} / "
            f"{report['reported_cache_read_tokens']:,} tok "
            f"(hot-cache thrash events: {thrash_display})"
        )
    bombs = report.get("top_bloat_bombs") or []
    if bombs:
        lines.append("  Top Bloat Bombs (ranked by tokens x remaining turns):")
        for i, b in enumerate(bombs, 1):
            lines.append(
                f"    {i}. {b['label']} ({b['session']}): "
                f"{b['tokens']:,} tok x {b['remaining_turns']} turns = {b['cumulative_replay_tokens']:,} replay tok"
            )
    if isinstance(live, dict):
        lines.extend(_format_live_vault_block(live))
    return "\n".join(lines)


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def _fmt_compact_tokens(n: int) -> str:
    val = max(0, int(n))
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f}B"
    if val >= 100_000_000:
        return f"{val / 1_000_000:.1f}M"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    return f"{val:,}"


def _fmt_usd_ref(amount: float) -> str:
    val = max(0.0, float(amount))
    if val == 0.0:
        return "$0.00"
    if val >= 1.0:
        return f"${val:,.2f}"
    if val >= 0.01:
        return f"${val:.3f}"
    return f"${val:.4f}"


def _fmt_rate_per_mtok(rate: float) -> str:
    scaled = round(rate * 1000)
    if scaled % 10 == 0:
        return f"${rate:.2f}/M"
    return f"${rate:.3f}/M"


def _clip_plain(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def format_audit_card(
    report: dict[str, Any],
    *,
    color: bool = False,
    unicode_box: bool = True,
) -> str:
    """Render a screenshot-ready 76-column terminal card summarizing offline session bloat."""
    inner_w = 72  # 72 content chars + 2 padding spaces + 2 border chars = 76 cols total
    if unicode_box:
        tl, tr, bl, br, hz, vt, ml, mr = "╭", "╮", "╰", "╯", "─", "│", "├", "┤"
        bar_full, bar_empty, sep_dot = "█", "░", "·"
    else:
        tl, tr, bl, br, hz, vt, ml, mr = "+", "+", "+", "+", "-", "|", "+", "+"
        bar_full, bar_empty, sep_dot = "#", ".", "|"

    def sty(text: str, code: str) -> str:
        if not color or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def vis_len(s: str) -> int:
        return len(_ANSI_ESCAPE_RE.sub("", s))

    border_top = sty(f"{tl}{hz * (inner_w + 2)}{tr}", "2")
    border_mid = sty(f"{ml}{hz * (inner_w + 2)}{mr}", "2")
    border_bot = sty(f"{bl}{hz * (inner_w + 2)}{br}", "2")
    v_side = sty(vt, "2")

    def row(content: str) -> str:
        pad = max(0, inner_w - vis_len(content))
        return f"{v_side} {content}{' ' * pad} {v_side}"

    def plain_row(text: str, ansi_code: str = "") -> str:
        clipped = _clip_plain(text, inner_w)
        return row(sty(clipped, ansi_code) if ansi_code else clipped)

    title_left = "UNBLOAT SESSION AUDIT"
    title_right = f"100% offline {sep_dot} v{__version__}"
    gap = max(1, inner_w - len(title_left) - len(title_right))
    header_line = row(f"{sty(title_left, '1;36')}{' ' * gap}{sty(title_right, '2')}")

    live = report.get("live_vault_stats")
    sessions_audited = _as_int(report.get("sessions_audited", 0))
    if sessions_audited <= 0:
        out = [
            border_top,
            header_line,
            border_mid,
            plain_row("No readable local JSONL or SQLite agent transcripts found.", "33"),
            plain_row("Pass a path explicitly: unbloat audit ~/.claude/projects"),
            plain_row("Supports: Claude Code, Antigravity, Codex CLI, Hermes state.db"),
        ]
        if isinstance(live, dict):
            net_tok = _fmt_compact_tokens(_as_int(live.get("total_net_tokens_saved", 0)))
            net_pct = float(live.get("net_reduction_pct", 0.0))
            folds_n = _as_int(live.get("folds_count", 0))
            out.extend(
                [
                    border_mid,
                    plain_row("LIVE UNBLOAT VAULT (actual measured)", "1"),
                    plain_row(f"  Net saved: {net_tok} tok (-{net_pct:.1f}%) across {folds_n:,} folds", "32"),
                ]
            )
        out.append(border_bot)
        return "\n".join(out)

    total_turns = _as_int(report.get("total_turns", 0))
    raw_models = report.get("detected_models") or ([] if not report.get("model") else [report["model"]])
    clean_models = [
        _sanitize_audit_identifier(m, fallback="unknown", max_len=40)
        for m in raw_models
        if isinstance(m, str) and m.strip()
    ]
    if not clean_models:
        model_summary = "auto"
    elif len(clean_models) == 1:
        model_summary = clean_models[0]
    else:
        model_summary = f"{clean_models[0]} +{len(clean_models) - 1} more"

    sub_plain = _clip_plain(
        f"{sessions_audited:,} sessions {sep_dot} {total_turns:,} turns {sep_dot} models: {model_summary}",
        inner_w,
    )

    raw_tok = max(0, _as_int(report.get("cumulative_replay_tokens", 0)))
    saved_tok = max(0, _as_int(report.get("estimated_saved_replay_tokens", 0)))
    with_unbloat_tok = max(
        0,
        _as_int(report.get("estimated_with_unbloat_tokens", max(0, raw_tok - saved_tok))),
    )
    red_pct = float(report.get("estimated_reduction_pct", 0.0))
    rem_pct = float(report.get("estimated_remaining_pct", round(100.0 - red_pct, 1) if raw_tok else 0.0))
    threshold_tok = _as_int(report.get("threshold_tokens", 400))

    bar_w = 26
    if raw_tok <= 0:
        raw_bar_str = bar_empty * bar_w
        unb_bar_str = bar_empty * bar_w
    else:
        raw_bar_str = sty(bar_full * bar_w, "31")
        ratio = max(0.0, min(1.0, with_unbloat_tok / raw_tok))
        filled = int(round(ratio * bar_w))
        if 0 < saved_tok < raw_tok:
            filled = max(1, min(bar_w - 1, filled))
        elif saved_tok >= raw_tok and with_unbloat_tok == 0:
            filled = 0
        unb_bar_str = sty(bar_full * filled, "32") + sty(bar_empty * (bar_w - filled), "2")

    raw_num = f"{_fmt_compact_tokens(raw_tok)} tok"
    unb_num = f"{_fmt_compact_tokens(with_unbloat_tok)} tok"
    num_w = max(len(raw_num), len(unb_num), 10)
    raw_row_line = row(
        f"  Raw Replay    {raw_bar_str}  {raw_num:>{num_w}}  (100.0%)"
    )
    unb_row_line = row(
        f"  With Unbloat  {unb_bar_str}  {unb_num:>{num_w}}  ({rem_pct:5.1f}%)"
    )
    avoid_plain = _clip_plain(
        f"  Foldable Cut  {_fmt_compact_tokens(saved_tok)} tok "
        f"(-{red_pct:.1f}% pre-recall bound, tools >= {threshold_tok} tok)",
        inner_w,
    )

    out = [
        border_top,
        header_line,
        row(sty(sub_plain, "2")),
        border_mid,
        plain_row("CONTEXT REPLAY (cumulative input replayed across turns)", "1"),
        raw_row_line,
        unb_row_line,
        row(sty(avoid_plain, "1;32" if saved_tok > 0 else "2")),
        border_mid,
    ]

    # Top Bloat Bomb highlight
    bombs = report.get("top_bloat_bombs") or []
    out.append(plain_row("TOP BLOAT BOMB (#1 single tool output replayed across turns)", "1"))
    if bombs:
        b0 = bombs[0]
        b0_label = _sanitize_audit_identifier(b0.get("label", "tool_result:tool"), fallback="tool_result:tool", max_len=44)
        b0_sess = _sanitize_audit_identifier(b0.get("session", "session"), fallback="session", max_len=28)
        b0_tok = _as_int(b0.get("tokens", 0))
        b0_turns = _as_int(b0.get("remaining_turns", 0))
        b0_rep = _as_int(b0.get("cumulative_replay_tokens", 0))
        b0_fold = _as_int(b0.get("folded_tokens", 0))

        bomb_head = _clip_plain(f"  {b0_label}  (session: {b0_sess})", inner_w)
        out.append(row(sty(bomb_head, "1;33")))

        fold_note = ""
        if 0 < b0_fold < b0_tok:
            cut_b0 = (1.0 - (b0_fold / b0_tok)) * 100.0
            fold_note = f"  (fold -> {_fmt_compact_tokens(b0_fold)} tok, -{cut_b0:.1f}%)"
        bomb_math = _clip_plain(
            f"  {b0_tok:,} tok x {b0_turns:,} turns = {_fmt_compact_tokens(b0_rep)} replay tok{fold_note}",
            inner_w,
        )
        out.append(row(sty(bomb_math, "33")))

        for idx, runner in enumerate(bombs[1:3], start=2):
            r_label = _sanitize_audit_identifier(runner.get("label", "tool"), fallback="tool", max_len=26)
            r_tok = _as_int(runner.get("tokens", 0))
            r_turns = _as_int(runner.get("remaining_turns", 0))
            r_rep = _as_int(runner.get("cumulative_replay_tokens", 0))
            turns_tag = f"{r_turns}t"
            runner_line = _clip_plain(
                f"  #{idx} {r_label:<26} {r_tok:>7,} tok x {turns_tag:<5} = {_fmt_compact_tokens(r_rep)} replay tok",
                inner_w,
            )
            out.append(row(sty(runner_line, "2")))
    else:
        out.append(plain_row(f"  No single tool output >= {threshold_tok} tok found in scanned turns.", "2"))

    # Honest reference cost section
    out.append(border_mid)
    raw_prov = _sanitize_audit_identifier(report.get("provider", "anthropic-sonnet"), fallback="anthropic-sonnet", max_len=32)
    explicit_prov = bool(report.get("show_pricing", False))
    if not explicit_prov and raw_prov == "uncached-generic":
        ref_key = "anthropic-sonnet"
    else:
        ref_key = raw_prov if raw_prov in PRICING_PRESETS else "anthropic-sonnet"
    ref_pricing = PRICING_PRESETS[ref_key]
    u_rate = ref_pricing.input_per_mtok
    c_rate = ref_pricing.input_per_mtok * ref_pricing.cache_read_multiplier

    raw_u = raw_tok * u_rate / 1_000_000.0
    unb_u = with_unbloat_tok * u_rate / 1_000_000.0
    sav_u = saved_tok * u_rate / 1_000_000.0
    raw_c = raw_tok * c_rate / 1_000_000.0
    unb_c = with_unbloat_tok * c_rate / 1_000_000.0
    sav_c = saved_tok * c_rate / 1_000_000.0

    out.append(plain_row(f"REFERENCE API COST ({ref_key} list rates, offline estimate)", "1"))
    u_tag = f"Uncached ({_fmt_rate_per_mtok(u_rate)})"
    c_tag = f"Cached   ({_fmt_rate_per_mtok(c_rate)})"
    tag_w = max(len(u_tag), len(c_tag))

    raw_u_s, unb_u_s, sav_u_s = _fmt_usd_ref(raw_u), _fmt_usd_ref(unb_u), _fmt_usd_ref(sav_u)
    raw_c_s, unb_c_s, sav_c_s = _fmt_usd_ref(raw_c), _fmt_usd_ref(unb_c), _fmt_usd_ref(sav_c)
    raw_w = max(len(raw_u_s), len(raw_c_s))
    unb_w = max(len(unb_u_s), len(unb_c_s))
    sav_w = max(len(sav_u_s), len(sav_c_s))

    u_line = _clip_plain(
        f"  {u_tag:<{tag_w}} : {raw_u_s:>{raw_w}} -> {unb_u_s:>{unb_w}}  (est. save {sav_u_s:>{sav_w}})",
        inner_w,
    )
    out.append(row(u_line))
    if ref_pricing.cache_read_multiplier < 1.0:
        c_line = _clip_plain(
            f"  {c_tag:<{tag_w}} : {raw_c_s:>{raw_w}} -> {unb_c_s:>{unb_w}}  (est. save {sav_c_s:>{sav_w}})",
            inner_w,
        )
        out.append(row(sty(c_line, "36") if saved_tok > 0 else c_line))
    else:
        out.append(plain_row(f"  {'Cached tier':<{tag_w}} : n/a for {ref_key} preset (1.0x read rate)", "2"))

    rep_cr = _as_int(report.get("reported_cache_read_tokens", 0))
    if rep_cr > 0:
        note_line = f"  Note: list-rate bounds (logs report {_fmt_compact_tokens(rep_cr)} cache-read tok; plans vary)"
    else:
        note_line = "  Note: pre-recall list-rate bounds only; subscriptions & cache mix vary"
    out.append(plain_row(note_line, "2"))

    if isinstance(live, dict):
        net_tok = _fmt_compact_tokens(_as_int(live.get("total_net_tokens_saved", 0)))
        net_pct = float(live.get("net_reduction_pct", 0.0))
        folds_n = _as_int(live.get("folds_count", 0))
        unfolds_n = _as_int(live.get("unfolds_count", 0))
        srch_n = _as_int(live.get("searches_count", 0))
        out.extend(
            [
                border_mid,
                plain_row("LIVE UNBLOAT VAULT (actual measured on this machine)", "1"),
                plain_row(
                    f"  Net saved {net_tok} tok (-{net_pct:.1f}%) across "
                    f"{folds_n:,} folds / {unfolds_n:,} unfolds / {srch_n:,} searches",
                    "32",
                ),
            ]
        )

    out.extend(
        [
            border_mid,
            plain_row("Fix in 1 command: unbloat setup --client claude-code --apply", "36"),
            border_bot,
        ]
    )
    return "\n".join(out)
