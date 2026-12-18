"""Unit and integration test suite for Unbloat."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from unbloat.mcp_server import UnbloatMCPServer
from unbloat.parser import build_structural_digest, detect_content_type
from unbloat.scheduler import CacheAwareScheduler
from unbloat.tokenizer import count_tokens
from unbloat.vault import UnbloatVault


class TestContextUnbloat(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = UnbloatVault(root_dir=self.tmp.name, min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_python_structural_fold_and_lossless_unfold(self) -> None:
        lines = [
            "import os",
            "import json",
            "",
            "MAX_RETRIES = 7",
            "",
            "class PaymentGateway:",
            '    """Handles upstream settlement retries."""',
            "    def charge(self, amount_cents: int, currency: str) -> dict:",
        ]
        for i in range(1, 140):
            lines.append(f"        step_{i} = amount_cents + {i}  # audit trail line")
        lines.extend(
            [
                "        if amount_cents > 999999:",
                '            raise ValueError("SETTLEMENT_CAP_EXCEEDED_CODE_7741")',
                "        return {'ok': True, 'currency': currency}",
            ]
        )
        src = "\n".join(lines)
        res = self.vault.fold(src, label="payment_gateway.py")

        self.assertTrue(res.folded)
        self.assertEqual(res.content_type, "python")
        self.assertLess(res.emitted_tokens, res.raw_tokens // 3)
        self.assertIn("class PaymentGateway", res.rendered)
        self.assertIn("MAX_RETRIES", res.rendered)

        # Search locates the exact hidden needle on line ~149
        hits = self.vault.search(res.slot_id, "SETTLEMENT_CAP_EXCEEDED")
        self.assertIn("SETTLEMENT_CAP_EXCEEDED_CODE_7741", hits)

        # Unfold recovers verbatim lines with 1-based numbering
        unfolded = self.vault.unfold(res.slot_id, start_line=146, end_line=151)
        self.assertIn("SETTLEMENT_CAP_EXCEEDED_CODE_7741", unfolded)

    def test_log_deduplication_and_hotspot_detection(self) -> None:
        log_lines = []
        for i in range(1, 220):
            log_lines.append(f"2026-12-18T10:00:{i % 60:02d}Z INFO worker.heartbeat_ok shard={i % 4}")
            if i == 137:
                log_lines.append(
                    "2026-12-18T10:02:17Z ERROR db.pool DeadlockDetectedError: lock_timeout=4500ms tx=tx_9981"
                )
        log_blob = "\n".join(log_lines)
        self.assertEqual(detect_content_type(log_blob, "worker.log"), "log")

        res = self.vault.fold(log_blob, label="worker.log")
        self.assertTrue(res.folded)
        self.assertIn("DeadlockDetectedError", res.rendered)
        self.assertIn("L138", res.rendered)
        self.assertGreater(res.saved_tokens, int(res.raw_tokens * 0.7))

    def test_single_version_whiteboard_eliminates_duplicate_drafts(self) -> None:
        draft_v1 = "\n".join([f"Section {i}: Initial architecture specification paragraph." for i in range(40)])
        draft_v2 = draft_v1.replace("Section 5: Initial", "Section 5: Revised zero-copy")

        r1 = self.vault.board_set("arch-spec", draft_v1, note="initial")
        self.assertEqual(r1["version"], 1)
        self.assertEqual(r1["avoided_tokens"], 0)

        r2 = self.vault.board_set("arch-spec", draft_v2, note="updated section 5")
        self.assertEqual(r2["version"], 2)
        self.assertGreater(r2["avoided_tokens"], 200)

        latest = self.vault.board_get("arch-spec")
        self.assertIn("Revised zero-copy", latest)
        self.assertNotIn("Section 5: Initial", latest)

    def test_clean_room_branch_quarantine(self) -> None:
        self.vault.branch_start("auth-bug", "Diagnose intermittent 401 on token refresh")
        self.vault.branch_note("auth-bug", "Hypothesis 1 failed: clock skew is <4ms across all nodes. " * 15)
        self.vault.branch_note("auth-bug", "Hypothesis 2 failed: Redis TTL key rotation works properly. " * 15)
        res = self.vault.branch_resolve(
            "auth-bug",
            "Root cause: race condition in concurrent refresh rotation when two tabs fire within 20ms.",
        )
        self.assertEqual(res["attempts_count"], 2)
        self.assertGreater(res["quarantined_tokens"], 150)
        self.assertIsNotNone(res["archive_slot_id"])

    def test_cache_ttl_breakeven_theorem(self) -> None:
        sched = CacheAwareScheduler("anthropic-sonnet")

        # 1. Hot cache (60s elapsed < 300s TTL), moderate bloat (2,000 of 20,000 tokens), only 4 turns left
        # Breaking 90% cache on 18,000 surviving tokens costs much more than saving 2,000 cached tokens * 4!
        hot_hold = sched.evaluate(
            active_context_tokens=20_000,
            reclaimable_tokens=2_000,
            elapsed_seconds=60.0,
            expected_remaining_turns=4,
        )
        self.assertEqual(hot_hold.action, "HOLD_PROTECT_HOT_CACHE")
        self.assertTrue(hot_hold.cache_is_hot)
        self.assertLess(hot_hold.projected_net_savings_usd, 0.0)

        # 2. Cold cache (340s elapsed >= 300s TTL): cache already expired! Immediate positive savings!
        cold_compact = sched.evaluate(
            active_context_tokens=20_000,
            reclaimable_tokens=8_000,
            elapsed_seconds=340.0,
            expected_remaining_turns=4,
        )
        self.assertEqual(cold_compact.action, "COMPACT_NOW_CACHE_COLD")
        self.assertFalse(cold_compact.cache_is_hot)
        self.assertGreater(cold_compact.projected_net_savings_usd, 0.0)

    def test_mcp_jsonrpc_lifecycle(self) -> None:
        srv = UnbloatMCPServer(vault=self.vault)
        init_resp = srv.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "unbloat")

        tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp is not None
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("unbloat_fold", names)
        self.assertIn("unbloat_unfold", names)
        self.assertIn("unbloat_checkpoint", names)

        big_json = json.dumps({f"service_{i}": {"port": 8000 + i, "healthy": True} for i in range(60)}, indent=2)
        call_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "unbloat_fold", "arguments": {"content": big_json, "label": "services.json"}},
            }
        )
        assert call_resp is not None
        rendered = call_resp["result"]["content"][0]["text"]
        self.assertIn("[UNBLOAT:s_", rendered)

    # ------------------------------------------------------------------
    # Hardening guarantees: the failures that silently corrupt a vault
    # ------------------------------------------------------------------

    def _big_payload(self, tag: str = "a") -> str:
        return "\n".join(
            f"{i:04d} {tag} payload line with some words to exceed the token floor {i * 31}"
            for i in range(1, 260)
        )

    def test_slot_id_traversal_is_rejected(self) -> None:
        res = self.vault.fold(self._big_payload(), label="trav.txt")
        self.assertTrue(res.folded)
        for bad in ["../ledger", "../../../../etc/passwd", "s_../../x", "not-a-hash"]:
            with self.assertRaises((ValueError, KeyError)):
                self.vault.unfold(bad)

    def test_fold_is_idempotent_and_dedups(self) -> None:
        payload = self._big_payload("dup")
        first = self.vault.fold(payload, label="dup.txt")
        second = self.vault.fold(payload, label="dup.txt")
        self.assertEqual(first.slot_id, second.slot_id)
        self.assertTrue(second.deduplicated)
        slots = list((Path(self.tmp.name) / "slots").glob("s_*.json"))
        self.assertEqual(len(slots), 1, "identical payload must not create a second slot")

    def test_unfold_pages_instead_of_dumping_everything(self) -> None:
        long_payload = "\n".join(f"{i:05d} page line for the paging ceiling check {i * 17}" for i in range(1, 701))
        res = self.vault.fold(long_payload, label="page.txt")
        self.assertTrue(res.folded)
        out = self.vault.unfold(res.slot_id, start_line=1, end_line=100_000)
        self.assertIn("truncated at 500 lines", out)
        self.assertNotIn("L501:", out)

    def test_oversized_payload_is_refused_not_truncated(self) -> None:
        huge = "x" * (8 * 1024 * 1024 + 10)
        with self.assertRaises(ValueError):
            self.vault.fold(huge, label="too-big.log")

    def test_inline_fallback_persists_no_slot(self) -> None:
        # Dense one-token-per-line content where a digest cannot beat the raw payload.
        payload = "\n".join("x" for _ in range(200))
        res = self.vault.fold(payload, label="dense.txt")
        if not res.folded:
            self.assertEqual(list((Path(self.tmp.name) / "slots").glob("s_*.json")), [])

    def test_prune_bounds_disk_growth(self) -> None:
        for i in range(6):
            self.vault.fold(self._big_payload(f"p{i}"), label=f"p{i}.txt")
        before = len(list((Path(self.tmp.name) / "slots").glob("s_*.json")))
        self.assertGreaterEqual(before, 5)
        out = self.vault.prune(keep_newest=2)
        self.assertEqual(out["slots_remaining"], 2)
        with self.assertRaises(ValueError):
            self.vault.prune()  # refuses an unbounded "delete everything"

    def test_ledger_survives_parallel_folds(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        payloads = [self._big_payload(f"c{i}") for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda p: self.vault.fold(p, label="conc.txt"), payloads))
        stats = self.vault.stats()
        self.assertEqual(stats["folds_count"], 8, "concurrent folds lost ledger updates")
        self.assertEqual(stats["slots_stored"], 8)

    def test_cold_cache_with_negative_payoff_does_not_compact(self) -> None:
        sched = CacheAwareScheduler("anthropic-sonnet")
        decision = sched.evaluate(
            active_context_tokens=20_000,
            reclaimable_tokens=300,
            elapsed_seconds=400.0,
            expected_remaining_turns=2,
            compaction_overhead_tokens=5_000,
        )
        self.assertEqual(decision.action, "NO_BLOAT")
        self.assertLessEqual(decision.projected_net_savings_usd, 0.0)

    def test_mcp_advertises_instructions_and_prune(self) -> None:
        srv = UnbloatMCPServer(vault=self.vault)
        init = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init is not None
        self.assertIn("unbloat_fold", init["result"]["instructions"])
        tools = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools is not None
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("unbloat_prune", names)

    def test_bundled_skill_copy_matches_src(self) -> None:
        # The standalone skill ships its own copy of the package; drift between the two
        # is how a "fixed" bug silently survives in the installed skill.
        src = ROOT / "src" / "unbloat"
        bundled = ROOT / "skills" / "unbloat" / "scripts" / "unbloat"
        for name in ["cli.py", "mcp_server.py", "parser.py", "scheduler.py", "tokenizer.py", "vault.py", "__init__.py"]:
            self.assertEqual(
                (src / name).read_bytes(),
                (bundled / name).read_bytes(),
                f"{name} differs between src/ and the bundled skill copy",
            )

    def test_reread_emits_delta_digest_and_stays_lossless(self) -> None:
        base = "\n".join(f"def fn_{i}_{chr(97 + i % 26)}(x):\n    return x + {i}\n" for i in range(90))
        first = self.vault.fold(base, label="mod.py")
        self.assertTrue(first.folded)
        edited = base.replace("return x + 7", "return x + 777")
        second = self.vault.fold(edited, label="mod.py")
        self.assertTrue(second.folded)
        self.assertIn("Changed vs", second.rendered)
        self.assertLess(second.emitted_tokens, first.emitted_tokens)
        # lossless: the edited line is retrievable verbatim from the new slot
        self.assertIn("return x + 777", self.vault.unfold(second.slot_id, start_line=1, end_line=400))
        # ...and the original line from the first slot
        self.assertIn("return x + 7", self.vault.unfold(first.slot_id, start_line=1, end_line=400))

    def test_first_fold_of_a_label_is_not_a_delta(self) -> None:
        payload = self._big_payload("fresh")
        res = self.vault.fold(payload, label="fresh.txt")
        self.assertNotIn("Changed vs", res.rendered)

    def test_budget_tokens_shrinks_the_digest(self) -> None:
        payload = "\n".join(f"def handler_{chr(97 + i % 26)}_{i}_op(event):\n    return event + {i}" for i in range(200))
        tight = self.vault.fold(payload, label="big.py", budget_tokens=180)
        roomy = self.vault.fold(payload + "\n# variant", label="big2.py")
        self.assertLessEqual(tight.emitted_tokens, 180)
        self.assertLess(tight.emitted_tokens, roomy.emitted_tokens)
        # an impossible budget is reported as a floor, never silently ignored
        tiny = self.vault.fold(payload + "\n# tiny", label="big3.py", budget_tokens=40)
        self.assertTrue(tiny.emitted_tokens <= 40 or "budget 40 exceeded" in tiny.rendered)

    def test_board_delta_view_is_smaller_than_full_state(self) -> None:
        v1 = "\n".join(f"line {i}" for i in range(80))
        v2 = v1.replace("line 40", "line 40 CHANGED")
        self.vault.board_set("spec", v1, note="v1")
        self.vault.board_set("spec", v2, note="v2")
        delta = self.vault.board_get("spec", since_version=1)
        full = self.vault.board_get("spec")
        self.assertIn("DELTA v1 -> v2", delta)
        self.assertIn("+line 40 CHANGED", delta)
        self.assertLess(count_tokens(delta), count_tokens(full))
        # an unavailable generation falls back to the full state, never a wrong diff
        self.assertIn("FULL STATE", self.vault.board_get("spec", since_version=1 - 1))

    def test_json_collection_outlier_is_surfaced(self) -> None:
        sys.path.insert(0, str(ROOT / "benchmarks"))
        from datasets.workloads import make_json_cluster_manifest
        from unbloat.parser import build_structural_digest

        payload = make_json_cluster_manifest(31)
        digest = build_structural_digest(payload, source_hint="mesh.json", max_outline_items=26)
        text = "\n".join(digest.summary_lines)
        self.assertIn("OUTLIER", text)
        self.assertIn("svc_mesh_node_31", text)
        self.assertIn("fail_open=true", text)
        # the outlier report must be a small fraction of the payload it replaces
        self.assertLess(count_tokens(text), count_tokens(payload) // 5)

    def test_cli_roundtrip(self) -> None:
        sample = Path(self.tmp.name) / "sample.md"
        sample.write_text(
            "\n".join([f"# Section {i}\nDetailed content paragraph {i} with numbers {i * 17}.\n" for i in range(35)]),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-m", "unbloat.cli", "--dir", self.tmp.name, "fold", str(sample)],
            cwd=str(ROOT / "src"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[UNBLOAT:s_", proc.stdout)

    def test_txt_label_containing_python_uses_ast_digest(self) -> None:
        code = "\n".join([
            "import os",
            "from pathlib import Path",
            "MAX_LIMIT: int = 250_000",
            "class Worker:",
            "    def run(self) -> int:",
            "        return MAX_LIMIT",
            "def helper(x: int) -> int:",
            "    return x + 1",
        ])
        self.assertEqual(detect_content_type(code, source_hint="code.txt"), "python")
        digest = build_structural_digest(code, source_hint="code.txt")
        self.assertEqual(digest.content_type, "python")
        text = "\n".join(digest.summary_lines)
        self.assertIn("MAX_LIMIT: int = 250_000", text)
        self.assertIn("def helper", text)
        # Markdown docs with inline code snippets remain documents
        self.assertEqual(detect_content_type("# Title\n\n" + code, source_hint="notes.md"), "document")

    def test_score_rejects_numeric_prefix_false_positive(self) -> None:
        sys.path.insert(0, str(ROOT / "benchmarks"))
        import live_multi_model as lmm

        task = lmm.Task("code.divisor", "q", "DIVISOR=1000", 160)
        self.assertEqual(lmm._score("DIVISOR=10000@L?", task), (False, False))
        self.assertEqual(lmm._score("DIVISOR=1000@L160", task), (True, True))
        self.assertEqual(lmm._score("DIVISOR=1_000@L160", task), (True, True))
        pct_task = lmm.Task("log.saturation", "q", "96%", 268)
        self.assertEqual(lmm._score("96%@L268", pct_task), (True, True))
        code_task = lmm.Task("log.deadlock_code", "q", "40P01", 194)
        self.assertEqual(lmm._score("PG_DEADLOCK_40P01@L194", code_task), (True, True))
        self.assertEqual(lmm._score("40P01@L194", code_task), (True, True))
        self.assertEqual(lmm._score("40P010@L194", code_task), (False, True))

    def test_python_digest_collapses_numbered_siblings(self) -> None:
        sys.path.insert(0, str(ROOT / "benchmarks"))
        from datasets.workloads import make_python_billing_module

        payload = make_python_billing_module()
        digest = build_structural_digest(payload, source_hint="billing.py")
        text = "\n".join(digest.summary_lines)
        self.assertIn("8x def validate_ledger_partition_{1..8}", text)
        self.assertIn("4x def format_audit_digest_{1..4}", text)
        self.assertIn("MAX_REBATE_CAP_CENTS", text)
        self.assertIn("compute_tiered_rebate", text)
        self.assertLess(count_tokens(text), 300)

    def test_table_and_pdf_digests(self) -> None:
        csv_lines = ["service,region,status,latency_ms"]
        for i in range(1, 25):
            status = "DEGRADED" if i == 17 else "OK"
            csv_lines.append(f"svc_{i:02d},us-east-1,{status},{10 + i}")
        csv_text = "\n".join(csv_lines)
        self.assertEqual(detect_content_type(csv_text, source_hint="metrics.csv"), "table")
        td = build_structural_digest(csv_text, source_hint="metrics.csv")
        t_out = "\n".join(td.summary_lines)
        self.assertIn("24 rows x 4 cols", t_out)
        self.assertIn("OUTLIER [L18]", t_out)
        self.assertIn("DEGRADED", t_out)

        md_table = "\n".join(
            ["| id | env | active |", "| --- | --- | --- |"]
            + [f"| r{i} | prod | {'false' if i == 9 else 'true'} |" for i in range(1, 15)]
        )
        self.assertEqual(detect_content_type(md_table), "table")

        pdf_ff = "Executive Summary\nLine A\fArchitecture Details\nLine B\fAppendix\nLine C"
        self.assertEqual(detect_content_type(pdf_ff, source_hint="report.txt"), "pdf")
        pd = build_structural_digest(pdf_ff, source_hint="report.txt")
        p_out = "\n".join(pd.summary_lines)
        self.assertIn("3 pages", p_out)
        self.assertIn("[P1 ", p_out)
        self.assertIn("[P2 ", p_out)
        self.assertIn("Architecture Details", p_out)

        pdf_mk = "--- Page 1 ---\nIntro text\n--- Page 2 ---\nFindings\nMore text"
        self.assertEqual(detect_content_type(pdf_mk), "pdf")

    def test_board_multigeneration_delta(self) -> None:
        base_lines = [f"Section {i}: steady specification line content for testing." for i in range(1, 35)]
        for v in range(1, 6):
            lines = list(base_lines)
            lines[v] = f"Section {v + 1}: updated in v{v} with new wording."
            self.vault.board_set("spec", "\n".join(lines), note=f"rev {v}")

        # v2, v3, v4 should all produce deltas against v5 (last 3 prior generations retained)
        for old_v in (2, 3, 4):
            d = self.vault.board_get("spec", since_version=old_v)
            self.assertIn(f"DELTA v{old_v} -> v5", d)
        # v1 is older than the 3-snapshot window -> full state with clear range note
        old = self.vault.board_get("spec", since_version=1)
        self.assertIn("FULL STATE (delta available for v2..v4)", old)

    def test_auto_prune_enforces_max_vault_bytes(self) -> None:
        v = UnbloatVault(root_dir=tempfile.mkdtemp(), min_fold_tokens=50, max_vault_bytes=40_000)
        r1 = v.fold(self._big_payload("one"), label="one.txt")
        r2 = v.fold(self._big_payload("two"), label="two.txt")
        r3 = v.fold(self._big_payload("three"), label="three.txt")
        self.assertTrue(r1.folded and r2.folded and r3.folded)
        # Newest slot must always survive auto-prune, and oldest should have been evicted
        self.assertIn(r3.slot_id, {s["slot_id"] for s in v.list_slots()})
        self.assertGreater(r2.auto_pruned + r3.auto_pruned, 0)
        self.assertLessEqual(v.stats()["vault_bytes"], 40_000)

    def test_budget_tool_and_8k_small_context_fit(self) -> None:
        sys.path.insert(0, str(ROOT / "benchmarks"))
        from datasets.workloads import (
            make_json_cluster_manifest,
            make_microservice_log,
            make_python_billing_module,
        )

        # Fold 3 realistic bulky artifacts (~22k+ raw tokens total) into an 8,192-token window
        f_log = self.vault.fold(make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96), label="app.log")
        f_code = self.vault.fold(make_python_billing_module(), label="billing.py")
        f_json = self.vault.fold(make_json_cluster_manifest(31), label="mesh.json")
        total_raw = f_log.raw_tokens + f_code.raw_tokens + f_json.raw_tokens
        total_digest = f_log.emitted_tokens + f_code.emitted_tokens + f_json.emitted_tokens
        self.assertGreater(total_raw, 18_000)
        self.assertLess(total_digest, 2_000)

        b_ok = self.vault.budget(window_tokens=8192, used_tokens=total_digest + 500)
        self.assertEqual(b_ok["status"], "OK")
        self.assertEqual(b_ok["recommended_action"], "continue")
        self.assertGreater(b_ok["remaining_tokens"], 5_000)

        b_crit = self.vault.budget(window_tokens=8192, used_tokens=7700)
        self.assertEqual(b_crit["status"], "CRITICAL")
        self.assertEqual(b_crit["recommended_action"], "checkpoint_now")

        srv = UnbloatMCPServer(vault=self.vault)
        resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "unbloat_budget", "arguments": {"window_tokens": 8192, "used_tokens": 5500}},
        })
        assert resp is not None
        parsed = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(parsed["status"], "CAUTION")
        self.assertEqual(parsed["recommended_action"], "fold_new_outputs")


if __name__ == "__main__":
    unittest.main()
