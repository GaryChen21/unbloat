#!/usr/bin/env python3
"""Multi-model, multi-payload live parity check for Unbloat.

For every (model, payload, question) it compares three arms:

  raw      – whole payload in the prompt
  trunc30  – head 20 + tail 10 lines
  unbloat  – folded digest, plus ONE unfold round-trip when the model asks for exact lines
             (both calls billed, so the arm pays for its own tool use)

Ground truth is extracted mechanically from the payload. Nothing is hard-coded per model.

Usage:
  LIVE_BASE_URL=https://api.tokenflow.id/v1 LIVE_API_KEY=... \
  python benchmarks/live_multi_model.py --models glm-5.3,claude-sonnet-5 --payloads log,code,json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from unbloat.tokenizer import count_tokens  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

from datasets.workloads import (  # noqa: E402
    make_json_cluster_manifest,
    make_microservice_log,
    make_python_billing_module,
)


@dataclass
class Task:
    name: str
    question: str
    needle: str
    line_no: int | None = None


def _post(url: str, key: str, model: str, messages: list[dict], max_tokens: int = 3000) -> dict:
    payload_dict: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "unbloat-parity/0.3 (+https://github.com/GaryChen21/unbloat)",
    }
    last_exc: Exception | None = None
    for attempt in range(4):
        req = urllib.request.Request(
            url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload_dict).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=240) as fh:
                return json.loads(fh.read().decode())
        except urllib.error.HTTPError as exc:
            body_txt = exc.read().decode("utf-8", errors="ignore")[:300]
            last_exc = RuntimeError(f"HTTP {exc.code}: {body_txt}")
            if exc.code in (400, 422) and "temperature" in body_txt.lower() and "temperature" in payload_dict:
                # Some reasoning models reject temperature=0 (e.g. "only 1 is allowed").
                payload_dict.pop("temperature", None)
                continue
            lower_body = body_txt.lower()
            if "budget" in lower_body or "quota" in lower_body or "model_disabled" in lower_body:
                raise last_exc from exc
            if exc.code in (422, 429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 * (2 ** attempt))
                continue
            raise last_exc from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(2 * (2 ** attempt))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _lineno(lines: list[str], predicate) -> int:
    for i, ln in enumerate(lines, start=1):
        if predicate(ln):
            return i
    return 1


def build_payload(kind: str) -> tuple[str, str, list[Task]]:
    if kind == "log":
        payload = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
        lines = payload.splitlines()
        tasks = [
            Task("log.deadlock_code", "Which exact PostgreSQL error code appears, and on which line? Answer strictly as <code>@L<number>.", "40P01",
                 _lineno(lines, lambda l: "40P01" in l)),
            Task("log.txn_id", "Which transaction id is implicated, and on which line? Answer strictly as <transaction_id>@L<number>.", "tx_88419c",
                 _lineno(lines, lambda l: "tx_88419c" in l)),
            Task("log.saturation", "What connection-pool saturation percentage is reported, and on which line? Answer strictly as NN%@L<number>.", "96%",
                 _lineno(lines, lambda l: "96%" in l and "saturat" in l.lower())),
        ]
        return "log", payload, tasks

    if kind == "code":
        payload = make_python_billing_module()
        lines = payload.splitlines()
        tasks = [
            Task("code.cap", "Which constant caps the rebate and what is its exact integer value? Answer strictly as NAME=VALUE@L<number>.", "MAX_REBATE_CAP_CENTS=250000",
                 _lineno(lines, lambda l: "MAX_REBATE_CAP_CENTS" in l and "=" in l)),
            Task("code.divisor", "In compute_tiered_rebate, what integer divisor is applied to gross_subtotal_cents * effective_bps? Answer strictly as DIVISOR=<n>@L<number>.", "DIVISOR=1000",
                 _lineno(lines, lambda l: "cls" not in l and ("// 1000" in l or "/ 1000" in l))),
            Task("code.floor", "What is the enterprise floor unit count? Answer strictly as FLOOR=<n>.", "FLOOR=10000", None),
        ]
        return "code", payload, tasks

    payload = make_json_cluster_manifest(31)
    lines = payload.splitlines()
    tasks = [
        Task("json.anomalous_service", "Which service node is misconfigured with fail_open=true? Answer strictly as SERVICE=svc_mesh_node_<nn>@L<line>.", "SERVICE=svc_mesh_node_31",
             _lineno(lines, lambda l: '"svc_mesh_node_31"' in l)),
        Task("json.retries", "What max_retries value does that anomalous service declare? Answer strictly as RETRIES=<n>.", "RETRIES=19", None),
        Task("json.tls", "What tls_policy string does that anomalous service declare? Answer strictly as POLICY=<STRING>.", "POLICY=PLAINTEXT_LEGACY_OVERRIDE", None),
    ]
    return "json", payload, tasks


TOOL_TAG_RE = re.compile(r"<\s*(?:unbloat[_: ]?)?(search|unfold)\s*>?(.*?)(?:</\s*(?:unbloat[_: ]?)?\1\s*>|$)", re.IGNORECASE | re.DOTALL)
TOOL_JSON_RE = re.compile(r'"name"\s*:\s*"?(?:unbloat_)?(search|unfold)"?\s*,?\s*"arguments"?\s*:\s*\{(.*?)\}', re.IGNORECASE | re.DOTALL)
TOOL_VERB_RE = re.compile(r"(?:UNBLOAT_)?(SEARCH|UNFOLD)\b(.*)", re.IGNORECASE | re.DOTALL)


def _parse_tool_request(reply: str, slot_id: str) -> tuple[str, Any] | None:
    """Extract a tool intent from any of the syntaxes real models actually emit.

    Models do not agree on tool-call grammar: some use tags, some JSON, some plain
    `unbloat unfold 10-40`, some quoted searches that include the slot id. The harness
    must speak all of them or it silently scores a correct model as wrong.
    """
    if not reply:
        return None

    for match in TOOL_TAG_RE.finditer(reply):
        verb, body = match.group(1).lower(), match.group(2)
        parsed = _parse_tool_args(verb, body)
        if parsed:
            return parsed

    jm = TOOL_JSON_RE.search(reply)
    if jm:
        parsed = _parse_tool_args(jm.group(1).lower(), jm.group(2))
        if parsed:
            return parsed

    vm = TOOL_VERB_RE.search(reply)
    if vm:
        parsed = _parse_tool_args(vm.group(1).lower(), vm.group(2))
        if parsed:
            return parsed
    return None


def _parse_tool_args(verb: str, body: str) -> tuple[str, Any] | None:
    body = body.replace("\\", " ")
    quoted = re.search(r"[`'\"]([^`'\"]{2,160})[`'\"]", body)
    pattern_field = re.search(r'"(?:pattern|query)"\s*:\s*"([^"]{2,160})"', body)
    if verb == "search":
        if pattern_field:
            return ("search", pattern_field.group(1))
        if quoted:
            return ("search", quoted.group(1))
        words = [w for w in re.findall(r"[A-Za-z_][A-Za-z0-9_|.\-]{1,60}", body) if not w.startswith("s_")]
        if words:
            return ("search", words[0])
        return None
    rng = re.search(r"(\d{1,5})\s*[-–:]\s*(\d{1,5})", body)
    if rng:
        return ("unfold", (int(rng.group(1)), int(rng.group(2))))
    single = re.search(r"\bL?(\d{1,5})\b", body)
    if single:
        start = int(single.group(1))
        return ("unfold", (start, start + 80))
    return None


def _strip_tool_syntax(text: str) -> str:
    """Remove leaked tool-call markup so the grader sees only the model's answer."""
    if not text:
        return ""
    cleaned = re.sub(r"<\s*/?\s*(?:unbloat[_: ]?)?(?:search|unfold)[^>]*>", " ", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"</?tool_call>", " ", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def _norm(text: str) -> str:
    """Compare answer strings ignoring formatting: spaces, thousands separators, digit underscores."""
    t = text.replace(" ", "").replace(",", "").upper()
    return re.sub(r"(\d)_(?=\d)", r"\1", t)


def _score(answer: str, task: Task) -> tuple[bool, bool | None]:
    compact = _norm(answer)
    needle = _norm(task.needle)
    fact_ok = bool(re.search(rf"(?<![A-Z0-9]){re.escape(needle)}(?![A-Z0-9])", compact))
    if task.line_no is None:
        return fact_ok, None
    return fact_ok, bool(re.search(rf"L{task.line_no}\b", answer))


def run_job(base: str, key: str, model: str, arm: str, payload_kind: str,
            payload: str, task: Task, fold, vault) -> dict:
    started = time.time()
    calls = 0
    prompt_tokens = 0

    def ask(msgs: list[dict]) -> str:
        nonlocal calls, prompt_tokens
        resp = _post(base, key, model, msgs)
        calls += 1
        prompt_tokens += resp.get("usage", {}).get("prompt_tokens", 0)
        choice = resp["choices"][0]
        out = (choice["message"].get("content") or "").strip()
        # Reasoning models can burn the whole completion budget on thinking and return an
        # empty content field (finish_reason=length). That is a harness limit, not a model
        # failure, so retry once with headroom and a strict instruction.
        if len(out) < 3 or choice.get("finish_reason") == "length":
            resp = _post(base, key, model, msgs + [
                {"role": "user", "content": "Reply with ONLY the answer token, nothing else."}],
                max_tokens=4000)
            calls += 1
            prompt_tokens += resp.get("usage", {}).get("prompt_tokens", 0)
            out = (resp["choices"][0]["message"].get("content") or "").strip()
        return out

    if arm == "raw":
        answer = ask([{"role": "user", "content": f"{task.question}\n\n{payload}"}])
    elif arm == "trunc30":
        lines = payload.splitlines()
        trunc = "\n".join(lines[:20]) + "\n... [TRUNCATED] ...\n" + "\n".join(lines[-10:])
        answer = ask([{"role": "user", "content": f"{task.question}\n\n{trunc}"}])
    else:
        convo = [
            {"role": "system", "content": (
                "You may request UNBLOAT_UNFOLD <start>-<end> or UNBLOAT_SEARCH <pattern> to read "
                "exact lines from the folded payload. Ask, then answer."
            )},
            {"role": "user", "content": f"{task.question}\n\n{fold.rendered}"},
        ]
        answer = ""
        for _round in range(3):  # up to three tool round-trips, each billed
            reply = ask(convo)
            answer = reply
            tool = _parse_tool_request(reply, fold.slot_id)
            if tool is None:
                break  # the model answered without asking for lines
            kind, arg = tool
            if kind == "search":
                tool_out = vault.search(fold.slot_id, query=arg, context_lines=3)
            else:
                start_l, end_l = arg  # type: ignore[misc]
                end_l = min(max(end_l, start_l), start_l + 200)
                tool_out = vault.unfold(fold.slot_id, start_line=max(1, start_l), end_line=end_l)
            convo = convo + [
                {"role": "assistant", "content": reply},
                {"role": "user", "content": f"Tool result:\n{tool_out[:6000]}\n\nNow answer: {task.question}"},
            ]
        else:
            convo = convo + [
                {"role": "assistant", "content": answer},
                {"role": "user", "content": (
                    "Tool budget exhausted. Answer now from what you have seen, in the required "
                    "format, with no tool syntax."
                )},
            ]
            answer = ask(convo)
        answer = _strip_tool_syntax(answer)

    fact_ok, line_ok = _score(answer, task)
    return {
        "model": model, "arm": arm, "payload": payload_kind, "task": task.name,
        "fact_ok": fact_ok, "line_ok": line_ok, "prompt_tokens": prompt_tokens,
        "calls": calls, "seconds": round(time.time() - started, 1),
        "answer": answer[:220],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=os.environ.get("LIVE_MODELS", "glm-5.3"))
    ap.add_argument("--payloads", default="log,code,json")
    ap.add_argument("--arms", default="raw,trunc30,unbloat",
                    help="Comma-separated subset of arms to run (e.g. 'unbloat' to reuse existing raw/trunc30).")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default=str(ROOT / "benchmarks" / "results" / "live_multi_model.json"))
    ap.add_argument("--merge", action="store_true",
                    help="Merge results into an existing --out file, replacing only models in --models.")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    base = os.environ.get("LIVE_BASE_URL")
    key = os.environ.get("LIVE_API_KEY")
    if not (base and key):
        print("SKIP: set LIVE_BASE_URL and LIVE_API_KEY.")
        return 2

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    payload_kinds = [p.strip() for p in args.payloads.split(",") if p.strip()]
    arms = [a.strip() for a in args.arms.split(",") if a.strip() in ("raw", "trunc30", "unbloat")]
    if not arms:
        arms = ["raw", "trunc30", "unbloat"]

    bundles = {}
    for kind in payload_kinds:
        pk, payload, tasks = build_payload(kind)
        vault = UnbloatVault(root_dir=tempfile.mkdtemp(), min_fold_tokens=100)
        fold = vault.fold(payload, label=f"{pk}.txt")
        bundles[kind] = (payload, tasks, fold, vault)
        print(f"{kind:5s} payload={count_tokens(payload):>6,} tok digest={fold.emitted_tokens:>5,} tok "
              f"({fold.emitted_tokens / max(1, count_tokens(payload)) * 100:.1f}%) tasks={len(tasks)}")

    jobs = []
    for model in models:
        for kind, (payload, tasks, fold, vault) in bundles.items():
            for arm in arms:
                for task in tasks:
                    jobs.append((model, kind, payload, task, arm, fold, vault))

    def _run(j):
        model, kind, payload, task, arm, fold, vault = j
        try:
            return run_job(base, key, model, arm, kind, payload, task, fold, vault)
        except Exception as exc:  # noqa: BLE001 - one bad call must not kill the run
            return {"model": model, "arm": arm, "payload": kind, "task": task.name,
                    "error": f"{type(exc).__name__}: {exc}", "fact_ok": False, "line_ok": None,
                    "prompt_tokens": 0, "calls": 0, "seconds": 0, "answer": ""}

    print(f"running {len(jobs)} jobs across {len(models)} models…")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(_run, jobs))

    summary: dict[str, dict] = {}
    for model in models:
        summary[model] = {}
        for arm in ("raw", "trunc30", "unbloat"):
            rr = [r for r in rows if r["model"] == model and r["arm"] == arm]
            facts = sum(1 for r in rr if r.get("fact_ok"))
            line_rows = [r for r in rr if r.get("line_ok") is not None]
            lines_ok = sum(1 for r in line_rows if r.get("line_ok"))
            summary[model][arm] = {
                "tasks": len(rr),
                "fact_correct": facts,
                "line_checked": len(line_rows),
                "line_correct": lines_ok,
                "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in rr),
                "api_calls": sum(r.get("calls", 0) for r in rr),
                "errors": sum(1 for r in rr if r.get("error")),
            }
            s = summary[model][arm]
            print(f"{model:18s} {arm:8s} fact={s['fact_correct']}/{s['tasks']} "
                  f"line={s['line_correct']}/{s['line_checked']} "
                  f"tok={s['prompt_tokens']:>8,} calls={s['api_calls']:>3} err={s['errors']}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if args.merge and out.exists():
        prev = json.loads(out.read_text(encoding="utf-8"))
        replaced_pairs = {(m, a) for m in models for a in arms}
        merged_models = list(prev.get("models", []))
        for m in models:
            if m not in merged_models:
                merged_models.append(m)
        merged_rows = [r for r in prev.get("rows", []) if (r.get("model"), r.get("arm")) not in replaced_pairs] + rows
        merged_summary = {m: dict(s) for m, s in prev.get("summary", {}).items()}
        for m in models:
            slot = merged_summary.setdefault(m, {})
            for a in arms:
                slot[a] = summary[m][a]
        out_payload = {"models": merged_models, "summary": merged_summary, "rows": merged_rows}
    else:
        out_payload = {"models": models, "summary": summary, "rows": rows}
    out.write_text(json.dumps(out_payload, indent=2), encoding="utf-8")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
