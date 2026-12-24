"""Unified benchmark runner for Unbloat empirical reproduction."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    p = argparse.ArgumentParser(description="Reproduce Unbloat empirical studies.")
    p.add_argument(
        "--live",
        action="store_true",
        help="Also run Study 2 against a live OpenAI-compatible LLM API (requires API key).",
    )
    args = p.parse_args()

    print(">>> Running Study 1: 100-Turn Exact BPE & Prompt-Cache Economic Benchmark...")
    rc1 = subprocess.call([sys.executable, str(HERE / "run_token_benchmark.py")])
    if rc1 != 0:
        return rc1

    print("\n>>> Running Study 3: Head-to-Head Strategy Comparison...")
    rc3 = subprocess.call([sys.executable, str(HERE / "compare_strategies.py")])
    if rc3 != 0:
        return rc3

    if args.live:
        print("\n>>> Running Study 2: Live Reasoning LLM Multi-Turn Blind Evaluation...")
        rc2 = subprocess.call([sys.executable, str(HERE / "run_live_llm_eval.py")])
        if rc2 != 0:
            return rc2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
