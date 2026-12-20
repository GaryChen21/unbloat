"""Offline, privacy-preserving session bloat & prompt-cache auditor (`unbloat audit`).

Reads local agent session JSONL transcripts (Claude Code format or generic
`{"role", "content", "timestamp"}` JSONL) completely offline and estimates:
  - Cumulative O(N^2) input tokens replayed across turns
  - Top "bloat bombs" ranked by cumulative replay (`tokens * remaining_turns`)
  - Hot-cache invalidation / thrash events (prefix drops within provider TTL)
  - Estimated savings if Unbloat had folded bulky payloads (conservative 80% fold)

Never sends data over the network and never prints raw transcript contents.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .scheduler import PRICING_PRESETS
from .tokenizer import count_tokens, tokenizer_backend

CONSERVATIVE_FOLD_KEEP_RATIO = 0.20  # 80% estimated reduction (conservative vs 68-90% observed)
MIN_FOLDED_DIGEST_TOKENS = 60


@dataclass
class BloatItem:
    session: str
    label: str
    tokens: int
    remaining_turns: int
    replay_tokens: int


def _parse_timestamp(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None
    return None


def _extract_turn_items(entry: dict[str, Any]) -> tuple[str | None, list[tuple[str, str]], dict[str, Any] | None]:
    """Extract `(role, [(label, text), ...], usage)` from a Claude Code or generic JSONL record."""
    # Claude Code transcript format: {"type": "user"|"assistant", "message": {"role": ..., "content": ..., "usage": ...}}
    msg = entry.get("message")
    if isinstance(msg, dict) and entry.get("type") in ("user", "assistant"):
        role = str(msg.get("role") or entry.get("type"))
        content = msg.get("content")
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
    elif "role" in entry and "content" in entry:
        role = str(entry["role"])
        content = entry["content"]
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else None
    else:
        return None, [], None

    items: list[tuple[str, str]] = []
    if isinstance(content, str):
        if content:
            items.append((f"{role}:message", content))
    elif isinstance(content, list):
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
                    txt = json.dumps(inner, ensure_ascii=False) if inner is not None else ""
                if txt:
                    tid = str(block.get("tool_use_id", ""))
                    items.append((f"tool_result:{tid or 'anon'}", txt))
            elif btype == "tool_use":
                inp = block.get("input")
                name = str(block.get("name", "tool"))
                if inp is not None:
                    txt = json.dumps(inp, ensure_ascii=False)
                    items.append((f"tool_use:{name}", txt))
            elif btype == "text":
                txt = str(block.get("text", ""))
                if txt:
                    items.append((f"{role}:text", txt))
    return role, items, usage


def discover_default_transcripts(limit: int = 25) -> list[Path]:
    """Find the most recent Claude Code JSONL session transcripts, if present."""
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return []
    files = [p for p in base.rglob("*.jsonl") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


def audit_transcripts(
    paths: list[Path],
    provider: str = "anthropic-sonnet",
    threshold_tokens: int = 400,
    top_n: int = 5,
) -> dict[str, Any]:
    """Audit one or more JSONL transcript files and return structured bloat metrics."""
    if provider not in PRICING_PRESETS:
        raise ValueError(f"Unknown provider '{provider}'. Choose from: {', '.join(PRICING_PRESETS)}")
    pricing = PRICING_PRESETS[provider]
    base_rate = pricing.input_per_mtok / 1_000_000.0
    write_mult = pricing.cache_write_multiplier
    read_mult = pricing.cache_read_multiplier
    ttl_s = float(pricing.ttl_seconds)

    paths = [Path(p) for p in paths]  # accept str paths from CLI/tests without an AttributeError

    sessions_audited = 0
    total_turns = 0
    total_cumulative_replay = 0
    total_foldable_replay = 0
    total_estimated_saved_replay = 0
    hot_cache_thrash_events = 0
    reported_cache_writes = 0
    reported_cache_reads = 0
    all_bombs: list[BloatItem] = []

    for path in paths:
        if not path.exists() or not path.is_file():
            continue
        turns: list[tuple[float | None, list[tuple[str, int]], int]] = []
        tool_id_names: dict[str, str] = {}
        prev_ts: float | None = None
        prev_input_est = 0
        pending_assistant: list[tuple[str, int]] = []
        pending_prefix = 0

        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                # Map tool_use_id -> tool name for nicer labels without exposing content.
                msg = entry.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                    for blk in msg["content"]:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            bid = str(blk.get("id", ""))
                            bname = str(blk.get("name", ""))
                            if bid and bname:
                                tool_id_names[bid] = bname

                role, items, usage = _extract_turn_items(entry)
                if not items:
                    continue

                ts = _parse_timestamp(entry.get("timestamp"))
                reported_prefix = 0
                if usage:
                    cw = int(usage.get("cache_creation_input_tokens") or 0)
                    cr = int(usage.get("cache_read_input_tokens") or 0)
                    reported_cache_writes += cw
                    reported_cache_reads += cr
                    # Server-reported prompt size for THIS request: the only non-guessed
                    # number for "how big was the prefix". Used as the billing baseline.
                    reported_prefix = int(usage.get("input_tokens") or 0) + cw + cr
                    if prev_ts is not None and ts is not None and (ts - prev_ts) < ttl_s:
                        if prev_input_est > 2000 and cw > 1500 and cr < prev_input_est * 0.5:
                            hot_cache_thrash_events += 1
                    if reported_prefix > 0:
                        prev_input_est = reported_prefix

                if ts is not None:
                    prev_ts = ts

                counted: list[tuple[str, int]] = []
                for label, txt in items:
                    if label.startswith("tool_result:"):
                        tid = label.split(":", 1)[1]
                        if tid in tool_id_names:
                            label = f"tool_result:{tool_id_names[tid]}"
                    counted.append((label, count_tokens(txt)))

                # A transcript line is not an API request. Assistant lines are the RESPONSE
                # to the previous request: they become prefix material for the next one.
                # Counting them as turns doubled `remaining_turns` and inflated replay ~2x.
                if role == "assistant":
                    pending_assistant.extend(counted)
                    # Claude Code puts usage on the assistant entry, so its provider-reported
                    # prefix has to travel to the next user turn; dropping it made the
                    # "trust the reported prefix" branch never fire for that format.
                    pending_prefix = max(pending_prefix, reported_prefix)
                    continue
                merged = pending_assistant + counted
                pending_assistant = []
                turns.append((ts, merged, max(reported_prefix, pending_prefix)))
                pending_prefix = 0

        if not turns:
            continue

        sessions_audited += 1
        n_turns = len(turns)
        total_turns += n_turns
        running_prefix = 0
        for idx, (_ts, counted, reported_prefix) in enumerate(turns):
            remaining = n_turns - idx
            # The provider told us how big the prefix really was; trust it over our own
            # token sum when it is larger (delta digests, system prompt, tool schemas).
            # `reported_prefix` already includes THIS turn's content, so adding the items on
            # top of it counted the turn twice (2006 instead of 2000 for two 1000-token turns).
            counted_sum = sum(tok for _, tok in counted)
            if reported_prefix:
                running_prefix = max(running_prefix + counted_sum, reported_prefix)
            else:
                running_prefix += counted_sum
            for label, tok in counted:
                if tok >= threshold_tokens:
                    replay = tok * remaining
                    folded_est = min(tok, max(MIN_FOLDED_DIGEST_TOKENS, int(tok * CONSERVATIVE_FOLD_KEEP_RATIO)))
                    saved_replay = max(0, (tok - folded_est) * remaining)
                    total_foldable_replay += replay
                    total_estimated_saved_replay += saved_replay
                    all_bombs.append(
                        BloatItem(
                            session=path.name,
                            label=label,
                            tokens=tok,
                            remaining_turns=remaining,
                            replay_tokens=replay,
                        )
                    )
            total_cumulative_replay += running_prefix

    all_bombs.sort(key=lambda b: b.replay_tokens, reverse=True)
    top_bombs = [
        {
            "session": b.session,
            "label": b.label,
            "tokens": b.tokens,
            "remaining_turns": b.remaining_turns,
            "cumulative_replay_tokens": b.replay_tokens,
        }
        for b in all_bombs[:top_n]
    ]

    est_uncached_cost = total_cumulative_replay * base_rate
    est_cached_cost = total_cumulative_replay * base_rate * read_mult
    est_uncached_saved = total_estimated_saved_replay * base_rate
    est_cached_saved = total_estimated_saved_replay * base_rate * read_mult
    reduction_pct = (
        (total_estimated_saved_replay / total_cumulative_replay) * 100.0
        if total_cumulative_replay
        else 0.0
    )

    return {
        "provider": provider,
        "tokenizer": tokenizer_backend(),
        "threshold_tokens": threshold_tokens,
        "sessions_audited": sessions_audited,
        "total_turns": total_turns,
        "cumulative_replay_tokens": total_cumulative_replay,
        "foldable_replay_tokens": total_foldable_replay,
        "estimated_saved_replay_tokens": total_estimated_saved_replay,
        "estimated_reduction_pct": round(reduction_pct, 1),
        "estimated_uncached_cost_usd": round(est_uncached_cost, 4),
        "estimated_cached_cost_usd": round(est_cached_cost, 4),
        "estimated_uncached_savings_usd": round(est_uncached_saved, 4),
        "estimated_cached_savings_usd": round(est_cached_saved, 4),
        "reported_cache_write_tokens": reported_cache_writes,
        "reported_cache_read_tokens": reported_cache_reads,
        "hot_cache_thrash_events": hot_cache_thrash_events,
        "top_bloat_bombs": top_bombs,
        "cache_write_multiplier": write_mult,
        "cache_read_multiplier": read_mult,
    }


def format_audit_report(report: dict[str, Any]) -> str:
    """Render a crisp, shareable terminal audit report (no raw content exposed)."""
    if report["sessions_audited"] == 0:
        return (
            "Unbloat Audit: no readable JSONL transcripts found.\n"
            "Pass one or more files/directories explicitly, e.g.: `unbloat audit ~/.claude/projects`"
        )

    lines = [
        f"Unbloat Offline Session Audit ({report['provider']}, tokenizer={report['tokenizer']})",
        f"  Sessions / Turns       : {report['sessions_audited']} / {report['total_turns']:,}",
        f"  Cumulative Replay Tok  : {report['cumulative_replay_tokens']:,}",
        f"  Est. Saved Replay Tok  : {report['estimated_saved_replay_tokens']:,} "
        f"(-{report['estimated_reduction_pct']:.1f}%, conservative 80% fold on items >= {report['threshold_tokens']} tok)",
        f"  Est. Uncached Spend    : ${report['estimated_uncached_cost_usd']:.4f} "
        f"(est. save ${report['estimated_uncached_savings_usd']:.4f})",
        f"  Est. Cached Spend      : ${report['estimated_cached_cost_usd']:.4f} "
        f"(est. save ${report['estimated_cached_savings_usd']:.4f})",
    ]
    if report["reported_cache_write_tokens"] or report["reported_cache_read_tokens"]:
        lines.append(
            f"  Reported Cache W / R   : {report['reported_cache_write_tokens']:,} / "
            f"{report['reported_cache_read_tokens']:,} tok "
            f"(hot-cache thrash events: {report['hot_cache_thrash_events']})"
        )
    bombs = report.get("top_bloat_bombs") or []
    if bombs:
        lines.append("  Top Bloat Bombs (ranked by tokens x remaining turns):")
        for i, b in enumerate(bombs, 1):
            lines.append(
                f"    {i}. {b['label']} ({b['session']}): "
                f"{b['tokens']:,} tok x {b['remaining_turns']} turns = {b['cumulative_replay_tokens']:,} replay tok"
            )
    return "\n".join(lines)
