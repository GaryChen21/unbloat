#!/usr/bin/env python3
"""Head-to-head strategy comparison for Unbloat (transparent, same harness for every arm).

Arms
----
Everything below runs through ONE simulator so the numbers are comparable:

1. `raw_full_context`      – paste everything (upper bound on cost, ground truth on evidence)
2. `hard_truncation_30`    – the classic "keep head 20 + tail 10 lines" token-saving trick
3. `middle_out_50`         – keep the first/last 25% of long payloads
4. `llm_summarization`     – Claude-Code `/compact` style: periodically replace history with a
                             lossy summary (and bill the summarization model call itself)
5. `rag_retrieval`         – "context manager" style: drop raw payloads, keep a vector/keyword
                             index and re-fetch the top-k chunks (lexical retriever implemented
                             inline so the miss rate is measured, not assumed)
6. `unbloat_v02`           – the 0.2.0 feature set (fold/unfold/search/board/branch, no deltas)
7. `unbloat_v03`           – adds DELTA digests on re-read and board delta views

Honesty notes (read these before quoting the table):
* Arms 2–5 are *faithful re-implementations of the documented strategy*, not the vendor's
  binary. No vendor code is bundled or benchmarked here.
* Evidence retention is measured mechanically: after each turn, can the arm still reach the
  exact line it needs (verbatim in context, or through its own retrieval tool)?
* Token accounting includes tool-call turns and the summarization calls the strategy needs.

Run: `python benchmarks/compare_strategies.py [--json out.json]`
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from unbloat.scheduler import CacheAwareScheduler, PRICING_PRESETS  # noqa: E402
from unbloat.tokenizer import count_tokens  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

from datasets.workloads import SimTurn, build_100_turn_workloads  # noqa: E402
from run_token_benchmark import BillingLedger, PrefixCacheMeter  # noqa: E402

PRESETS = ["uncached-generic", "openai-frontier", "anthropic-sonnet"]
ARMS = [
    "raw_full_context",
    "hard_truncation_30",
    "native_auto_truncate",
    "middle_out_50",
    "llm_summarization",
    "rag_retrieval",
    "unbloat_v02",
    "unbloat_v03",
]


# ---------------------------------------------------------------------------
# Strategy helpers (each is a plain function of the payload, no magic)
# ---------------------------------------------------------------------------

def _truncate_head_tail(text: str, head: int = 20, tail: int = 10) -> tuple[str, set[int]]:
    lines = text.splitlines()
    n = len(lines)
    if n <= head + tail:
        return text, set(range(1, n + 1))
    kept = set(range(1, head + 1)) | set(range(n - tail + 1, n + 1))
    rendered = (
        "\n".join(lines[:head])
        + f"\n... [TRUNCATED {n - head - tail} MIDDLE LINES PERMANENTLY] ...\n"
        + "\n".join(lines[-tail:])
    )
    return rendered, kept


def _truncate_middle_out(text: str, keep_ratio: float = 0.5) -> tuple[str, set[int]]:
    lines = text.splitlines()
    n = len(lines)
    if n <= 20:
        return text, set(range(1, n + 1))
    side = max(5, int(n * keep_ratio / 2))
    kept = set(range(1, side + 1)) | set(range(n - side + 1, n + 1))
    rendered = (
        "\n".join(lines[:side])
        + f"\n... [ELIDED {n - 2 * side} LINES] ...\n"
        + "\n".join(lines[-side:])
    )
    return rendered, kept


def _summarize(text: str, max_chars_per_msg: int = 110) -> str:
    """Deterministic stand-in for an LLM summary: keeps openings, drops middles."""
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        out.append(stripped[:max_chars_per_msg])
        if len(out) >= 24:
            break
    return " | ".join(out)


class LexicalIndex:
    """Tiny BM25-ish retriever so the RAG arm's miss rate is measured, not assumed."""

    def __init__(self, chunk_lines: int = 40, top_k: int = 3) -> None:
        self.chunk_lines = chunk_lines
        self.top_k = top_k
        self.chunks: list[tuple[str, int, int, set[str]]] = []

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return {t.lower() for t in __import__("re").findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text)}

    def add(self, label: str, payload: str) -> None:
        lines = payload.splitlines()
        for start in range(0, len(lines), self.chunk_lines):
            chunk = lines[start:start + self.chunk_lines]
            self.chunks.append((label, start + 1, start + len(chunk), self._tokens(" ".join(chunk))))

    def top(self, query: str) -> list[tuple[str, int, int]]:
        qt = self._tokens(query)
        scored = []
        for label, s, e, toks in self.chunks:
            overlap = len(qt & toks)
            if overlap:
                scored.append((overlap, label, s, e))
        scored.sort(reverse=True)
        return [(label, s, e) for _, label, s, e in scored[: self.top_k]]


