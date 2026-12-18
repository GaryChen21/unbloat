"""Study 2: Live Frontier Reasoning LLM (`glm-5.3`) A/B/C Multi-Turn Blind Evaluation.

Runs real OpenAI-compatible API calls with native tool-calling and server-reported token
telemetry (`usage.prompt_tokens`, `usage.completion_tokens`, `reasoning_tokens`) across
6 multi-turn engineering & forensic sessions (12 objective ground-truth questions per arm):

  Arm A: `raw_full_context`   — Standard full-payload multi-turn chat history
  Arm B: `hard_truncation_30` — Standard 30-line head/tail output cap
  Arm C: `context_origami`    — Lossless Origami Vault + Whiteboard + Branch + Live Tool-Calling
                                (`origami_unfold`, `origami_search`, `origami_board`)
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from benchmarks.datasets.workloads import (
    make_draft_revision,
    make_json_cluster_manifest,
    make_microservice_log,
    make_python_billing_module,
    make_rfc_spec_document,
)
from context_origami.vault import OrigamiVault

OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "origami_unfold",
            "description": "Retrieve exact 1-based verbatim lines from a folded Context Origami slot.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot_id": {"type": "string", "description": "Vault slot ID, e.g. 's_a1b2c3d4'."},
                    "start_line": {"type": "integer", "description": "1-based start line (inclusive)."},
                    "end_line": {"type": "integer", "description": "1-based end line (inclusive)."},
                },
                "required": ["slot_id", "start_line", "end_line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "origami_search",
            "description": "Search verbatim text inside a folded Context Origami slot by keyword or regex.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot_id": {"type": "string", "description": "Vault slot ID."},
                    "query": {"type": "string", "description": "Substring or regex to search for."},
                },
                "required": ["slot_id", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "origami_board_get",
            "description": "Read the single latest authoritative revision of a named Living Whiteboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Whiteboard name, e.g. 'cutover-runbook'."},
                },
                "required": ["name"],
            },
        },
    },
]


@dataclass
class EvalQuestion:
    prompt: str
    required_tokens: list[str]  # Every token (normalized without commas) must appear in final answer


@dataclass
class EvalSession:
    session_id: str
    title: str
    artifacts: list[tuple[str, str]]          # [(label, raw_content), ...]
    revisions: list[tuple[str, int, str]]     # [(board_name, ver, content), ...]
    dead_branches: list[tuple[str, list[str], str]]  # [(branch_name, [failed_attempts], verified_conclusion)]
    questions: list[EvalQuestion]


def build_eval_sessions() -> list[EvalSession]:
    log1 = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
    log2 = make_microservice_log(310, 212, "REDIS_CLUSTER_MOVED_9102", "tx_55102f", 3120, 275, 89)
    billing = make_python_billing_module()
    mesh = make_json_cluster_manifest(31)
    rfc = make_rfc_spec_document()

    return [
        EvalSession(
            session_id="S1_log_forensics",
            title="Production Database Deadlock & Pool Forensics",
            artifacts=[("worker_01.log", log1)],
            revisions=[],
            dead_branches=[],
            questions=[
                EvalQuestion(
                    prompt=(
                        "Inspect `worker_01.log`. What are the exact `DatabaseError` code, "
                        "offending transaction ID (`tx_...`), and `lock_wait_ms` value? "
                        "State all three exact values concisely."
                    ),
                    required_tokens=["PG_DEADLOCK_40P01", "tx_88419c", "4750"],
                ),
                EvalQuestion(
                    prompt=(
                        "Follow-up on `worker_01.log`: what exact `connection_pool_saturation` "
                        "percentage and `queue_depth` integer were logged by `pg-pool-monitor`?"
                    ),
                    required_tokens=["96", "31"],
                ),
            ],
        ),
        EvalSession(
            session_id="S2_code_bug_math",
            title="Billing Module Divisor Bug & Precision Invoice Trace",
            artifacts=[("billing.py", billing)],
            revisions=[],
            dead_branches=[],
            questions=[
                EvalQuestion(
                    prompt=(
                        "Inspect `compute_tiered_rebate` in `billing.py`. Identify the wrong integer "
                        "divisor used instead of `10000`, and compute the exact integer `rebate_cents` "
                        "that the CURRENT BUGGY function returns for `total_units=30000`, "
                        "`gross_subtotal_cents=200000`, `loyalty_years=3`."
                    ),
                    required_tokens=["1000", "186000"],
                ),
                EvalQuestion(
                    prompt=(
                        "Once that divisor in `compute_tiered_rebate` is fixed to `10000`, compute the "
                        "exact integer `grand_total_cents` returned by `finalize_invoice` in `billing.py` "
                        "for `[InvoiceLine(sku='ENT', units=30000, unit_price_cents=10, tax_exempt=False)]` "
                        "with `loyalty_years=3`."
                    ),
                    required_tokens=["294548"],
                ),
            ],
        ),
        EvalSession(
            session_id="S3_json_mesh_audit",
            title="45-Service Mesh JSON Security & Quota Audit",
            artifacts=[("mesh_config.json", mesh)],
            revisions=[],
            dead_branches=[],
            questions=[
                EvalQuestion(
                    prompt=(
                        "Audit `mesh_config.json`. Which exact service name (`svc_mesh_node_XX`) uses "
                        "`PLAINTEXT_LEGACY_OVERRIDE`, and what are its `port` and `timeout_ms`?"
                    ),
                    required_tokens=["svc_mesh_node_31", "9031", "42000"],
                ),
                EvalQuestion(
                    prompt=(
                        "In `mesh_config.json`, what is the exact numeric difference in `quota_rps` "
                        "between `svc_mesh_node_31` and a standard node such as `svc_mesh_node_01`?"
                    ),
                    required_tokens=["92500"],
                ),
            ],
        ),
        EvalSession(
            session_id="S4_rfc_quorum_spec",
            title="RFC-409 Cryptographic Quorum & Grace-Window Verification",
            artifacts=[("rfc_409.md", rfc)],
            revisions=[],
            dead_branches=[],
            questions=[
                EvalQuestion(
                    prompt=(
                        "According to Section 6 of `rfc_409.md`, what is the exact dual-signing overlap "
                        "window in seconds, and what is the k-of-n HSM quorum threshold (`X-of-Y`)?"
                    ),
                    required_tokens=["420", "4-of-7"],
                ),
                EvalQuestion(
                    prompt=(
                        "From Section 6 of `rfc_409.md`, compute the exact sum in milliseconds of the "
                        "emergency revocation propagation ceiling (6.2) plus the positive magnitude of "
                        "the maximum clock-drift tolerance (6.4)."
                    ),
                    required_tokens=["4600"],
                ),
            ],
        ),
        EvalSession(
            session_id="S5_revisions_and_branches",
            title="5-Version Runbook Whiteboard & Dead-End Branch Disambiguation",
            artifacts=[],
            revisions=[("cutover-runbook", v, make_draft_revision(v)) for v in (1, 2, 3, 4, 5)],
            dead_branches=[
                (
                    "db-timeout-tuning",
                    [
                        "Attempt 1 (REJECTED): Tried statement_timeout=250ms and lock_timeout=100ms; broke monthly rollup jobs (p95=610ms). " * 8,
                        "Attempt 2 (REJECTED): Tried statement_timeout=900ms and lock_timeout=400ms; still aborted batch reconciliation under load. " * 8,
                        "Attempt 3 (REJECTED): Tried disabling lock_timeout=0ms with statement_timeout=15000ms; allowed cascading pool pile-ups. " * 8,
                    ],
                    "Verified DB timeout config: lock_timeout=1800ms and statement_timeout=5000ms.",
                )
            ],
            questions=[
                EvalQuestion(
                    prompt=(
                        "What are the final authoritative `canary` traffic allocation percentage, "
                        "automatic `rollback` error budget threshold in bps, and mandatory stage `bake` "
                        "duration in minutes in the latest Revision v5 of `cutover-runbook`?"
                    ),
                    required_tokens=["12", "45", "35"],
                ),
                EvalQuestion(
                    prompt=(
                        "Ignoring rejected experiments, what exact `lock_timeout` (in ms) and "
                        "`statement_timeout` (in ms) were verified as the final database timeout config?"
                    ),
                    required_tokens=["1800", "5000"],
                ),
            ],
        ),
        EvalSession(
            session_id="S6_cross_artifact_synthesis",
            title="Cross-Artifact Redis Log + RFC SLA Synthesis",
            artifacts=[("worker_02.log", log2), ("rfc_409.md", rfc)],
            revisions=[],
            dead_branches=[],
            questions=[
                EvalQuestion(
                    prompt=(
                        "From `worker_02.log`, report the exact error code, transaction ID (`tx_...`), "
                        "and `lock_wait_ms` integer."
                    ),
                    required_tokens=["REDIS_CLUSTER_MOVED_9102", "tx_55102f", "3120"],
                ),
                EvalQuestion(
                    prompt=(
                        "By how many exact milliseconds does `worker_02.log`'s `lock_wait_ms` exceed "
                        "`rfc_409.md` Section 6.2's emergency revocation propagation ceiling?"
                    ),
                    required_tokens=["1270"],
                ),
            ],
        ),
    ]


def _truncate_30(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= 30:
        return text
    return (
        "\n".join(lines[:20])
        + f"\n... [TRUNCATED {len(lines) - 30} LINES] ...\n"
        + "\n".join(lines[-10:])
    )


def _normalize_for_match(text: str) -> str:
    # Strip commas inside numbers (e.g. "186,000" -> "186000") and lowercase for deterministic check
    no_num_commas = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    no_underscores_num = re.sub(r"(?<=\d)_(?=\d{3}\b)", "", no_num_commas)
    return no_underscores_num.lower()


def grade_answer(answer: str, required_tokens: list[str]) -> tuple[bool, list[str]]:
    norm = _normalize_for_match(answer)
    missing = [req for req in required_tokens if req.lower() not in norm]
    return (len(missing) == 0), missing


def call_llm(
    client: httpx.Client,
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": 4096,
    }
    if tools:
        payload["tools"] = tools

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=75.0,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"LLM API failed after 3 retries: {last_err}")


def run_single_session_arm(
    session: EvalSession,
    arm: str,
    url: str,
    api_key: str,
    model: str,
) -> dict[str, Any]:
    t_start = time.time()
    prompt_tokens_total = 0
    completion_tokens_total = 0
    reasoning_tokens_total = 0
    api_calls = 0
    tool_calls_made = 0

    with tempfile.TemporaryDirectory() as tmpdir, httpx.Client() as client:
        vault = OrigamiVault(root_dir=tmpdir, min_fold_tokens=80)
        messages: list[dict[str, Any]] = []

        if arm == "context_origami":
            sys_prompt = (
                "You are a precise senior systems engineer equipped with Context Origami lossless folding tools. "
                "Folded artifacts show a structural `[Lstart-Lend]` X-Ray map. NEVER guess hidden middle lines: "
                "always call `origami_unfold`, `origami_search`, or `origami_board_get` to inspect exact verbatim "
                "lines before computing or answering. State exact codes and integers clearly."
            )
        else:
            sys_prompt = (
                "You are a precise senior systems engineer. Answer strictly from the provided artifacts and "
                "conversation state. State exact codes and integers clearly."
            )
        messages.append({"role": "system", "content": sys_prompt})

        # Seed session context according to the arm's context representation
        for label, raw_content in session.artifacts:
            if arm == "raw_full_context":
                body = raw_content
            elif arm == "hard_truncation_30":
                body = _truncate_30(raw_content)
            else:
                body = vault.fold(raw_content, label=label).rendered
            messages.append({"role": "user", "content": f"Artifact `{label}`:\n{body}"})
            messages.append({"role": "assistant", "content": f"Loaded `{label}`."})

        for b_name, ver, content in session.revisions:
            if arm == "context_origami":
                info = vault.board_set(b_name, content, note=f"Update to v{ver}")
                messages.append({"role": "user", "content": f"Update `{b_name}` to v{ver}:\n{info['receipt']}"})
                messages.append({"role": "assistant", "content": f"Whiteboard `{b_name}` updated to v{ver}."})
            elif arm == "hard_truncation_30":
                messages.append({"role": "user", "content": f"Draft `{b_name}` v{ver}:\n{_truncate_30(content)}"})
                messages.append({"role": "assistant", "content": f"Recorded v{ver}."})
            else:
                messages.append({"role": "user", "content": f"Draft `{b_name}` v{ver}:\n{content}"})
                messages.append({"role": "assistant", "content": f"Recorded v{ver}."})

        for br_name, attempts, conclusion in session.dead_branches:
            if arm == "context_origami":
                vault.branch_start(br_name, goal="Investigation")
                for att in attempts:
                    vault.branch_note(br_name, att)
                res = vault.branch_resolve(br_name, conclusion)
                messages.append({"role": "user", "content": res["summary"]})
                messages.append({"role": "assistant", "content": "Verified branch resolution noted."})
            else:
                for idx_a, att in enumerate(attempts, start=1):
                    messages.append({"role": "user", "content": f"Experiment {idx_a} on `{br_name}`:\n{att}"})
                    messages.append({"role": "assistant", "content": f"Experiment {idx_a} rejected."})
                messages.append({"role": "user", "content": f"Final resolution for `{br_name}`: {conclusion}"})
                messages.append({"role": "assistant", "content": "Resolution recorded."})

        question_results: list[dict[str, Any]] = []

        for q_idx, q in enumerate(session.questions, start=1):
            messages.append({"role": "user", "content": q.prompt})
            active_tools = OPENAI_TOOLS if arm == "context_origami" else None

            # Allow up to 5 tool-call steps per question
            final_answer = ""
            for _step in range(6):
                js = call_llm(client, url, api_key, model, messages, tools=active_tools)
                api_calls += 1
                usage = js.get("usage") or {}
                prompt_tokens_total += int(usage.get("prompt_tokens", 0))
                completion_tokens_total += int(usage.get("completion_tokens", 0))
                c_details = usage.get("completion_tokens_details") or {}
                reasoning_tokens_total += int(c_details.get("reasoning_tokens", 0))

                msg = js["choices"][0]["message"]
                t_calls = msg.get("tool_calls") or []

                if not t_calls:
                    final_answer = msg.get("content") or ""
                    messages.append({"role": "assistant", "content": final_answer})
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": t_calls,
                    }
                )
                for tc in t_calls:
                    tool_calls_made += 1
                    fn_name = tc["function"]["name"]
                    raw_args = tc["function"].get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except Exception:
                        parsed_args = {}

                    try:
                        if fn_name == "origami_unfold":
                            tool_out = vault.unfold(
                                slot_id=str(parsed_args.get("slot_id", "")),
                                start_line=int(parsed_args.get("start_line", 1)),
                                end_line=int(parsed_args.get("end_line", 80)),
                            )
                        elif fn_name == "origami_search":
                            tool_out = vault.search(
                                slot_id=str(parsed_args.get("slot_id", "")),
                                query=str(parsed_args.get("query", "")),
                            )
                        elif fn_name == "origami_board_get":
                            tool_out = vault.board_get(str(parsed_args.get("name", "")))
                        else:
                            tool_out = f"Unknown tool {fn_name}"
                    except Exception as tool_exc:
                        tool_out = f"Tool error: {tool_exc}"

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": tool_out,
                        }
                    )

            passed, missing = grade_answer(final_answer, q.required_tokens)
            question_results.append(
                {
                    "question_index": q_idx,
                    "passed": passed,
                    "required_tokens": q.required_tokens,
                    "missing_tokens": missing,
                    "answer_excerpt": final_answer.strip()[:260],
                }
            )

    elapsed = round(time.time() - t_start, 2)
    correct = sum(1 for qr in question_results if qr["passed"])
    return {
        "session_id": session.session_id,
        "arm": arm,
        "questions_total": len(question_results),
        "questions_passed": correct,
        "accuracy_pct": round((correct / len(question_results)) * 100.0, 2),
        "server_prompt_tokens": prompt_tokens_total,
        "server_completion_tokens": completion_tokens_total,
        "server_reasoning_tokens": reasoning_tokens_total,
        "api_calls": api_calls,
        "tool_calls_made": tool_calls_made,
        "wall_time_seconds": elapsed,
        "questions": question_results,
    }


def resolve_live_endpoint() -> tuple[str, str, str]:
    if os.environ.get("SUMOPOD_API_KEY"):
        return ("https://ai.sumopod.com/v1/chat/completions", os.environ["SUMOPOD_API_KEY"], "glm-5.3")
    if os.environ.get("OPENAI_API_KEY"):
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        mdl = os.environ.get("OPENAI_MODEL", "gpt-4.1")
        return (f"{base}/chat/completions", os.environ["OPENAI_API_KEY"], mdl)
    if os.environ.get("HERMES_CUSTOM_API_TOKENFLOW_ID_3B97DC3E_API_KEY"):
        return (
            "https://api.tokenflow.id/v1/chat/completions",
            os.environ["HERMES_CUSTOM_API_TOKENFLOW_ID_3B97DC3E_API_KEY"],
            "glm-5.3",
        )
    raise RuntimeError("No live OpenAI-compatible API key found in environment.")


def main() -> int:
    url, api_key, model = resolve_live_endpoint()
    sessions = build_eval_sessions()
    arms = ["raw_full_context", "hard_truncation_30", "context_origami"]

    jobs = [(s, arm) for s in sessions for arm in arms]
    results: list[dict[str, Any]] = []

    print(f"Running Study 2 Live Reasoning LLM Eval on model={model} ({len(jobs)} multi-turn sessions)...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        fut_map = {
            pool.submit(run_single_session_arm, s, arm, url, api_key, model): (s.session_id, arm)
            for s, arm in jobs
        }
        for fut in concurrent.futures.as_completed(fut_map):
            sid, arm = fut_map[fut]
            res = fut.result()
            results.append(res)
            print(
                f"  [DONE] {sid:27s} | {arm:20s} "
                f"| acc={res['questions_passed']}/{res['questions_total']} "
                f"| prompt_tok={res['server_prompt_tokens']:6,d} "
                f"| reason_tok={res['server_reasoning_tokens']:5,d} "
                f"| tools={res['tool_calls_made']}"
            )

    results.sort(key=lambda r: (r["session_id"], arms.index(r["arm"])))

    arm_summary: dict[str, Any] = {}
    for arm in arms:
        sub = [r for r in results if r["arm"] == arm]
        q_tot = sum(r["questions_total"] for r in sub)
        q_pass = sum(r["questions_passed"] for r in sub)
        p_tok = sum(r["server_prompt_tokens"] for r in sub)
        c_tok = sum(r["server_completion_tokens"] for r in sub)
        r_tok = sum(r["server_reasoning_tokens"] for r in sub)
        t_calls = sum(r["tool_calls_made"] for r in sub)
        arm_summary[arm] = {
            "sessions": len(sub),
            "questions_total": q_tot,
            "questions_passed": q_pass,
            "accuracy_pct": round((q_pass / q_tot) * 100.0, 2),
            "total_server_prompt_tokens": p_tok,
            "total_server_completion_tokens": c_tok,
            "total_server_reasoning_tokens": r_tok,
            "total_tool_calls": t_calls,
        }

    raw_ptok = arm_summary["raw_full_context"]["total_server_prompt_tokens"]
    for arm, row in arm_summary.items():
        row["prompt_token_reduction_vs_raw_pct"] = round(
            (1.0 - row["total_server_prompt_tokens"] / raw_ptok) * 100.0, 2
        )

    report = {
        "study": "Study 2: Live Reasoning LLM Multi-Turn Blind Accuracy & Server-Reported Token Benchmark",
        "model": model,
        "sessions_per_arm": len(sessions),
        "questions_per_arm": sum(len(s.questions) for s in sessions),
        "aggregate_by_arm": arm_summary,
        "session_details": results,
    }

    out_dir = ROOT / "benchmarks" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "study2_live_llm_eval.json"
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("\n=== STUDY 2 LIVE LLM SUMMARY ===")
    for arm, row in arm_summary.items():
        print(
            f"{arm:20s} | accuracy={row['questions_passed']:2d}/{row['questions_total']:2d} ({row['accuracy_pct']:6.2f}%) "
            f"| server_prompt_tokens={row['total_server_prompt_tokens']:7,d} ({row['prompt_token_reduction_vs_raw_pct']:+6.2f}%) "
            f"| reasoning_tokens={row['total_server_reasoning_tokens']:6,d} "
            f"| tool_calls={row['total_tool_calls']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
