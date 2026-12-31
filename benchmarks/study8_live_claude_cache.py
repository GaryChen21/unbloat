#!/usr/bin/env python3
"""Study 8: live prompt-cache and token comparison on Claude via the local `agy` CLI.

Every number in the output JSON comes from the `usage` object that `agy` returns
for each real model turn. Nothing is estimated except the cost columns, which are
derived arithmetic over those real fields and are labeled as such.

Corpus and grader: the exact 5 payloads and 10 questions of Study 7
(`study7_ingress_headtohead.build_corpus`). A question counts as answered only
if the model's answer line contains the ground-truth needle verbatim
(case-sensitive substring), the same strict needle rule Study 7 uses.

Arms, each one clean multi-turn conversation (5 turns, one per payload), driven
through `agy --input-format stream-json --output-format stream-json` so all
turns share one conversation and the provider prompt cache can fire:

  raw      : the turn carries the raw payload plus its 2 questions.
  unbloat  : the turn carries `UnbloatVault.fold()` output plus the exact lines
             the Study 7 resolver retrieved with `unfold` / `search` for Q1 and
             Q2. Retrieval always runs for both questions (it never peeks at the
             needle to decide), which is the conservative choice for this arm.
             Earlier turns are never rewritten: the conversation is append-only.

What `agy` exposes: input_tokens, output_tokens, thinking_tokens,
cache_read_tokens, total_tokens. It does not expose a cache write count, so
`cache_creation_input_tokens` is recorded as null and cost is reported as a
lower bound (uncached input at 1.0x) and an upper bound (uncached input at the
1.25x cache write rate).

Observed semantics (verified on the first live run): in stream-json mode the
`usage` object of each result event is CUMULATIVE for the conversation
(`num_turns` counts up), and `input_tokens` EXCLUDES cache reads, as in the
Anthropic Messages API. Per-turn values are therefore the difference between
consecutive cumulative snapshots, and the per-turn prompt size is
input_tokens + cache_read_tokens. Check: for every turn N > 1 the prompt size
equals turn N-1 prompt plus the reply plus the new user message.

Note: `agy` is an agent runtime, so every turn also carries its own system
prompt and tool schema. That overhead is identical for both arms and is part
of the real billed input.

Usage:
  python benchmarks/study8_live_claude_cache.py [--model claude-sonnet-5-5-low]
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from study7_ingress_headtohead import _self_check, arm_unbloat_fold, build_corpus  # noqa: E402
from unbloat import __version__  # noqa: E402
from unbloat.tokenizer import count_tokens, tokenizer_backend  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

# Anthropic list prices for Sonnet class models, USD per million tokens.
PRICE_INPUT = 3.00
PRICE_OUTPUT = 15.00
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = 0.10

SYSTEM_RULES = (
    "Benchmark turn. Do NOT call any tools, do NOT read files, do NOT explain. "
    "Answer strictly from the text in this message and earlier messages. "
    "For each question reply with exactly one line `<id>: <answer>` where <answer> "
    "quotes the exact verbatim token or line fragment from the payload that answers it."
)


def build_turns() -> dict[str, Any]:
    corpus = build_corpus()
    _self_check(corpus)
    turns: dict[str, list[dict[str, Any]]] = {"raw": [], "unbloat": []}
    with tempfile.TemporaryDirectory() as tmp:
        vault = UnbloatVault(root_dir=tmp)
        for idx, case in enumerate(corpus, start=1):
            qs = [(f"P{idx}Q{j}", q) for j, q in enumerate(case.questions, start=1)]
            q_block = "\n".join(f"- {qid}: {q.ask}" for qid, q in qs)
            head = f"{SYSTEM_RULES}\n\nQuestions:\n{q_block}\n\n"

            raw_msg = f"{head}=== PAYLOAD {case.name} (raw) ===\n{case.text}"

            rendered, resolver = arm_unbloat_fold(case.text, case.name, vault)
            retrieved = []
            for qid, q in qs:
                extra = resolver(q.ask)
                if extra:
                    retrieved.append(f"--- retrieved for {qid} via unbloat unfold/search ---\n{extra}")
            unb_msg = f"{head}=== PAYLOAD {case.name} (unbloat fold) ===\n{rendered}"
            if retrieved:
                unb_msg += "\n\n" + "\n\n".join(retrieved)

            meta = [{"id": qid, "ask": q.ask, "needle": q.needle, "line": q.line} for qid, q in qs]
            turns["raw"].append({"case": case.name, "questions": meta, "message": raw_msg})
            turns["unbloat"].append({"case": case.name, "questions": meta, "message": unb_msg})
    return turns


def run_session(model: str, messages: list[str], timeout_s: int) -> dict[str, Any]:
    """Run all messages as sequential turns of ONE agy conversation."""
    stdin = "".join(
        json.dumps({"event": "user", "message": {"role": "user", "content": m}}) + "\n" for m in messages
    )
    events: list[tuple[float, dict[str, Any]]] = []
    noise: list[str] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty_cwd:
        started = time.time()
        proc = subprocess.Popen(
            ["agy", "--model", model, "--disable-slash-commands",
             "--input-format", "stream-json", "--output-format", "stream-json"],
            cwd=empty_cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        err_chunks: list[str] = []
        t_err = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
        t_err.start()
        proc.stdin.write(stdin)
        proc.stdin.close()
        timer = threading.Timer(timeout_s, proc.kill)
        timer.start()
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append((time.time(), json.loads(line)))
                except json.JSONDecodeError:
                    noise.append(line[:300])
            proc.wait()
        finally:
            timer.cancel()
            t_err.join(timeout=5)
            proc.stdout.close()
            proc.stderr.close()
    results = []
    prev_t = started
    conv_id = None
    for t, ev in events:
        if ev.get("event") == "init":
            conv_id = ev.get("conversation_id")
            prev_t = t
        if ev.get("event") == "result":
            r = ev.get("result") or {}
            results.append({"wall_ms": round((t - prev_t) * 1000), "result": r})
            prev_t = t
    return {
        "conversation_id": conv_id,
        "returncode": proc.returncode,
        "stderr": "".join(err_chunks)[:2000],
        "non_json_stdout": noise[:20],
        "event_types": sorted({str(ev.get("event")) for _, ev in events}),
        "results": results,
    }


def grade(text: str, questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            left, right = line.split(":", 1)
            by_id[left.strip().lstrip("-*\u2022 ").strip("`* ")] = right.strip()
    out = []
    for q in questions:
        ans = by_id.get(q["id"], "")
        out.append({"id": q["id"], "answer": ans, "needle": q["needle"], "correct": q["needle"] in ans})
    return out


USAGE_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens")


def per_turn_usage(results: list[dict[str, Any]]) -> list[dict[str, int]]:
    """Convert cumulative usage snapshots into per-turn deltas."""
    prev = {k: 0 for k in USAGE_KEYS}
    out = []
    for r in results:
        u = r.get("usage") or {}
        cur = {k: int(u.get(k) or 0) for k in USAGE_KEYS}
        out.append({k: cur[k] - prev[k] for k in USAGE_KEYS})
        prev = cur
    return out


def turn_metrics(r: dict[str, Any], d: dict[str, int], wall_ms: int) -> dict[str, Any]:
    inp = d["input_tokens"]
    cr = d["cache_read_tokens"]
    out = d["output_tokens"]
    think = d["thinking_tokens"]
    uncached = inp
    total_prompt = inp + cr
    out_cost = (out + think) * PRICE_OUTPUT / 1e6
    lo = (uncached * PRICE_INPUT + cr * PRICE_INPUT * CACHE_READ_MULT) / 1e6 + out_cost
    hi = (uncached * PRICE_INPUT * CACHE_WRITE_MULT + cr * PRICE_INPUT * CACHE_READ_MULT) / 1e6 + out_cost
    return {
        "status": r.get("status"),
        "num_turns": r.get("num_turns"),
        "input_tokens": inp,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": cr,
        "prompt_tokens_total": total_prompt,
        "output_tokens": out,
        "thinking_tokens": think,
        "uncached_input_tokens": uncached,
        "cache_hit_ratio": round(cr / total_prompt, 4) if total_prompt else 0.0,
        "latency_ms_wall": wall_ms,
        "latency_ms_reported": round(float(r.get("duration_seconds") or 0) * 1000),
        "cost_usd_lower_bound": round(lo, 6),
        "cost_usd_upper_bound": round(hi, 6),
        "cost_usd_no_cache_reference": round(total_prompt * PRICE_INPUT / 1e6 + out_cost, 6),
    }


def summarize(turns: list[dict[str, Any]]) -> dict[str, Any]:
    keys = ["input_tokens", "uncached_input_tokens", "cache_read_input_tokens", "prompt_tokens_total", "output_tokens",
            "thinking_tokens", "latency_ms_wall"]
    s: dict[str, Any] = {k: sum(t["metrics"][k] for t in turns) for k in keys}
    for k in ["cost_usd_lower_bound", "cost_usd_upper_bound", "cost_usd_no_cache_reference"]:
        s[k] = round(sum(t["metrics"][k] for t in turns), 6)
    s["cache_hit_ratio"] = (round(s["cache_read_input_tokens"] / s["prompt_tokens_total"], 4)
                            if s["prompt_tokens_total"] else 0.0)
    s["answered"] = sum(g["correct"] for t in turns for g in t["grades"])
    s["questions"] = sum(len(t["grades"]) for t in turns)
    s["turns_ok"] = sum(1 for t in turns if t["metrics"]["status"] == "SUCCESS")
    s["payload_message_tokens_local"] = sum(t["message_tokens_local"] for t in turns)
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="claude-sonnet-5-5-low")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--json", default=str(ROOT / "benchmarks/results/study8_live_claude_cache.json"))
    ap.add_argument("--rescore", action="store_true",
                    help="Recompute metrics from raw_result usage already saved in --json (no model calls).")
    args = ap.parse_args()

    built = build_turns()
    saved = json.loads(Path(args.json).read_text(encoding="utf-8")) if args.rescore else None
    report: dict[str, Any] = {
        "study": "study8_live_claude_cache",
        "unbloat_version": __version__,
        "runner": "agy --input-format stream-json --output-format stream-json",
        "model_requested": args.model,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "local_tokenizer": tokenizer_backend(),
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pricing_usd_per_mtok": {"input": PRICE_INPUT, "output": PRICE_OUTPUT,
                                 "cache_write_mult": CACHE_WRITE_MULT, "cache_read_mult": CACHE_READ_MULT},
        "notes": [
            "All token counts come from agy usage objects of real model turns.",
            "agy usage is cumulative per conversation; per-turn metrics are deltas between snapshots.",
            "input_tokens excludes cache reads; prompt_tokens_total = input_tokens + cache_read_tokens.",
            "agy does not expose cache write tokens; cache_creation_input_tokens is null.",
            "Cost lower bound bills uncached input at 1.0x, upper bound at 1.25x (cache write).",
            "Thinking tokens are billed at the output rate.",
            "Arms ran sequentially (raw first). Both share the agy agent system prompt.",
        ],
        "arms": {},
    }

    for arm in ("raw", "unbloat"):
        specs = built[arm]
        print(f"[study8] arm={arm} turns={len(specs)} ...", flush=True)
        if saved:
            old = saved["arms"][arm]
            sess = {k: old[k] for k in ("conversation_id", "returncode", "stderr", "non_json_stdout", "event_types")}
            sess["results"] = [{"result": t["raw_result"], "wall_ms": t["metrics"]["latency_ms_wall"]}
                               for t in old["turns"]]
            report["started_utc"] = saved.get("started_utc")
            report["rescored_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        else:
            sess = run_session(args.model, [s["message"] for s in specs], args.timeout)
        deltas = per_turn_usage([rr["result"] for rr in sess["results"]])
        turns_out = []
        for i, spec in enumerate(specs):
            if i < len(sess["results"]):
                rr = sess["results"][i]
                r, wall = rr["result"], rr["wall_ms"]
            else:
                r, wall = {"status": "MISSING"}, 0
            text = str(r.get("response") or "")
            turns_out.append({
                "turn": i + 1,
                "case": spec["case"],
                "model": args.model,
                "message_tokens_local": count_tokens(spec["message"]),
                "response": text,
                "raw_result": r,
                "metrics": turn_metrics(r, deltas[i] if i < len(deltas) else {k: 0 for k in USAGE_KEYS}, wall),
                "grades": grade(text, spec["questions"]),
            })
        report["arms"][arm] = {
            "conversation_id": sess["conversation_id"],
            "returncode": sess["returncode"],
            "stderr": sess["stderr"],
            "non_json_stdout": sess["non_json_stdout"],
            "event_types": sess["event_types"],
            "turns": turns_out,
            "summary": summarize(turns_out),
        }
        sm = report["arms"][arm]["summary"]
        print(f"[study8] arm={arm} ok={sm['turns_ok']}/{len(specs)} answered={sm['answered']}/{sm['questions']} "
              f"input={sm['input_tokens']} cache_read={sm['cache_read_input_tokens']}", flush=True)

    a, b = report["arms"]["raw"]["summary"], report["arms"]["unbloat"]["summary"]

    def delta(k: str) -> dict[str, Any]:
        return {"raw": a[k], "unbloat": b[k], "delta": round(b[k] - a[k], 6),
                "delta_pct": round(100.0 * (b[k] - a[k]) / a[k], 1) if a[k] else None}

    report["comparison"] = {k: delta(k) for k in [
        "input_tokens", "cache_read_input_tokens", "prompt_tokens_total", "output_tokens",
        "thinking_tokens", "payload_message_tokens_local", "cost_usd_lower_bound",
        "cost_usd_upper_bound", "latency_ms_wall"]}
    report["comparison"]["cache_hit_ratio"] = {"raw": a["cache_hit_ratio"], "unbloat": b["cache_hit_ratio"]}
    report["comparison"]["accuracy"] = {"raw": f"{a['answered']}/{a['questions']}",
                                        "unbloat": f"{b['answered']}/{b['questions']}"}
    report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\nStudy 8 live comparison (real agy usage, model=%s)" % args.model)
    for k, v in report["comparison"].items():
        print(f"  {k:30s} raw={v['raw']}  unbloat={v['unbloat']}"
              + (f"  delta={v['delta']} ({v['delta_pct']}%)" if "delta" in v else ""))
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
