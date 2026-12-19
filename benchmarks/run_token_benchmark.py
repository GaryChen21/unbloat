"""Study 1: Exact BPE (`tiktoken:o200k_base`) & Provider Prompt-Cache Economic Benchmark.

Evaluates 4 context strategies across 4 realistic 25-turn workloads (100 turns total):
  1. `raw_full_context`       — Standard append-only full chat & tool outputs
  2. `hard_truncation_30`     — Naive 30-line head/tail cap (permanent middle-line data loss)
  3. `cache_blind_compaction` — Summarizes/rewrites history every 3 turns ignoring 5m cache TTL
  4. `unbloat`        — Lossless Ingress Folding + Single Whiteboard + Clean-Room Branch
                                + Cache-TTL-Aware Handoff Capsule (including full unfold costs)
"""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from benchmarks.datasets.workloads import SimTurn, build_100_turn_workloads
from unbloat.scheduler import CacheAwareScheduler, PRICING_PRESETS, ProviderPricing
from unbloat.tokenizer import count_tokens, tokenizer_backend
from unbloat.vault import UnbloatVault


@dataclass
class BillingLedger:
    raw_input_tokens_sum: int = 0
    peak_context_tokens: int = 0
    evidence_total: int = 0
    evidence_accessible: int = 0
    compactions_triggered: int = 0
    cache_invalidations_on_hot_ttl: int = 0

    def record_evidence(self, accessible: bool) -> None:
        self.evidence_total += 1
        if accessible:
            self.evidence_accessible += 1


class PrefixCacheMeter:
    """Exact message-prefix KV-cache billing simulator across multiple provider pricing models."""

    def __init__(self, presets: list[str]) -> None:
        self.pricings: dict[str, ProviderPricing] = {k: PRICING_PRESETS[k] for k in presets}
        self.prev_messages: dict[str, list[str]] = {k: [] for k in presets}
        self.cost_usd: dict[str, float] = {k: 0.0 for k in presets}
        self.cached_read_tokens: dict[str, int] = {k: 0 for k in presets}
        self.uncached_write_tokens: dict[str, int] = {k: 0 for k in presets}

    def bill_turn(
        self,
        messages: list[str],
        msg_tokens: list[int],
        delta_seconds: float,
        is_first_turn: bool,
    ) -> bool:
        """Bill one LLM API call against each provider's exact prefix-cache rule.

        Returns True if an early prefix mutation broke an active 5-minute hot cache.
        """
        total_tok = sum(msg_tokens)
        broke_hot_cache = False

        for key, p in self.pricings.items():
            unit = p.input_per_mtok / 1_000_000.0
            prev = self.prev_messages[key]
            cache_hot = (not is_first_turn) and (p.ttl_seconds > 0) and (delta_seconds < p.ttl_seconds)

            if not cache_hot:
                hit_tok = 0
            else:
                hit_tok = 0
                common_len = min(len(prev), len(messages))
                mutated_early = False
                for idx in range(common_len):
                    if prev[idx] == messages[idx]:
                        hit_tok += msg_tokens[idx]
                    else:
                        if idx < len(prev) - 1:
                            mutated_early = True
                        break
                if len(messages) < len(prev):
                    mutated_early = True
                if mutated_early and p.cache_read_multiplier < 1.0:
                    broke_hot_cache = True

            miss_tok = max(0, total_tok - hit_tok)
            turn_cost = unit * (
                hit_tok * p.cache_read_multiplier + miss_tok * p.cache_write_multiplier
            )
            self.cost_usd[key] += turn_cost
            self.cached_read_tokens[key] += hit_tok
            self.uncached_write_tokens[key] += miss_tok
            self.prev_messages[key] = list(messages)

        return broke_hot_cache


def _truncate_30_lines(text: str) -> tuple[str, set[int]]:
    """Keep first 20 + last 10 lines; return truncated string and set of surviving 1-based line numbers."""
    lines = text.splitlines()
    n = len(lines)
    if n <= 30:
        return text, set(range(1, n + 1))
    kept_indices = set(range(1, 21)) | set(range(n - 9, n + 1))
    rendered = (
        "\n".join(lines[:20])
        + f"\n... [TRUNCATED {n - 30} MIDDLE LINES PERMANENTLY] ...\n"
        + "\n".join(lines[-10:])
    )
    return rendered, kept_indices


