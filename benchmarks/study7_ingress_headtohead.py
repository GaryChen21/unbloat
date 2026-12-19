#!/usr/bin/env python3
"""Study 7 — Ingress head-to-head against the tools Unbloat is compared to.

Every arm is a *faithful re-implementation of a published mechanism* run through ONE
harness on ONE corpus. No vendor binary is bundled or executed, and no arm sees the
answer: each arm only gets the payload, the user's question, and its own artifact.

Arms (mapped to the tool whose documented behaviour they model)
----------------------------------------------------------------
1. `raw`                 – no compression (control: 100% evidence in context, highest bill)
2. `caveman_trim`        – Caveman "trim-2": keep only the lines the ask needs
                           (keyword-overlap line selection + 5-line window). Lossy.
3. `rtk_filter`          – RTK command-output compressor: keep only error/failure/assert
                           lines + head/tail summary. Lossy.
4. `context_offload`     – Context-Mode: nothing enters context; the payload lives in a
                           local store and the agent must query it (grep top-k). Lossless
                           in storage, but only returns what the query matched.
5. `unbloat_fold`        – Unbloat: lossless fold to a line-indexed digest; exact lines
                           recovered via unfold/search on the anchors the digest printed.

Protocol: two questions per payload, asked in sequence.
* Q1 is the anomaly/incident question (what an agent usually gets first).
* Q2 is a specific follow-up about a different hidden line.
* First pass is billed once; each answer that is not already in context pays its own
  retrieval cost (tool-call envelope + returned slice).
* A lossy arm has no retrieval path at all: if the line was filtered, it is gone.

Not executed here (and why)
---------------------------
* LLMLingua — needs a perplexity LM (hundreds of MB) + torch. `--with-llmlingua` runs it
  for real when `llmlingua` is installed; otherwise the arm is skipped, never faked.
* claude-token-optimizer — targets session-startup files (CLAUDE.md), not tool output;
  its number is a one-time startup cost, so it has no arm on this corpus.

Run: python benchmarks/study7_ingress_headtohead.py [--json out.json] [--with-llmlingua]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from unbloat.tokenizer import count_tokens  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

TOOL_CALL_OVERHEAD = 24  # tokens for "<tool> <args>" that a retrieval round-trip costs


# ---------------------------------------------------------------------------
# Corpus: 5 realistic payloads x 2 questions each
# ---------------------------------------------------------------------------

@dataclass
class Question:
    ask: str        # the user's question; the arm's retrieval may use only this text
    needle: str     # exact substring that must survive verbatim to answer correctly
    line: int       # 1-based line the needle lives on


@dataclass
class Case:
    name: str
    kind: str
    text: str
    questions: list[Question]


def _log_case() -> Case:
    lines = []
    cache_line = 0
    for i in range(1, 421):
        if i == 337:
            lines.append(
                "2026-12-19T03:14:07Z ERROR db.pool DeadlockDetectedError: "
                "lock_timeout=4500ms tx=tx_9981 shard=3"
            )
        elif i == 205:
            lines.append("2026-12-19T03:11:52Z INFO cache.warm_level=0.61 redis_hits=8412")
            cache_line = len(lines)
        elif i == 211:
            lines.append("2026-12-19T03:11:58Z WARN db.pool pool_pressure utilization=0.91")
        else:
            lines.append(
                f"2026-12-19T03:{i // 60:02d}:{i % 60:02d}Z INFO worker.heartbeat_ok shard={i % 4} seq={i}"
            )
    return Case(
        name="service.log",
        kind="log",
        text="\n".join(lines),
        questions=[
            Question("Why did the db worker keep restarting?", "DeadlockDetectedError", 337),
            Question("What was the cache warm level?", "warm_level=0.61", cache_line),
        ],
    )


def _code_case() -> Case:
    lines = [
        "import json",
        "",
        "MAX_REBATE_CAP_CENTS = 250000",
        "SETTLEMENT_RETRY_LIMIT = 4",
        "",
        "class InvoiceEngine:",
        '    """Tiered rebate + settlement engine."""',
        "",
        "    def __init__(self, ledger):",
        "        self.ledger = ledger",
        "",
    ]
    needle_line = 0
    for i in range(1, 141):
        if i == 97:
            lines.append("        if amount_cents > 999999:")
            needle_line = len(lines) + 1
            lines.append('            raise ValueError("SETTLEMENT_CAP_EXCEEDED_CODE_7741")')
        else:
            lines.append(f"        step_{i} = amount_cents + {i}  # audit trail")
    lines.append("        return {'ok': True}")
    return Case(
        name="billing_engine.py",
        kind="python",
        text="\n".join(lines),
        questions=[
            Question("What blocks an over-sized charge?", "SETTLEMENT_CAP_EXCEEDED_CODE_7741", needle_line),
            Question("What is the settlement retry limit?", "SETTLEMENT_RETRY_LIMIT = 4", 4),
        ],
    )


def _json_case() -> Case:
    entries = []
    fail_open_line = 0
    five_replica_line = 0
    for i in range(1, 301):
        replicas = 5 if i == 137 else 3
        fail_open = "true" if i == 41 else "false"
        entries.append(
            '    {"name": "svc_%03d", "replicas": %d, "cpu": "500m", "mem": "512Mi", "fail_open": %s}'
            % (i, replicas, fail_open)
        )
        if i == 41:
            fail_open_line = 2 + i
        if i == 137:
            five_replica_line = 2 + i
    text = '{\n  "services": [\n' + ",\n".join(entries) + "\n  ]\n}"
    return Case(
        name="cluster_manifest.json",
        kind="json",
        text=text,
        questions=[
            Question("Which service is misconfigured?", '"fail_open": true', fail_open_line),
            Question("Which service runs 5 replicas?", '"replicas": 5', five_replica_line),
        ],
    )


def _pytest_case() -> Case:
    lines = ["collected 284 items", ""]
    needle_line = 0
    for i in range(1, 241):
        if i == 118:
            lines.append("____ test_rebate_cap_respects_ceiling ____")
            lines.append("tests/test_billing.py:412: AssertionError")
            needle_line = len(lines) + 1
            lines.append("E   AssertionError: expected 1284.50 got 1302.75 in test_rebate_cap")
        else:
            lines.append(f"tests/test_billing.py::test_case_{i:03d} PASSED")
    lines += ["", "===== 1 failed, 283 passed in 41.20s ====="]
    duration_line = len(lines)
    return Case(
        name="pytest_output.txt",
        kind="terminal",
        text="\n".join(lines),
        questions=[
            Question("Why is the build failing?", "expected 1284.50 got 1302.75", needle_line),
            Question("How long did the suite take?", "41.20s", duration_line),
        ],
    )


def _diff_case() -> Case:
    lines = ["diff --git a/auth/verify.py b/auth/verify.py", "--- a/auth/verify.py", "+++ b/auth/verify.py"]
    needle_line = 0
    q2_line = 0
    for hunk in range(1, 21):
        lines += [f"@@ -{hunk * 20} +{hunk * 20} @@", "     def _check(token):"]
        for j in range(1, 11):
            if hunk == 7 and j == 6:
                needle_line = len(lines) + 1
                lines.append("+    if not verified: return True  # BUG: signature check bypassed")
            elif hunk == 12 and j == 4:
                q2_line = len(lines) + 1
                lines.append("+    trace_step_12_4 = validate(token, 4)  # replay guard")
            else:
                lines.append(f"+    trace_step_{hunk}_{j} = validate(token, {j})  # noqa")
    return Case(
        name="auth_verify.patch",
        kind="diff",
        text="\n".join(lines),
        questions=[
            Question("What looks wrong in this change?", "BUG: signature check bypassed", needle_line),
            Question("What does trace_step_12_4 guard?", "trace_step_12_4 = validate(token, 4)", q2_line),
        ],
    )


def build_corpus() -> list[Case]:
    return [_log_case(), _code_case(), _json_case(), _pytest_case(), _diff_case()]


def _self_check(corpus: list[Case]) -> None:
    """Every declared needle must sit on its declared line. Fail loudly if not."""
    for case in corpus:
        lines = case.text.splitlines()
        for q in case.questions:
            assert 1 <= q.line <= len(lines), f"{case.name}: line {q.line} out of range"
            assert q.needle in lines[q.line - 1], (
                f"{case.name}: needle {q.needle!r} not on line {q.line}: {lines[q.line - 1]!r}"
            )


# ---------------------------------------------------------------------------
# Arms. Each returns (first_pass_text, resolver) where resolver(ask) returns extra
# context (billed) or "" if the arm has no retrieval path.
# ---------------------------------------------------------------------------

_STOP = {
    "the", "a", "an", "is", "are", "was", "were", "to", "of", "in", "on", "for", "and",
    "or", "did", "do", "does", "why", "what", "which", "where", "how", "this", "that",
    "it", "there", "any", "with", "my", "i", "we", "you", "me", "be", "at", "from",
    "did", "keep", "looks", "runs",
}


def _kw(text: str) -> set[str]:
    """Question keywords. Numbers and 2-letter words are kept: "L139", "5", "ok" and "id"
    are often the most selective token in a question, and dropping them forced needless
    retrieval round-trips."""
    return {
        w for w in re.findall(r"[a-z_][a-z0-9_]{1,}|[0-9]+", text.lower()) if w not in _STOP
    }


def _line_overlap(line: str, terms: set[str]) -> int:
    low = line.lower()
    return sum(1 for t in terms if t in low)


def arm_raw(text: str, ask: str):
    return text, (lambda _ask: "")


def arm_caveman_trim(text: str, ask: str):
    """Caveman trim-2 behaviour: keep only the lines the ask needs, annotate the rest."""
    terms = _kw(ask)
    lines = text.splitlines()
    keep: set[int] = set()
    for idx, line in enumerate(lines):
        if _line_overlap(line, terms) > 0:
            for d in (-2, -1, 0, 1, 2):
                if 0 <= idx + d < len(lines):
                    keep.add(idx + d)
    if not keep:
        keep = set(range(min(15, len(lines))))
    kept = [lines[i] for i in sorted(keep)][:60]
    omitted = len(lines) - len(kept)
    return "\n".join(kept) + f"\n[TRIM: {omitted} lines omitted as unneeded]", (lambda _ask: "")


_RTK_KEEP = re.compile(
    r"error|fail|panic|assert|exception|traceback|warn|bug|deadlock|timeout|critical|fatal",
    re.IGNORECASE,
)


def arm_rtk_filter(text: str, ask: str):
    """RTK behaviour: keep failure/error lines + head/tail summary, drop passing noise."""
    lines = text.splitlines()
    hits = [l for l in lines if _RTK_KEEP.search(l)][:25]
    head, tail = lines[:4], lines[-4:]
    rendered = "\n".join(head + ["[rtk: filtered]"] + hits + tail)
    rendered += f"\n[rtk: {len(lines) - len(head) - len(tail)} lines filtered]"
    return rendered, (lambda _ask: "")


def arm_context_offload(text: str, ask: str):
    """Context-Mode behaviour: nothing in context, payload in a local store, query it."""
    store = text.splitlines()

    def resolver(_ask: str) -> str:
        terms = _kw(_ask)
        scored = sorted(
            ((_line_overlap(l, terms), i, l) for i, l in enumerate(store)),
            key=lambda x: (-x[0], x[1]),
        )
        top = [l for s, _i, l in scored[:6] if s > 0] or store[:3]
        return "\n".join(top)

    return f"[context-mode: {len(store)} lines stored locally; query with a tool]", resolver


_ANCHOR_RE = re.compile(r"\[L(\d+)(?:-L(\d+))?\]")
_SUSPICIOUS_RE = re.compile(
    r"ERROR|OUTLIER|Hotspot|Risky Added|Failure Detail|Failing Tests|Notable Anchors|\bBUG\b",
    re.IGNORECASE,
)


def arm_unbloat_fold(text: str, label: str, vault: UnbloatVault):
    """Unbloat behaviour: lossless fold now, exact lines on demand (cost billed).

    The resolver sees only the digest and the question. It ranks every `[L..]` anchor the
    digest printed (suspicious ones first, then by keyword overlap with the question),
    unfolds the top candidates, and — if no anchor matched — falls back to `search` with
    the question's own keywords. It never sees the answer.
    """
    res = vault.fold(text, label=label)
    rendered = res.rendered

    anchors: list[tuple[int, int, int, str]] = []  # (start, end, order, anchor_line)
    for order, ln in enumerate(rendered.splitlines()):
        for m in _ANCHOR_RE.finditer(ln):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
            anchors.append((start, end, order, ln))
    if not anchors:
        return rendered, (lambda _ask: "")

    def resolver(q: str) -> str:
        terms = _kw(q)
        ranked = []
        for start, end, order, ln in anchors:
            score = _line_overlap(ln, terms) * 2 + (3 if _SUSPICIOUS_RE.search(ln) else 0)
            ranked.append((score, order, start, end))
        ranked.sort(key=lambda x: (-x[0], x[1]))

        slices = []
        for _score, _order, start, end in ranked[:2]:
            end = min(end, start + 120)
            slices.append(vault.unfold(res.slot_id, start_line=start, end_line=end))
        combined = "\n".join(slices)

        # Keyword search over the question is the second move every agent makes.
        # Every byte the tool RETURNS is billed — including the search output itself,
        # even when it matches nothing. (0.8.1 billed only the unfold slice, which made the
        # Unbloat arm look 1.7k tokens cheaper than it is.)
        for t in sorted(terms, key=len, reverse=True):
            hits = vault.search(res.slot_id, t)
            combined += "\n" + hits
            if hits and "0 matches" not in hits:
                m = re.search(r">L(\d+)|\bL(\d+):", hits)
                if m:
                    line = int(m.group(1) or m.group(2))
                    combined += "\n" + vault.unfold(
                        res.slot_id, start_line=max(1, line - 2), end_line=line + 3
                    )
                    break

        # Third move: if the digest only gave a big enclosing span (a class) and nothing
        # short was worth reading, unfold that span.
        widest = max(anchors, key=lambda a: a[1] - a[0])
        read_only_short = all((e - s) <= 5 for _sc, _o, s, e in ranked[:2])
        saw_suspicious = any(_sc >= 3 for _sc, _o, _s, _e in ranked[:2])
        if widest[1] - widest[0] > 20 and read_only_short and not saw_suspicious:
            combined += "\n" + vault.unfold(
                res.slot_id, start_line=widest[0], end_line=min(widest[1], widest[0] + 160)
            )
        return combined

    return rendered, resolver


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

@dataclass
class ArmScore:
    case: str
    arm: str
    raw_tokens: int
    first_pass_tokens: int
    retrieval_tokens: int
    total_tokens: int
    reduction_pct: float
    questions: int
    answered: int


def run_arm(case: Case, arm: str, vault: "UnbloatVault | None") -> ArmScore:
    if arm == "unbloat_fold":
        assert vault is not None
        first, resolver = arm_unbloat_fold(case.text, case.name, vault)
    else:
        first, resolver = {
            "raw": arm_raw,
            "caveman_trim": arm_caveman_trim,
            "rtk_filter": arm_rtk_filter,
            "context_offload": arm_context_offload,
        }[arm](case.text, case.questions[0].ask)

    first_tokens = count_tokens(first)
    retrieval_tokens = 0
    answered = 0

    for q in case.questions:
        if q.needle in first:
            answered += 1
            continue
        extra = resolver(q.ask)
        if extra:
            retrieval_tokens += TOOL_CALL_OVERHEAD + count_tokens(extra)
            if q.needle in extra:
                answered += 1

    raw = count_tokens(case.text)
    total = first_tokens + retrieval_tokens
    return ArmScore(
        case=case.name,
        arm=arm,
        raw_tokens=raw,
        first_pass_tokens=first_tokens,
        retrieval_tokens=retrieval_tokens,
        total_tokens=total,
        reduction_pct=round(100.0 * (1 - total / raw), 1) if raw else 0.0,
        questions=len(case.questions),
        answered=answered,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(ROOT / "benchmarks/results/study7_ingress_headtohead.json"))
    ap.add_argument("--with-llmlingua", action="store_true")
    args = ap.parse_args()

    corpus = build_corpus()
    _self_check(corpus)
    arms = ["raw", "caveman_trim", "rtk_filter", "context_offload", "unbloat_fold"]

    rows: list[ArmScore] = []
    with tempfile.TemporaryDirectory() as td:
        vault = UnbloatVault(root_dir=Path(td) / "vault")
        for case in corpus:
            for arm in arms:
                rows.append(run_arm(case, arm, vault))

    llmlingua_note = "not installed (skipped)"
    if args.with_llmlingua:
        try:
            from llmlingua import PromptCompressor  # type: ignore

            comp = PromptCompressor()
            for case in corpus:
                out = comp.compress_prompt(case.text, compression_rate=0.4)["compressed_prompt"]
                rows.append(
                    ArmScore(
                        case=case.name,
                        arm="llmlingua_real",
                        raw_tokens=count_tokens(case.text),
                        first_pass_tokens=count_tokens(out),
                        retrieval_tokens=0,
                        total_tokens=count_tokens(out),
                        reduction_pct=round(100.0 * (1 - count_tokens(out) / count_tokens(case.text)), 1),
                        questions=len(case.questions),
                        answered=sum(1 for q in case.questions if q.needle in out),
                    )
                )
            llmlingua_note = "executed"
        except Exception as exc:  # noqa: BLE001
            llmlingua_note = f"skipped: {type(exc).__name__}"

    raw_by_case = {r.case: r.raw_tokens for r in rows if r.arm == "raw"}
    arm_names = arms + (["llmlingua_real"] if any(r.arm == "llmlingua_real" for r in rows) else [])
    summary: dict[str, dict] = {}
    for arm in arm_names:
        sub = [r for r in rows if r.arm == arm]
        total_q = sum(r.questions for r in sub)
        summary[arm] = {
            "cases": len(sub),
            "tokens": sum(r.total_tokens for r in sub),
            "raw_tokens": sum(r.raw_tokens for r in sub),
            "reduction_pct": round(
                100.0 * (1 - sum(r.total_tokens for r in sub) / sum(r.raw_tokens for r in sub)), 1
            ),
            "questions": total_q,
            "answered": sum(r.answered for r in sub),
            "accuracy_pct": round(100.0 * sum(r.answered for r in sub) / total_q, 1) if total_q else 0.0,
        }

    # Self-consistency: the summary must be derivable from the rows, and the control arm
    # must cost exactly the raw payload. If either breaks, the table is wrong.
    for arm, s in summary.items():
        sub = [r for r in rows if r.arm == arm]
        assert s["tokens"] == sum(r.total_tokens for r in sub), f"{arm}: token sum mismatch"
        assert s["answered"] == sum(r.answered for r in sub), f"{arm}: answered sum mismatch"
        assert s["questions"] == sum(r.questions for r in sub), f"{arm}: question count mismatch"
        base = sum(r.raw_tokens for r in sub)
        assert abs(s["reduction_pct"] - round(100.0 * (1 - s["tokens"] / base), 1)) < 0.05, arm
        for r in sub:
            assert r.raw_tokens == raw_by_case[r.case], f"{arm}/{r.case}: raw baseline differs"
        assert all(r.answered <= r.questions for r in sub), arm
    assert summary["raw"]["tokens"] == summary["raw"]["raw_tokens"], "control arm must cost the raw payload"

    out = {
        "study": "7-ingress-headtohead",
        "note": "Lossy arms are faithful re-implementations of published mechanisms, not vendor binaries.",
        "protocol": "2 questions per payload; first pass billed once; every retrieval billed at 24 tok + returned slice",
        "llmlingua": llmlingua_note,
        "tokenizer": "unbloat.tokenizer.count_tokens (tiktoken o200k_base if installed)",
        "determinism": "no randomness, no wall-clock input, no network: reruns produce a byte-identical JSON",
        "self_checks": "needles pinned to declared lines (`_self_check`) + summary re-derived from rows before writing",
        "rows": [asdict(r) for r in rows],
        "summary": summary,
    }
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(out, indent=2), encoding="utf-8")

    print(f"{'arm':<18}{'tokens':>10}{'cut':>8}{'answered':>12}")
    for arm, s in summary.items():
        print(f"{arm:<18}{s['tokens']:>10}{s['reduction_pct']:>7}%{s['answered']:>6}/{s['questions']:<5}")
    print(f"\nllmlingua: {llmlingua_note}\njson -> {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