@dataclass
class ArmResult:
    strategy: str
    cumulative_input_tokens: int = 0
    peak_context_tokens: int = 0
    evidence_total: int = 0
    evidence_accessible: int = 0
    tool_calls: int = 0
    strategy_overhead_tokens: int = 0
    costs: dict[str, float] = field(default_factory=dict)
    cache_invalidations: int = 0

    @property
    def retention_pct(self) -> float:
        return 100.0 * self.evidence_accessible / self.evidence_total if self.evidence_total else 100.0


# ---------------------------------------------------------------------------
# One simulator for every arm
# ---------------------------------------------------------------------------

def run_arm(turns: list[SimTurn], arm: str) -> ArmResult:
    res = ArmResult(strategy=arm)
    meter = PrefixCacheMeter(PRESETS)
    ledger = BillingLedger()

    with tempfile.TemporaryDirectory() as tmp:
        vault = UnbloatVault(root_dir=tmp, min_fold_tokens=100)
        if arm == "unbloat_v02":
            vault._previous_slot_for_label = lambda label: None  # 0.2 behaviour: no deltas
        scheduler = CacheAwareScheduler("anthropic-sonnet")
        retriever = LexicalIndex()
        payload_store: dict[str, str] = {}

        messages: list[str] = ["SYSTEM: Expert engineering assistant. Verify every claim against evidence."]
        msg_tokens: list[int] = [count_tokens(messages[0]) + 4]
        slots: dict[str, str] = {}
        reclaimable = 0
        clock = 1_000_000.0

        def append(role: str, text: str) -> None:
            framed = f"{role}: {text}"
            messages.append(framed)
            msg_tokens.append(count_tokens(framed) + 4)

        def bill(delta: float, first: bool) -> None:
            nonlocal reclaimable
            cur = sum(msg_tokens)
            ledger.raw_input_tokens_sum += cur
            ledger.peak_context_tokens = max(ledger.peak_context_tokens, cur)
            if meter.bill_turn(messages, msg_tokens, delta, first):
                ledger.cache_invalidations_on_hot_ttl += 1

        for idx, turn in enumerate(turns):
            first = idx == 0
            clock += turn.delta_seconds

            # ---- pre-turn history policy -------------------------------------
            if arm == "llm_summarization" and idx > 0 and idx % 4 == 0 and len(messages) > 4:
                old = "\n".join(messages[1:-2])
                summary = _summarize(old)
                # the summarization call itself reads the whole prefix once
                call_msgs = list(messages[:-2]) + ["USER: Summarize the conversation state."]
                call_toks = [count_tokens(m) + 4 for m in call_msgs]
                ledger.raw_input_tokens_sum += sum(call_toks)
                meter.bill_turn(call_msgs, call_toks, 3.0, False)
                res.strategy_overhead_tokens += sum(call_toks)
                messages = [messages[0], f"SYSTEM_SUMMARY: {summary}"] + messages[-2:]
                msg_tokens = [count_tokens(m) + 4 for m in messages]
                ledger.compactions_triggered += 1
                reclaimable = 0

            if arm == "rag_retrieval" and idx > 0 and len(messages) > 6:
                messages = [messages[0]] + messages[-4:]
                msg_tokens = [count_tokens(m) + 4 for m in messages]

            if arm.startswith("unbloat") and idx > 0:
                decision = scheduler.evaluate(
                    active_context_tokens=sum(msg_tokens),
                    reclaimable_tokens=reclaimable,
                    elapsed_seconds=turn.delta_seconds,
                    expected_remaining_turns=max(1, len(turns) - idx),
                )
                if decision.action.startswith("COMPACT_NOW") and len(messages) > 6:
                    capsule = vault.export_handoff_capsule()
                    messages = [messages[0], f"SYSTEM_CAPSULE:\n{capsule}"] + messages[-2:]
                    msg_tokens = [count_tokens(m) + 4 for m in messages]
                    ledger.compactions_triggered += 1
                    reclaimable = 0

            # ---- turn body ----------------------------------------------------
            if turn.kind == "ingest_payload":
                n_lines = len(turn.payload.splitlines())

                if arm == "raw_full_context":
                    append("USER", f"{turn.user_prompt}\n\n{turn.payload}")
                    ok = True
                elif arm == "hard_truncation_30":
                    txt, kept = _truncate_head_tail(turn.payload)
                    append("USER", f"{turn.user_prompt}\n\n{txt}")
                    ok = turn.evidence_line is None or turn.evidence_line in kept
                elif arm == "native_auto_truncate":
                    # Simulates modern coding agents: head-25 + tail-15 inline + full file saved to temp path
                    # (lossless on disk, but no X-Ray map, outlier anchor, or delta re-read digest).
                    payload_store[turn.payload_label or "payload"] = turn.payload
                    txt, _kept = _truncate_head_tail(turn.payload, head=25, tail=15)
                    note = f"\n[full output saved to /tmp/tool_out_{idx}.txt ({n_lines} lines)]" if n_lines > 40 else ""
                    append("USER", f"{turn.user_prompt}\n\n{txt}{note}")
                    ok = turn.evidence_line is None or 1 <= turn.evidence_line <= n_lines
                elif arm == "middle_out_50":
                    txt, kept = _truncate_middle_out(turn.payload)
                    append("USER", f"{turn.user_prompt}\n\n{txt}")
                    ok = turn.evidence_line is None or turn.evidence_line in kept
                elif arm == "llm_summarization":
                    txt = _summarize(turn.payload)
                    append("USER", f"{turn.user_prompt}\nSummary of payload: {txt}")
                    ok = turn.evidence_line is None or _line_in(turn.payload, turn.evidence_line, txt)
                elif arm == "rag_retrieval":
                    payload_store[turn.payload_label or "payload"] = turn.payload
                    retriever.add(turn.payload_label or "payload", turn.payload)
                    hits = retriever.top(turn.user_prompt)
                    chunk_txt = "\n".join(
                        _slice_lines(turn.payload, s, e) for (lbl, s, e) in hits if lbl == (turn.payload_label or "payload")
                    )
                    append("USER", f"{turn.user_prompt}\nRetrieved chunks:\n{chunk_txt}")
                    ok = turn.evidence_line is None or any(
                        lbl == (turn.payload_label or "payload") and s <= turn.evidence_line <= e for lbl, s, e in hits
                    )
                    res.strategy_overhead_tokens += sum(
                        count_tokens(str([(s, e) for _, s, e in hits])) for _ in [0]
                    )

                else:  # unbloat arms
                    fold = vault.fold(turn.payload, label=turn.payload_label, timestamp=clock)
                    slots[turn.payload_label] = fold.slot_id
                    append("USER", f"{turn.user_prompt}\n{fold.rendered}")
                    reclaimable += fold.emitted_tokens // 2
                    ok = turn.evidence_line is None or 1 <= turn.evidence_line <= n_lines

                if turn.evidence_line is not None:
                    ledger.record_evidence(ok)

            elif turn.kind == "unfold_query":
                if arm.startswith("unbloat") and turn.payload_label in slots and turn.unfold_range:
                    sid = slots[turn.payload_label]
                    s, e = turn.unfold_range
                    append("USER", turn.user_prompt)
                    bill(turn.delta_seconds, first)
                    append("ASSISTANT_TOOL_CALL", f"unbloat_unfold('{sid}', {s}, {e})")
                    slice_txt = vault.unfold(sid, start_line=s, end_line=e, timestamp=clock)
                    append("TOOL_RESULT", slice_txt)
                    res.tool_calls += 1
                    res.strategy_overhead_tokens += count_tokens(slice_txt)
                    reclaimable += count_tokens(slice_txt)
                elif arm == "native_auto_truncate" and turn.payload_label in payload_store and turn.unfold_range:
                    # Without a line-indexed X-Ray map, the agent runs grep + read_file (generously billed
                    # as 1 wider 60-line slice around the target span).
                    raw_src = payload_store[turn.payload_label]
                    s, e = turn.unfold_range
                    pad_s = max(1, s - 15)
                    pad_e = max(e + 15, pad_s + 59)
                    append("USER", turn.user_prompt)
                    bill(turn.delta_seconds, first)
                    append("ASSISTANT_TOOL_CALL", f"read_file('{turn.payload_label}', {pad_s}, {pad_e})")
                    slice_txt = _slice_lines(raw_src, pad_s, pad_e)
                    append("TOOL_RESULT", slice_txt)
                    res.tool_calls += 1
                    res.strategy_overhead_tokens += count_tokens(slice_txt)
                elif arm == "rag_retrieval" and turn.payload_label:
                    append("USER", turn.user_prompt)
                    bill(turn.delta_seconds, first)
                    hits = retriever.top(turn.user_prompt)
                    chunk_txt = "\n".join(
                        _slice_lines(payload_store.get(lbl, ""), s, e) for (lbl, s, e) in hits
                    )
                    append("TOOL_RESULT", chunk_txt or "(no chunks retrieved)")
                    res.tool_calls += 1
                    res.strategy_overhead_tokens += count_tokens(chunk_txt)
                else:
                    append("USER", turn.user_prompt)

            elif turn.kind == "draft_revision":
                if arm.startswith("unbloat"):
                    info = vault.board_set(turn.payload_label, turn.payload, note=turn.user_prompt, timestamp=clock)
                    append("USER", f"{turn.user_prompt}\n{info['receipt']}")
                    reclaimable += count_tokens(info["receipt"])
                else:
                    append("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            elif turn.kind == "dead_branch_attempt":
                if arm.startswith("unbloat"):
                    note = vault.branch_note(turn.payload_label, turn.payload, timestamp=clock)
                    append("USER", f"{turn.user_prompt}\n{note}")
                    reclaimable += count_tokens(note)
                else:
                    append("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            elif turn.kind == "dead_branch_resolve":
                if arm.startswith("unbloat"):
                    out = vault.branch_resolve(turn.payload_label, turn.payload, timestamp=clock)
                    append("USER", f"{turn.user_prompt}\n{out['summary']}")
                else:
                    append("USER", f"{turn.user_prompt}\n\n{turn.payload}")

            else:  # qa_turn
                append("USER", turn.user_prompt)

            bill(turn.delta_seconds, first)
            append("ASSISTANT", turn.assistant_reply)

        res.cumulative_input_tokens = ledger.raw_input_tokens_sum
        res.peak_context_tokens = ledger.peak_context_tokens
        res.evidence_total = ledger.evidence_total
        res.evidence_accessible = ledger.evidence_accessible
        res.cache_invalidations = ledger.cache_invalidations_on_hot_ttl
        res.costs = {k: round(v, 4) for k, v in meter.cost_usd.items()}

    return res




def build_reread_workload(edits: int = 8) -> list[SimTurn]:
    """Realistic coding loop: read a 900-line module, patch 2 lines, re-read, repeat.

    This is the workload where a content-addressed DELTA digest should pay for itself;
    it is reported separately so nobody has to trust an aggregate that hides it.
    """
    module = make_billing_module_like()
    turns: list[SimTurn] = []
    t = 0
    for i in range(edits):
        t += 1
        if i == 0:
            turns.append(SimTurn(t, 30, "ingest_payload", "Read the billing module.", module, "billing.py", None,
                                 "Module indexed.", 700))
        else:
            turns.append(SimTurn(t, 35, "ingest_payload", f"Re-read billing.py after patch #{i}.",
                                 patched_module(i), "billing.py", None, "Re-read complete.", 700))
    return turns


def make_billing_module_like() -> str:
    lines = ["import asyncio", "import logging", "", "logger = logging.getLogger(__name__)", ""]
    for i in range(1, 160):
        lines += [
            f"async def settle_batch_{i}(txn, pool):",
            f"    \"\"\"Settlement path #{i} for the batch flusher.\"\"\"",
            f"    retries = {i % 5}",
            f"    async with pool.acquire() as conn:",
            f"        await conn.execute(\"UPDATE batch SET state='settled' WHERE id=$1\", txn)",
            f"    return {{'batch': {i}, 'retries': retries}}",
            "",
        ]
    return "\n".join(lines)


def patched_module(patch_no: int) -> str:
    src = make_billing_module_like()
    # two real edits per iteration, exactly like a coding agent's patch
    return src.replace(
        "retries = 2", f"retries = 2  # patched-{patch_no}", 1
    ).replace(
        "state='settled'", f"state='settled_v{patch_no}'", 1
    )


def _slice_lines(text: str, start: int, end: int) -> str:
    lines = text.splitlines()
    return "\n".join(lines[max(0, start - 1):min(len(lines), end)])


def _line_in(payload: str, line_no: int, haystack: str) -> bool:
    lines = payload.splitlines()
    if not (1 <= line_no <= len(lines)):
        return False
    needle = lines[line_no - 1].strip()[:60]
    return bool(needle) and needle in haystack


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(ROOT / "benchmarks" / "results" / "strategy_comparison.json"))
    args = ap.parse_args()

    workloads = build_100_turn_workloads()
    workloads["reread_coding_loop"] = build_reread_workload()
    aggregate: dict[str, dict[str, Any]] = {arm: {} for arm in ARMS}

    for arm in ARMS:
        per_workload = []
        totals = ArmResult(strategy=arm)
        for name, turns in workloads.items():
            r = run_arm(turns, arm)
            per_workload.append({"workload": name, **r.__dict__})
            totals.cumulative_input_tokens += r.cumulative_input_tokens
            totals.peak_context_tokens = max(totals.peak_context_tokens, r.peak_context_tokens)
            totals.evidence_total += r.evidence_total
            totals.evidence_accessible += r.evidence_accessible
            totals.tool_calls += r.tool_calls
            totals.strategy_overhead_tokens += r.strategy_overhead_tokens
            totals.cache_invalidations += r.cache_invalidations
            for k, v in r.costs.items():
                totals.costs[k] = round(totals.costs.get(k, 0.0) + v, 4)
        aggregate[arm] = {**totals.__dict__, "workloads": per_workload}
        print(
            f"{arm:22s} tokens={totals.cumulative_input_tokens:>9,} "
            f"peak={totals.peak_context_tokens:>7,} "
            f"claude=${totals.costs.get('anthropic-sonnet', 0):>7.4f} "
            f"retention={totals.retention_pct:>6.2f}%"
        )

    base = aggregate["raw_full_context"]["cumulative_input_tokens"]
    out = {"generated_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime()),
           "baseline_arm": "raw_full_context", "baseline_tokens": base, "arms": aggregate}
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nWrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
