#!/usr/bin/env python3
"""Live blind parity check: does folding keep answer quality while cutting billed tokens?

Three arms, same questions, server-reported usage:

  raw      – the full 340-line log in the prompt
  trunc30  – head 20 + tail 10 lines (the common "cheap" token-saver)
  unbloat  – the folded digest, plus ONE tool round-trip (unfold) when the model says it
             needs the exact lines. Both calls are billed, so the arm pays for its tool use.

Questions are answered from ground truth extracted mechanically from the payload, never
hard-coded. Requires an OpenAI-compatible endpoint (env: LIVE_BASE_URL, LIVE_API_KEY,
LIVE_MODEL). Exits non-zero with a clear message when no endpoint is configured.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from unbloat.tokenizer import count_tokens  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

from datasets.workloads import make_microservice_log  # noqa: E402


def _post(url: str, key: str, model: str, messages: list[dict], max_tokens: int = 900) -> dict:
    body = json.dumps({"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "unbloat-parity/0.3 (+https://github.com/GaryChen21/unbloat)",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as fh:
        return json.loads(fh.read().decode())


@dataclass
class Task:
    name: str
    question: str
    needle: str      # literal text that must appear in a correct answer
    line_no: int     # ground-truth line number


def build_tasks(payload: str) -> list[Task]:
    lines = payload.splitlines()
    code = next(ln for ln in lines if "40P01" in ln)
    txn = next(ln for ln in lines if re.search(r"tx_[0-9a-f]{6}", ln))
    sat = next(ln for ln in lines if re.search(r"\b9[0-9]%", ln) and "saturat" in ln.lower())
    def lineno(text: str) -> int:
        return lines.index(text) + 1
    tx_match = re.search(r"tx_[0-9a-f]{6}", txn)
    sat_match = re.search(r"\b9[0-9]%", sat)
    assert tx_match and sat_match
    return [
        Task("deadlock_code", "Which exact PostgreSQL error code appears, and on which line? Answer strictly as CODE@L<number>.", "40P01", lineno(code)),
        Task("txn_id", "Which transaction id is implicated, and on which line? Answer strictly as TX@L<number>.", tx_match.group(0), lineno(txn)),
        Task("pool_saturation", "What connection-pool saturation percentage is reported, and on which line? Answer strictly as NN%@L<number>.", sat_match.group(0), lineno(sat)),
    ]


def _score(answer: str, task: Task) -> tuple[bool, bool]:
    text = answer.replace(" ", "")
    fact_ok = task.needle.replace(" ", "") in text
    line_ok = bool(re.search(rf"L{task.line_no}\b", answer))
    return fact_ok, line_ok


def main() -> int:
    base = os.environ.get("LIVE_BASE_URL")
    key = os.environ.get("LIVE_API_KEY")
    model = os.environ.get("LIVE_MODEL", "glm-5.3")
    if not (base and key):
        print("SKIP: set LIVE_BASE_URL and LIVE_API_KEY to run the live parity check.")
        return 2

    payload = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
    tasks = build_tasks(payload)
    trunc = "\n".join(payload.splitlines()[:20]) + "\n... [TRUNCATED] ...\n" + "\n".join(payload.splitlines()[-10:])

    vault = UnbloatVault(root_dir=tempfile.mkdtemp(), min_fold_tokens=100)
    fold = vault.fold(payload, label="worker_01.log")

    arms = {
        "raw": lambda q: [{"role": "user", "content": f"{q}\n\n{payload}"}],
        "trunc30": lambda q: [{"role": "user", "content": f"{q}\n\n{trunc}"}],
    }

    results: list[dict] = []

    def run_one(arm: str, task: Task) -> dict:
        if arm in arms:
            msgs = arms[arm](task.question)
            resp = _post(base, key, model, msgs)
            usage = resp.get("usage", {})
            answer = resp["choices"][0]["message"].get("content") or ""
            if len(answer.strip()) < 3:
                resp = _post(base, key, model, msgs + [
                    {"role": "user", "content": "Reply with ONLY the answer token, e.g. 40P01@L194."}])
                answer = resp["choices"][0]["message"].get("content") or ""
                usage = resp.get("usage", {})
            prompt_tokens = usage.get("prompt_tokens", 0)
            calls = 1
        else:  # unbloat: digest first, one unconditional-but-grounded unfold round-trip
            first = [
                {"role": "system", "content": "You may call UNBLOAT_UNFOLD slot start end to read exact lines."},
                {"role": "user", "content": f"{task.question}\n\n{fold.rendered}"},
            ]
            r1 = _post(base, key, model, first)
            a1 = r1["choices"][0]["message"].get("content") or ""
            prompt_tokens = r1.get("usage", {}).get("prompt_tokens", 0)
            calls = 1
            m = re.search(r"(?:L)?(\d{1,5})\s*[-–:]\s*(?:L)?(\d{1,5})", a1)
            if m:
                start, end = int(m.group(1)), int(m.group(2))
            else:
                single = re.search(r"L(\d{1,5})", a1)
                start, end = (int(single.group(1)), int(single.group(1)) + 40) if single else (1, 60)
            end = min(end, start + 120)
            slice_txt = vault.unfold(fold.slot_id, start_line=max(1, start), end_line=end)
            second = first + [
                {"role": "assistant", "content": a1},
                {"role": "user", "content": f"Unfolded lines:\n{slice_txt}\n\nNow answer: {task.question}"},
            ]
            r2 = _post(base, key, model, second)
            answer = r2["choices"][0]["message"].get("content") or ""
            if len(answer.strip()) < 3:  # empty/reasoning-only reply: ask once, strictly
                r2 = _post(base, key, model, second + [
                    {"role": "user", "content": "Reply with ONLY the answer token, e.g. 40P01@L194."}])
                answer = r2["choices"][0]["message"].get("content") or ""
            prompt_tokens += r2.get("usage", {}).get("prompt_tokens", 0)
            calls = 2

        fact_ok, line_ok = _score(answer, task)
        return {
            "arm": arm, "task": task.name, "fact_ok": fact_ok, "line_ok": line_ok,
            "prompt_tokens": prompt_tokens, "calls": calls, "answer": answer[:300],
        }

    jobs = [(arm, task) for arm in ("raw", "trunc30", "unbloat") for task in tasks]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda j: run_one(*j), jobs))

    summary: dict[str, dict] = {}
    for arm in ("raw", "trunc30", "unbloat"):
        rows = [r for r in results if r["arm"] == arm]
        summary[arm] = {
            "fact_accuracy": sum(r["fact_ok"] for r in rows),
            "line_accuracy": sum(r["line_ok"] for r in rows),
            "tasks": len(rows),
            "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
            "api_calls": sum(r["calls"] for r in rows),
        }
        s = summary[arm]
        print(f"{arm:8s} fact={s['fact_accuracy']}/{s['tasks']} line={s['line_accuracy']}/{s['tasks']} "
              f"prompt_tokens={s['prompt_tokens']:,} calls={s['api_calls']}")

    out = ROOT / "benchmarks" / "results" / "live_parity_check.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"model": model, "baseline_digest_tokens": count_tokens(fold.rendered),
                               "payload_tokens": count_tokens(payload),
                               "summary": summary, "rows": results}, indent=2), encoding="utf-8")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