def simulate_workload(turns: list[SimTurn], strategy: str) -> dict[str, Any]:
    presets = ["uncached-generic", "openai-frontier", "anthropic-sonnet"]
    meter = PrefixCacheMeter(presets)
    ledger = BillingLedger()

    with tempfile.TemporaryDirectory() as tmpdir:
        vault = UnbloatVault(root_dir=tmpdir, min_fold_tokens=100)
        scheduler = CacheAwareScheduler("anthropic-sonnet")

        messages: list[str] = ["SYSTEM: Expert engineering assistant. Reason thoroughly and verify every claim."]
        msg_tokens: list[int] = [count_tokens(messages[0]) + 4]
        slot_by_label: dict[str, str] = {}
        reclaimable_estimate = 0
        sim_clock = 1_000_000.0

        def append_msg(role: str, text: str) -> None:
            framed = f"{role}: {text}"
            messages.append(framed)
            msg_tokens.append(count_tokens(framed) + 4)

        evidence_checks: list[tuple[str, str | None, int | None]] = []
        for idx, turn in enumerate(turns):
            is_first = idx == 0
            sim_clock += turn.delta_seconds

            # -----------------------------------------------------------------
            # Pre-turn compaction policies
            # -----------------------------------------------------------------
            if strategy == "cache_blind_compaction" and idx > 0 and idx % 3 == 0 and len(messages) > 5:
                # Rewrites history prefix every 3 turns regardless of hot cache TTL!
                old_blob = "\n".join(messages[1:-2])
                summary_tok_target = max(180, count_tokens(old_blob) // 5)
                # Keep ~20% summary length + charge summarization LLM call itself!
                words = old_blob.split()
                compact_summary = f"SUMMARY_TURN_{turn.turn_index}: " + " ".join(words[: summary_tok_target // 2])
                # Summarization call also consumes the prefix tokens once!
                sum_call_msgs = list(messages[:-2]) + ["USER: Summarize conversation state concisely."]
                sum_call_toks = [count_tokens(m) + 4 for m in sum_call_msgs]
                ledger.raw_input_tokens_sum += sum(sum_call_toks)
                meter.bill_turn(sum_call_msgs, sum_call_toks, delta_seconds=2.0, is_first_turn=False)

                messages = [messages[0], f"SYSTEM_SUMMARY: {compact_summary}"] + messages[-2:]
                msg_tokens = [count_tokens(m) + 4 for m in messages]
                ledger.compactions_triggered += 1

            elif strategy == "unbloat" and idx > 0:
                active_tok = sum(msg_tokens)
                decision = scheduler.evaluate(
                    active_context_tokens=active_tok,
                    reclaimable_tokens=reclaimable_estimate,
                    elapsed_seconds=turn.delta_seconds,
                    expected_remaining_turns=max(1, len(turns) - idx),
                )
                if decision.action.startswith("COMPACT_NOW") and len(messages) > 6:
                    capsule = vault.export_handoff_capsule()
                    recent_tail = messages[-2:]
                    messages = [messages[0], f"SYSTEM_CAPSULE:\n{capsule}"] + recent_tail
                    msg_tokens = [count_tokens(m) + 4 for m in messages]
                    reclaimable_estimate = 0
                    ledger.compactions_triggered += 1

            # -----------------------------------------------------------------
            # Turn execution by kind & strategy
            # -----------------------------------------------------------------
            if turn.kind == "ingest_payload":
                n_lines = len(turn.payload.splitlines())
                if strategy in ("raw_full_context", "cache_blind_compaction"):
                    append_msg("USER", f"{turn.user_prompt}\n\n{turn.payload}")
                    if turn.evidence_line is not None:
                        src_lines = turn.payload.splitlines()
                        needle = src_lines[turn.evidence_line - 1].strip() if 1 <= turn.evidence_line <= len(src_lines) else ""
                        evidence_checks.append((needle, None, turn.evidence_line))

                elif strategy == "hard_truncation_30":
                    trunc_txt, kept = _truncate_30_lines(turn.payload)
                    append_msg("USER", f"{turn.user_prompt}\n\n{trunc_txt}")
                    if turn.evidence_line is not None:
                        ledger.record_evidence(accessible=(turn.evidence_line in kept))

                elif strategy == "unbloat":
                    fold_res = vault.fold(turn.payload, label=turn.payload_label, timestamp=sim_clock)
                    slot_by_label[turn.payload_label] = fold_res.slot_id
                    append_msg("USER", f"{turn.user_prompt}\n\n{fold_res.rendered}")
                    reclaimable_estimate += fold_res.emitted_tokens // 2
                    if turn.evidence_line is not None:
                        src_lines = turn.payload.splitlines()
                        needle = src_lines[turn.evidence_line - 1].strip() if 1 <= turn.evidence_line <= len(src_lines) else ""
                        evidence_checks.append((needle, fold_res.slot_id, turn.evidence_line))

            elif turn.kind == "unfold_query":
                if strategy == "unbloat" and turn.payload_label in slot_by_label and turn.unfold_range:
                    sid = slot_by_label[turn.payload_label]
                    s_ln, e_ln = turn.unfold_range
                    append_msg("USER", turn.user_prompt)
                    # Bill the tool-call planning step honestly!
                    ledger.raw_input_tokens_sum += sum(msg_tokens)
                    ledger.peak_context_tokens = max(ledger.peak_context_tokens, sum(msg_tokens))
                    broke = meter.bill_turn(messages, msg_tokens, turn.delta_seconds, is_first)
                    if broke:
                        ledger.cache_invalidations_on_hot_ttl += 1

                    # Now append the assistant tool call + verbatim unfolded slice and bill follow-up!
                    append_msg("ASSISTANT_TOOL_CALL", f"unbloat_unfold(slot_id='{sid}', start_line={s_ln}, end_line={e_ln})")
                    unfolded_slice = vault.unfold(sid, start_line=s_ln, end_line=e_ln, timestamp=sim_clock)
                    append_msg("TOOL_RESULT", unfolded_slice)
                    reclaimable_estimate += count_tokens(unfolded_slice)

                    ledger.raw_input_tokens_sum += sum(msg_tokens)
                    ledger.peak_context_tokens = max(ledger.peak_context_tokens, sum(msg_tokens))
                    meter.bill_turn(messages, msg_tokens, delta_seconds=3.0, is_first_turn=False)
                    append_msg("ASSISTANT", turn.assistant_reply)
                    continue
                else:
                    append_msg("USER", turn.user_prompt)

            elif turn.kind == "draft_revision":
                if strategy == "unbloat":
                    b_info = vault.board_set(
                        turn.payload_label,
                        turn.payload,
                        note=turn.user_prompt,
                        timestamp=sim_clock,
                    )
                    append_msg("USER", f"{turn.user_prompt}\n{b_info['receipt']}")
                    reclaimable_estimate += count_tokens(b_info["receipt"])
                elif strategy == "hard_truncation_30":
                    trunc_txt, _ = _truncate_30_lines(turn.payload)
                    append_msg("USER", f"{turn.user_prompt}\n\n{trunc_txt}")
                else:
                    append_msg("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            elif turn.kind == "dead_branch_attempt":
                if strategy == "unbloat":
                    note_out = vault.branch_note(turn.payload_label, turn.payload, timestamp=sim_clock)
                    # Clean-room subagent/quarantine keeps raw failed dump out of main chat!
                    append_msg("USER", f"{turn.user_prompt}\n{note_out}")
                    reclaimable_estimate += count_tokens(note_out)
                else:
                    append_msg("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            elif turn.kind == "dead_branch_resolve":
                if strategy == "unbloat":
                    res = vault.branch_resolve(turn.payload_label, turn.payload, timestamp=sim_clock)
                    append_msg("USER", f"{turn.user_prompt}\n{res['summary']}")
                else:
                    append_msg("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            else:  # qa_turn
                append_msg("USER", turn.user_prompt)

            # Bill main LLM turn
            cur_tok = sum(msg_tokens)
            ledger.raw_input_tokens_sum += cur_tok
            ledger.peak_context_tokens = max(ledger.peak_context_tokens, cur_tok)
            broke = meter.bill_turn(messages, msg_tokens, turn.delta_seconds, is_first)
            if broke:
                ledger.cache_invalidations_on_hot_ttl += 1

            append_msg("ASSISTANT", turn.assistant_reply)

        # Verify actual end-of-session evidence survival (or verbatim vault.unfold retrieval).
        final_blob = "\n".join(messages)
        for needle, sid, lineno in evidence_checks:
            if not needle:
                ledger.record_evidence(accessible=False)
            elif sid is not None and sid != "inline" and lineno is not None:
                try:
                    retrieved = vault.unfold(sid, start_line=lineno, end_line=lineno, timestamp=sim_clock)
                    ledger.record_evidence(accessible=(needle in retrieved))
                except Exception:
                    ledger.record_evidence(accessible=False)
            else:
                ledger.record_evidence(accessible=(needle in final_blob))

        vault_stats = vault.stats() if strategy == "unbloat" else {}
        if "vault_dir" in vault_stats:
            vault_stats["vault_dir"] = "<ephemeral-benchmark-vault>"

    retention_pct = (
        (ledger.evidence_accessible / ledger.evidence_total) * 100.0
        if ledger.evidence_total > 0
        else 100.0
    )
    return {
        "strategy": strategy,
        "turns": len(turns),
        "cumulative_input_tokens": ledger.raw_input_tokens_sum,
        "peak_context_tokens": ledger.peak_context_tokens,
        "evidence_retention_pct": round(retention_pct, 1),
        "compactions_triggered": ledger.compactions_triggered,
        "hot_cache_invalidations": ledger.cache_invalidations_on_hot_ttl,
        "costs_usd": {k: round(v, 5) for k, v in meter.cost_usd.items()},
        "cached_read_tokens": meter.cached_read_tokens,
        "uncached_write_tokens": meter.uncached_write_tokens,
        "vault_stats": vault_stats,
    }


def main() -> int:
    workloads = build_100_turn_workloads()
    strategies = [
        "raw_full_context",
        "hard_truncation_30",
        "cache_blind_compaction",
        "unbloat",
    ]

    per_workload: dict[str, dict[str, Any]] = {}
    totals: dict[str, dict[str, Any]] = {
        s: {
            "turns": 0,
            "cumulative_input_tokens": 0,
            "peak_context_tokens_max": 0,
            "evidence_hits": 0,
            "evidence_total": 0,
            "hot_cache_invalidations": 0,
            "compactions_triggered": 0,
            "costs_usd": {"uncached-generic": 0.0, "openai-frontier": 0.0, "anthropic-sonnet": 0.0},
        }
        for s in strategies
    }

    for w_name, turns in workloads.items():
        per_workload[w_name] = {}
        for s in strategies:
            res = simulate_workload(turns, s)
            per_workload[w_name][s] = res

            t = totals[s]
            t["turns"] += res["turns"]
            t["cumulative_input_tokens"] += res["cumulative_input_tokens"]
            t["peak_context_tokens_max"] = max(t["peak_context_tokens_max"], res["peak_context_tokens"])
            ev_count = sum(1 for x in turns if x.evidence_line is not None)
            t["evidence_total"] += ev_count
            t["evidence_hits"] += int(round((res["evidence_retention_pct"] / 100.0) * ev_count))
            t["hot_cache_invalidations"] += res["hot_cache_invalidations"]
            t["compactions_triggered"] += res["compactions_triggered"]
            for pk, pv in res["costs_usd"].items():
                t["costs_usd"][pk] = round(t["costs_usd"][pk] + pv, 5)

    raw_base = totals["raw_full_context"]
    summary_table: dict[str, Any] = {}
    for s, t in totals.items():
        tok_red = (
            (1.0 - t["cumulative_input_tokens"] / raw_base["cumulative_input_tokens"]) * 100.0
        )
        peak_red = (
            (1.0 - t["peak_context_tokens_max"] / raw_base["peak_context_tokens_max"]) * 100.0
        )
        cost_red = {
            pk: round((1.0 - t["costs_usd"][pk] / raw_base["costs_usd"][pk]) * 100.0, 2)
            for pk in t["costs_usd"]
        }
        ev_pct = round((t["evidence_hits"] / t["evidence_total"]) * 100.0, 1)
        summary_table[s] = {
            **t,
            "evidence_retention_pct": ev_pct,
            "cumulative_token_reduction_vs_raw_pct": round(tok_red, 2),
            "peak_context_reduction_vs_raw_pct": round(peak_red, 2),
            "cost_reduction_vs_raw_pct": cost_red,
        }

    report = {
        "study": "Study 1: 100-Turn Exact BPE & Provider Prompt-Cache Economic Benchmark",
        "tokenizer": tokenizer_backend(),
        "total_workloads": len(workloads),
        "total_turns_per_strategy": 100,
        "aggregate_summary": summary_table,
        "per_workload": per_workload,
    }

    out_dir = ROOT / "benchmarks" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "study1_token_cache_benchmark.json"
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"=== STUDY 1 COMPLETE ({report['tokenizer']}, 100 turns/strategy) ===")
    for s, row in summary_table.items():
        print(
            f"{s:24s} | tok={row['cumulative_input_tokens']:9,d} "
            f"({row['cumulative_token_reduction_vs_raw_pct']:+6.2f}%) "
            f"| peak={row['peak_context_tokens_max']:6,d} "
            f"| uncached=${row['costs_usd']['uncached-generic']:.4f} "
            f"| openai_cache=${row['costs_usd']['openai-frontier']:.4f} ({row['cost_reduction_vs_raw_pct']['openai-frontier']:+6.2f}%) "
            f"| claude_cache=${row['costs_usd']['anthropic-sonnet']:.4f} ({row['cost_reduction_vs_raw_pct']['anthropic-sonnet']:+6.2f}%) "
            f"| evidence={row['evidence_retention_pct']:5.1f}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
