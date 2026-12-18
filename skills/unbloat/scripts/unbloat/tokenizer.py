"""Token counting engine using exact BPE (`tiktoken`) when available with a calibrated stdlib fallback."""

from __future__ import annotations

import functools
import re
from typing import Any

_BPE_PIECE_RE = re.compile(
    r"""'(?:s|t|re|ve|m|ll|d)\b|[A-Za-z_][a-z]{0,9}|[A-Z]{1,6}[a-z]{0,8}|[0-9]{1,3}|[^\sA-Za-z0-9]|\s+"""
)


@functools.lru_cache(maxsize=4)
def _load_tiktoken(encoding_name: str) -> Any | None:
    try:
        import tiktoken  # type: ignore

        return tiktoken.get_encoding(encoding_name)
    except Exception:
        return None


def tokenizer_backend(encoding_name: str = "o200k_base") -> str:
    """Return the active tokenizer backend identifier."""
    enc = _load_tiktoken(encoding_name)
    if enc is not None:
        return f"tiktoken:{encoding_name}"
    return "stdlib:regex-bpe-v1"


def count_tokens(text: str, encoding_name: str = "o200k_base") -> int:
    """Count tokens in `text` using exact BPE if available, else calibrated regex pieces."""
    if not text:
        return 0
    enc = _load_tiktoken(encoding_name)
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))

    # Calibrated zero-dependency BPE approximation for offline/minimal environments.
    pieces = _BPE_PIECE_RE.findall(text)
    count = 0
    for p in pieces:
        if p.isspace():
            # Indentation & newlines typically merge 1-4 whitespace chars per token.
            count += max(1, (len(p) + 3) // 4) if len(p) > 1 else 0
        else:
            # Multi-byte UTF-8 characters split more finely in byte-level BPE.
            b_len = len(p.encode("utf-8"))
            count += 1 if b_len <= 8 else (b_len + 5) // 6
    return max(1, count)


def count_message_tokens(messages: list[dict[str, Any]], encoding_name: str = "o200k_base") -> int:
    """Count chat-completion formatted input tokens across a list of role/content messages."""
    total = 3  # reply priming overhead
    for msg in messages:
        total += 4  # per-message framing tokens
        content = msg.get("content") or ""
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    total += count_tokens(str(part.get("text", "")), encoding_name)
                else:
                    total += count_tokens(str(part), encoding_name)
        else:
            total += count_tokens(str(content), encoding_name)
        if msg.get("tool_calls"):
            total += count_tokens(str(msg["tool_calls"]), encoding_name)
        if msg.get("name"):
            total += count_tokens(str(msg["name"]), encoding_name)
    return total
