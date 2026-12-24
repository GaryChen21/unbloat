"""Token counting engine using exact BPE (`tiktoken`) when available with a calibrated stdlib fallback."""

from __future__ import annotations

import functools
import re
from typing import Any

_BPE_PIECE_RE = re.compile(
    # A whole upper-case word (`ERROR`, `MAX_RETRIES`) is a few tokens. It must come first, or the
    # next alternative takes it letter by letter. Upper-case runs inside base64 are left to that.
    r"""'(?:s|t|re|ve|m|ll|d)\b|(?<![A-Za-z0-9])[A-Z]{2,}(?![a-z0-9])|[A-Za-z_][a-z]{0,9}|[0-9]{1,3}|[^\sA-Za-z0-9]|\s+"""
)

# Empirical multipliers relative to OpenAI o200k_base (directional estimates, ~+/-5-10%).
# Use server-reported `usage.input_tokens` when exact billing counts are required.
PROVIDER_CALIBRATION: dict[str, float] = {
    "openai": 1.00,
    "anthropic": 1.14,
    "claude": 1.14,
    "gemini": 0.98,
    "google": 0.98,
    "deepseek": 1.02,
    "glm": 1.05,
    "qwen": 1.03,
    "kimi": 1.04,
}


def provider_multiplier(provider: str | None) -> float:
    """Return the calibrated token multiplier relative to o200k_base for `provider`."""
    if not provider:
        return 1.0
    low = provider.strip().lower()
    for prefix, mult in PROVIDER_CALIBRATION.items():
        if prefix in low:
            return mult
    return 1.0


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


def count_tokens(text: str, encoding_name: str = "o200k_base", provider: str | None = None) -> int:
    """Count tokens in `text` using exact BPE if available, else calibrated regex pieces.

    Exact for OpenAI-family models when `tiktoken` is installed (`pip install
    "unbloat[exact]"`). Without it the fallback is a coarse estimate: about +/-20% on logs
    and prose and up to +/-40% on dense source code, never a billing figure. When `provider`
    is passed (e.g. 'anthropic-sonnet', 'gemini-frontier'), the count is scaled by
    `provider_multiplier(provider)`, which is a directional estimate on top of that.
    """
    if not text:
        return 0
    enc = _load_tiktoken(encoding_name)
    if enc is not None:
        base = len(enc.encode(text, disallowed_special=()))
    else:
        # Calibrated zero-dependency BPE approximation for offline/minimal environments.
        # Accuracy: typically within ~20% of o200k_base on logs and prose, and up to ~40% on
        # dense source code (a regex cannot model whole-word merges). Counts a lone newline
        # or tab as a token; counting single whitespace as 0 made 3-line payloads read as 3
        # tokens where o200k_base says 5.
        pieces = _BPE_PIECE_RE.findall(text)
        base = 0
        for p in pieces:
            if p.isspace():
                if len(p) == 1:
                    # A single space usually merges into the next word; a lone newline or
                    # tab does not.
                    base += 0 if p == " " else 1
                else:
                    base += max(1, (len(p) + 3) // 4)
            else:
                # Multi-byte UTF-8 characters split more finely in byte-level BPE.
                b_len = len(p.encode("utf-8", errors="replace"))
                base += 1 if b_len <= 8 else (b_len + 5) // 6
        base = max(1, base)
    mult = provider_multiplier(provider)
    return base if mult == 1.0 else max(1, int(round(base * mult)))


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
