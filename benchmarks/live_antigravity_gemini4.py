#!/usr/bin/env python3
"""Quota-frugal single-shot live parity check on Google Antigravity Gemini 4 models.

Reuses the exact 3 payloads (log, code, json), 9 ground-truth tasks, and strict
alphanumeric-boundary grader from `live_multi_model.py`, but packs all 3
Unbloat 0.5.0 `fold(focus=...)` digests into ONE single-shot prompt per model
via `agy -p --output-format json` so weekly quota usage stays minimal.

Focus queries are derived strictly from question keywords (never the answers):
  - log  : `error|deadlock|saturat`
  - code : `REBATE_CAP|FLOOR|effective_bps`
  - json : `fail_open.*true`

Usage:
  python benchmarks/live_antigravity_gemini4.py
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from live_multi_model import _score, build_payload  # noqa: E402
from unbloat import __version__  # noqa: E402
from unbloat.tokenizer import count_tokens, tokenizer_backend  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

DEFAULT_MODELS = [
    "gemini-4-hydrogen-low",
    "gemini-4-neon-low",
    "gemini-4-carbon-low",
]

PAYLOAD_SPECS = [
    ("log", "worker.log", "deadlock|saturat"),
    ("code", "billing.py", "REBATE_CAP|FLOOR|effective_bps"),
    ("json", "mesh.json", r"fail_open.*true"),
]


def build_batched_prompts() -> dict[str, Any]:
    """Build exact batched prompts for raw, trunc30, and unbloat_focus_v05."""
    all_tasks = []
    raw_sections = []
    trunc_sections = []
    unbloat_sections = []
    payload_stats: dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as tmp:
        vault = UnbloatVault(root_dir=tmp)
        for kind, fname, focus in PAYLOAD_SPECS:
            _, payload, tasks = build_payload(kind)
            lines = payload.splitlines()
            trunc = "\n".join(lines[:20] + ["... [TRUNCATED] ..."] + lines[-10:])
            folded = vault.fold(
                payload,
                label=fname,
                focus=focus,
                focus_context=2,
                focus_max_lines=25,
            )
            raw_tok = count_tokens(payload)
            trunc_tok = count_tokens(trunc)
            fold_tok = folded.emitted_tokens
            payload_stats[kind] = {
                "label": fname,
                "lines": len(lines),
                "raw_tokens": raw_tok,
                "trunc30_tokens": trunc_tok,
                "unbloat_focus_tokens": fold_tok,
                "focus_query": focus,
                "reduction_vs_raw_pct": round((1 - fold_tok / raw_tok) * 100.0, 1),
            }
            raw_sections.append(f"=== {kind.upper()} ({fname}) ===\n{payload}")
            trunc_sections.append(f"=== {kind.upper()} ({fname}) ===\n{trunc}")
            unbloat_sections.append(f"=== {kind.upper()} ({fname}) ===\n{folded.rendered}")
            all_tasks.extend(tasks)

    q_lines = "\n".join(f"- {t.name}: {t.question}" for t in all_tasks)
    header = (
        "Answer all 9 questions below strictly from the provided excerpts. "
        "Do NOT call any tools, do NOT read any files, and do NOT explain. "
        "Reply with EXACTLY 9 lines in the format `<task_id>: <answer>`.\n\n"
        f"Questions:\n{q_lines}\n\n"
    )
    prompts = {
        "raw": header + "\n\n".join(raw_sections),
        "trunc30": header + "\n\n".join(trunc_sections),
        "unbloat_focus": header + "\n\n".join(unbloat_sections),
    }
    return {
        "tasks": all_tasks,
        "prompts": prompts,
        "payload_stats": payload_stats,
        "prompt_tokens": {k: count_tokens(v) for k, v in prompts.items()},
    }


def call_agy(model: str, prompt: str, timeout_s: int = 120) -> dict[str, Any]:
    """Invoke `agy -p` once with zero tool expansion and return parsed output + latency."""
    started = time.time()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty_cwd:
        proc = subprocess.run(
            [
                "agy",
                "--model",
                model,
                "--disable-slash-commands",
                "--output-format",
                "json",
                "--print-timeout",
                f"{timeout_s}s",
                "-p",
                prompt,
            ],
            cwd=empty_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s + 30,
        )
    elapsed = round(time.time() - started, 2)
    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return {
            "ok": False,
            "error": (raw_err or raw_out)[:500],
            "elapsed_s": elapsed,
            "text": "",
            "usage": {},
        }
    try:
        data = json.loads(raw_out)
        text = str(data.get("result") or data.get("response") or data.get("text") or data.get("content") or "")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return {
            "ok": True,
            "text": text.strip(),
            "usage": usage,
            "elapsed_s": elapsed,
            "raw_keys": sorted(data.keys()),
        }
    except json.JSONDecodeError:
        return {
            "ok": True,
            "text": raw_out,
            "usage": {},
            "elapsed_s": elapsed,
            "raw_keys": [],
        }


def grade_reply(text: str, tasks: list[Any]) -> dict[str, Any]:
    """Parse `<task_id>: <answer>` lines and score each with `live_multi_model._score`."""
    by_id: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            left, right = line.split(":", 1)
            key = left.strip().lstrip("-*• ").strip("`")
            by_id[key] = right.strip()

    details = []
    facts_ok = 0
    lines_ok = 0
    lines_total = 0
    for t in tasks:
        ans = by_id.get(t.name, "")
        if not ans:
            # Fallback: search whole line mentioning task name.
            for line in text.splitlines():
                if t.name in line:
                    ans = line.split(t.name, 1)[-1].lstrip(":- ").strip()
                    break
        f_ok, l_ok = _score(ans, t)
        if f_ok:
            facts_ok += 1
        if l_ok is not None:
            lines_total += 1
            if l_ok:
                lines_ok += 1
        details.append({
            "task": t.name,
            "answer": ans,
            "fact_ok": f_ok,
            "line_ok": l_ok,
            "expected_needle": t.needle,
            "expected_line": t.line_no,
        })
    return {
        "facts_correct": facts_ok,
        "facts_total": len(tasks),
        "lines_correct": lines_ok,
        "lines_total": lines_total,
        "details": details,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS))
    ap.add_argument("--include-trunc30-model", default="gemini-4-hydrogen-low",
                    help="Run 1 cheap trunc30 control call on this model (empty to skip).")
    ap.add_argument("--out", default=str(ROOT / "benchmarks" / "results" / "live_antigravity_gemini4.json"))
    args = ap.parse_args()

    bundle = build_batched_prompts()
    tasks = bundle["tasks"]
    prompts = bundle["prompts"]
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    results: list[dict[str, Any]] = []

    if args.include_trunc30_model:
        m = args.include_trunc30_model.strip()
        print(f"Running {m} [trunc30] ({bundle['prompt_tokens']['trunc30']} est tok)...", flush=True)
        resp = call_agy(m, prompts["trunc30"])
        graded = grade_reply(resp["text"], tasks) if resp["ok"] else None
        results.append({
            "model": m,
            "arm": "trunc30",
            "calls": 1,
            "prompt_tokens_est": bundle["prompt_tokens"]["trunc30"],
            "usage": resp["usage"],
            "elapsed_s": resp["elapsed_s"],
            "ok": resp["ok"],
            "error": resp.get("error"),
            "score": graded,
        })
        if graded:
            print(f"  -> facts {graded['facts_correct']}/{graded['facts_total']}, lines {graded['lines_correct']}/{graded['lines_total']} ({resp['elapsed_s']}s)", flush=True)
        else:
            print(f"  -> ERROR: {resp.get('error')}", flush=True)

    for m in models:
        print(f"Running {m} [unbloat_focus] ({bundle['prompt_tokens']['unbloat_focus']} est tok)...", flush=True)
        resp = call_agy(m, prompts["unbloat_focus"])
        graded = grade_reply(resp["text"], tasks) if resp["ok"] else None
        results.append({
            "model": m,
            "arm": "unbloat_focus",
            "calls": 1,
            "prompt_tokens_est": bundle["prompt_tokens"]["unbloat_focus"],
            "usage": resp["usage"],
            "elapsed_s": resp["elapsed_s"],
            "ok": resp["ok"],
            "error": resp.get("error"),
            "score": graded,
        })
        if graded:
            print(f"  -> facts {graded['facts_correct']}/{graded['facts_total']}, lines {graded['lines_correct']}/{graded['lines_total']} ({resp['elapsed_s']}s)", flush=True)
        else:
            print(f"  -> ERROR: {resp.get('error')}", flush=True)

    out_doc = {
        "study": "Study 6: Batched single-shot Antigravity Gemini 4 live parity",
        "unbloat_version": __version__,
        "tokenizer": tokenizer_backend(),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "protocol": (
            "1 single-shot batched call per model containing all 3 payloads (log, code, json) "
            "and all 9 strict-graded questions. Raw payload prompt baseline is measured with "
            "the exact same tokenizer without spending extra raw-dump quota."
        ),
        "payload_stats": bundle["payload_stats"],
        "prompt_tokens_est": bundle["prompt_tokens"],
        "raw_vs_unbloat_reduction_pct": round(
            (1 - bundle["prompt_tokens"]["unbloat_focus"] / bundle["prompt_tokens"]["raw"]) * 100.0, 1
        ),
        "runs": results,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_doc, indent=2), encoding="utf-8")
    print(f"Saved -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
