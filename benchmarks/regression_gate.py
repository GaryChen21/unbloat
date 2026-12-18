#!/usr/bin/env python3
"""Regression gate: prove a change did not break any model that already passed.

Pipeline:
  1. unit tests (`tests/test_unbloat.py`)
  2. live parity matrix (`benchmarks/live_multi_model.py`) for the requested models
  3. diff against a recorded baseline and fail on ANY per-model regression

Exit codes: 0 = green, 1 = regression, 2 = cannot run (no key / missing baseline).

Usage:
  LIVE_BASE_URL=... LIVE_API_KEY=... python benchmarks/regression_gate.py \
      --baseline benchmarks/results/live_multi_model.json --models glm-5.3,kimi-k2.8
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_unit_tests() -> bool:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "test_unbloat.py")],
        cwd=str(ROOT / "src"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    tail = (proc.stdout or "")[-400:]
    print(f"[unit] {'PASS' if proc.returncode == 0 else 'FAIL'}\n{tail}")
    return proc.returncode == 0


def _index(rows: list[dict]) -> dict[tuple, dict]:
    """Index rows by (model, arm, task) so a partial re-run compares only what it covered."""
    out: dict[tuple, dict] = {}
    for r in rows:
        out[(r["model"], r["arm"], r.get("task", ""))] = {
            "fact": bool(r.get("fact_ok")),
            "line": r.get("line_ok"),
            "tokens": r.get("prompt_tokens", 0) or 0,
            "error": bool(r.get("error")),
            "error_msg": r.get("error") or "",
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", default=str(ROOT / "benchmarks" / "results" / "live_multi_model.json"))
    ap.add_argument("--models", default=os.environ.get("GATE_MODELS", ""))
    ap.add_argument("--payloads", default="log,code,json")
    ap.add_argument("--arms", default="raw,trunc30,unbloat",
                    help="Comma-separated arms to run (e.g. 'unbloat' to save ~85% API cost).")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--token-slack", type=float, default=0.15,
                    help="Allowed relative token increase before the gate complains (default 15%).")
    ap.add_argument("--skip-tests", action="store_true")
    ap.add_argument("--no-confirm", action="store_true",
                    help="Fail on the first pass without re-running quality suspects.")
    ap.add_argument("--save-fresh", default="",
                    help="Optional path to keep the freshly generated live matrix JSON.")
    ap.add_argument("--gate-all-arms", action="store_true",
                    help="Also fail on flaky regressions in baseline raw/trunc30 arms (default: gate unbloat only).")
    args = ap.parse_args()

    if not args.skip_tests and not _run_unit_tests():
        print("GATE: FAIL (unit tests)")
        return 1

    base_path = Path(args.baseline)
    if not base_path.exists():
        print(f"GATE: cannot run - baseline {base_path} missing")
        return 2
    baseline = json.loads(base_path.read_text(encoding="utf-8"))
    base_rows = baseline.get("rows", [])
    if not base_rows:
        print("GATE: cannot run - baseline has no rows")
        return 2

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models:
        models = baseline.get("models", [])
    if not (os.environ.get("LIVE_BASE_URL") and os.environ.get("LIVE_API_KEY")):
        print("GATE: cannot run - LIVE_BASE_URL / LIVE_API_KEY not set")
        return 2

    def run_matrix(workers: int) -> dict:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as fh:
            out_path = fh.name
        cmd = [
            sys.executable, str(ROOT / "benchmarks" / "live_multi_model.py"),
            "--models", ",".join(models),
            "--payloads", args.payloads,
            "--arms", args.arms,
            "--workers", str(workers),
            "--out", out_path,
        ]
        print("running:", " ".join(cmd))
        proc = subprocess.run(cmd, cwd=str(ROOT), text=True, encoding="utf-8")
        if proc.returncode != 0:
            raise SystemExit("GATE: FAIL (harness crashed)")
        data = json.loads(Path(out_path).read_text(encoding="utf-8"))
        if args.save_fresh:
            sp = Path(args.save_fresh)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(Path(out_path).read_text(encoding="utf-8"), encoding="utf-8")
        Path(out_path).unlink(missing_ok=True)
        return data

    fresh = run_matrix(args.workers)

    base_idx = _index(base_rows)
    fresh_idx = _index(fresh.get("rows", []))

    regressions: list[str] = []
    quality_suspects: list[tuple[tuple[str, str, str], str, str]] = []
    compared = 0
    by_model: dict[tuple[str, str], dict] = {}
    print("\n(model, arm)                    facts        lines        tokens (same tasks)")
    for key, cur in sorted(fresh_idx.items()):
        model, arm, task = key
        prev = base_idx.get(key)
        slot = by_model.setdefault((model, arm), {"prev_f": 0, "cur_f": 0, "prev_l": 0, "cur_l": 0,
                                                  "prev_t": 0, "cur_t": 0, "n": 0})
        if prev is None:
            slot["n"] += 1
            slot["cur_f"] += 1 if cur["fact"] else 0
            slot["cur_t"] += cur["tokens"]
            if cur["line"] is not None:
                slot["cur_l"] += 1 if cur["line"] else 0
            continue
        compared += 1
        slot["n"] += 1
        slot["prev_f"] += 1 if prev["fact"] else 0
        slot["cur_f"] += 1 if cur["fact"] else 0
        slot["prev_t"] += prev["tokens"]
        slot["cur_t"] += cur["tokens"]
        if prev["line"] is not None and cur["line"] is not None:
            slot["prev_l"] += 1 if prev["line"] else 0
            slot["cur_l"] += 1 if cur["line"] else 0
        if args.gate_all_arms or arm == "unbloat":
            if prev["fact"] and not cur["fact"]:
                msg = f"{model}/{arm}/{task}: fact was correct, now wrong"
                regressions.append(msg)
                quality_suspects.append((key, "fact", msg))
            if prev["line"] and not cur["line"]:
                msg = f"{model}/{arm}/{task}: line reference regressed"
                regressions.append(msg)
                quality_suspects.append((key, "line", msg))
            if cur["error"] and not prev["error"]:
                regressions.append(f"{model}/{arm}/{task}: new error ({cur.get('error_msg') or cur.get('error')})")

    for (model, arm), v in sorted(by_model.items()):
        print(f"{model:16s} {arm:8s} {v['prev_f']}/{v['n']} -> {v['cur_f']}/{v['n']}   "
              f"{v['prev_l']}/{v['n']} -> {v['cur_l']}/{v['n']}   "
              f"{v['prev_t']:,} -> {v['cur_t']:,}")
        if (args.gate_all_arms or arm == "unbloat") and v["prev_t"] and v["cur_t"] > v["prev_t"] * (1 + args.token_slack):
            regressions.append(
                f"{model}/{arm}: total tokens +{v['cur_t'] / v['prev_t'] - 1:.0%} "
                f"({v['prev_t']:,} -> {v['cur_t']:,}, > slack {args.token_slack:.0%})"
            )

    if compared == 0:
        print("\nGATE: cannot run - no overlapping tasks with the baseline")
        return 2
    print(f"\ncompared {compared} task(s) against the baseline")

    if quality_suspects and not args.no_confirm:
        print(f"\n{len(quality_suspects)} quality suspect(s) - re-running once to filter flaky model output…")
        second = run_matrix(1)
        second_idx = _index(second.get("rows", []))
        suspect_msgs = {msg for _, _, msg in quality_suspects}
        confirmed: list[str] = []
        for key, kind, msg in quality_suspects:
            cur2 = second_idx.get(key)
            still_bad = False
            if cur2:
                if kind == "fact":
                    still_bad = not cur2["fact"]
                elif kind == "line":
                    still_bad = cur2["line"] is not None and not cur2["line"]
            if still_bad:
                confirmed.append(msg + "  [REPRODUCED]")
            else:
                print(f"  flaky, not reproduced: {msg}")
        regressions = [r for r in regressions if r not in suspect_msgs] + confirmed

    if regressions:
        print("\nGATE: FAIL")
        for r in regressions:
            print("  -", r)
        return 1

    print("\nGATE: PASS - no model regressed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
