#!/usr/bin/env python3
"""Multi-vendor single-shot `fold(focus=...)` parity check (max 10 calls, medium effort).

Runs the exact 3 Study 5 payloads (340-line log, 203-line Python module, 502-line JSON
manifest), 9 strict-graded forensic questions, and alphanumeric-boundary grader across
5 frontier models from 2 vendors (Gemini 4 + Claude 5.5) at medium reasoning effort:

  - gemini-4-hydrogen-medium
  - gemini-4-neon-medium
  - gemini-4-carbon-medium
  - claude-sonnet-5-5-medium
  - claude-opus-5-5-medium

Each model runs 2 symmetric single-shot arms (`trunc30` and `unbloat_focus`), totaling
10 calls across all 5 models. Focus queries are derived strictly from question keywords.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from live_antigravity_gemini4 import build_batched_prompts, call_agy, grade_reply  # noqa: E402
from unbloat import __version__  # noqa: E402
from unbloat.tokenizer import tokenizer_backend  # noqa: E402

DEFAULT_MODELS = [
    "gemini-4-hydrogen-medium",
    "gemini-4-neon-medium",
    "gemini-4-carbon-medium",
    "claude-sonnet-5-5-medium",
    "claude-opus-5-5-medium",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS))
    ap.add_argument("--arms", default="trunc30,unbloat_focus")
    ap.add_argument("--out", default=str(ROOT / "benchmarks" / "results" / "live_single_shot_parity.json"))
    args = ap.parse_args()

    bundle = build_batched_prompts()
    tasks = bundle["tasks"]
    prompts = bundle["prompts"]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    def save() -> None:
        out_doc = {
            "study": "Study 6: Multi-vendor single-shot fold(focus=...) parity (medium effort)",
            "unbloat_version": __version__,
            "tokenizer": tokenizer_backend(),
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "protocol": (
                "2 symmetric single-shot batched calls per model (head/tail 30 vs unbloat focus) "
                "across 5 medium-effort models (10 calls total), covering all 3 Study 5 payloads "
                "and all 9 strict-graded forensic questions."
            ),
            "payload_stats": bundle["payload_stats"],
            "prompt_tokens_est": bundle["prompt_tokens"],
            "raw_vs_unbloat_reduction_pct": round(
                (1 - bundle["prompt_tokens"]["unbloat_focus"] / bundle["prompt_tokens"]["raw"]) * 100.0, 1
            ),
            "runs": results,
        }
        out_path.write_text(json.dumps(out_doc, indent=2), encoding="utf-8")

    for m in models:
        for arm in arms:
            tok = bundle["prompt_tokens"][arm]
            print(f"Running {m} [{arm}] ({tok} est tok)...", flush=True)
            resp = call_agy(m, prompts[arm], timeout_s=150)
            graded = grade_reply(resp["text"], tasks) if resp["ok"] else None
            results.append({
                "model": m,
                "arm": arm,
                "calls": 1,
                "prompt_tokens_est": tok,
                "usage": resp["usage"],
                "elapsed_s": resp["elapsed_s"],
                "ok": resp["ok"],
                "error": resp.get("error"),
                "score": graded,
            })
            save()
            if graded:
                print(
                    f"  -> {graded['facts_correct']}/{graded['facts_total']} facts, "
                    f"{graded['lines_correct']}/{graded['lines_total']} lines "
                    f"({resp['elapsed_s']}s) usage={resp['usage']}",
                    flush=True,
                )
            else:
                print(f"  -> ERROR: {resp.get('error')}", flush=True)

    print(f"Saved -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
