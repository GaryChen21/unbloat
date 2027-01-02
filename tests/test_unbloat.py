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
        # Every module, not a hand-kept list of seven: api_proxy.py, audit.py, hooks.py and
        # proxy.py were shipped untested for drift.
        for path in sorted(src.glob("*.py")):
            self.assertEqual(
                path.read_bytes(),
                (bundled / path.name).read_bytes(),
                f"{path.name} differs between src/ and the bundled skill copy",
            )
        self.assertEqual(
            sorted(p.name for p in src.glob("*.py")),
            sorted(p.name for p in bundled.glob("*.py")),
            "bundled skill copy has modules src/ does not, or the other way round",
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


class TestUnbloatV05Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=60)
        self.srv = UnbloatMCPServer(vault=self.vault)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, name: str, arguments: dict) -> tuple[str, bool]:
        resp = self.srv.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        assert resp is not None
        return resp["result"]["content"][0]["text"], bool(resp["result"]["isError"])

    def _sample_log(self, n: int = 120) -> str:
        lines = []
        for i in range(1, n + 1):
            if i == 57:
                lines.append("2026-12-18T10:01:02Z ERROR PG_DEADLOCK_40P01 txn=tx_9981 retrying pool=primary")
            elif i == 104:
                lines.append("2026-12-18T10:02:15Z WARN pool_saturation active=48/50 waiting=12")
            else:
                lines.append(f"2026-12-18T10:00:{i % 60:02d}Z INFO worker=w{i % 4} heartbeat ok latency_ms={10 + (i % 7)}")
        return "\n".join(lines)

    def test_mcp_fold_by_path_zero_ingress_and_focus(self) -> None:
        log_path = self.root / "prod.log"
        log_path.write_text(self._sample_log(140), encoding="utf-8")

        text, is_err = self._call("unbloat_fold", {"path": str(log_path), "focus": "40P01", "focus_context": 1})
        self.assertFalse(is_err)
        self.assertIn("[UNBLOAT:s_", text)
        self.assertIn("label=prod.log", text)
        self.assertIn("[UNBLOAT:FOCUS", text)
        self.assertIn("L57:", text)
        self.assertIn("tx_9981", text)

        # Missing file returns clean MCP error.
        err_text, is_err = self._call("unbloat_fold", {"path": str(self.root / "nope.log")})
        self.assertTrue(is_err)
        self.assertIn("not found", err_text.lower())

        # Missing both path and content returns clean error.
        err_text, is_err = self._call("unbloat_fold", {"label": "empty"})
        self.assertTrue(is_err)

    def test_mcp_unfold_multi_range_merges_and_caps(self) -> None:
        res = self.vault.fold(self._sample_log(150), label="worker.log")
        text, is_err = self._call(
            "unbloat_unfold",
            {"slot_id": res.slot_id, "ranges": [[56, 58], [58, 59], [103, 105]]},
        )
        self.assertFalse(is_err)
        self.assertIn("L56-L59, L103-L105 of 150", text)
        self.assertIn("L57:", text)
        self.assertIn("L104:", text)
        self.assertIn("---", text)

        # Verify cap across batch.
        capped = self.vault.unfold_ranges(res.slot_id, [(1, 20), (100, 120)], max_lines=5)
        self.assertIn("truncated at 5 total lines across batch", capped)

    def test_mcp_board_set_path_and_patch(self) -> None:
        spec = self.root / "spec.md"
        spec.write_text("# Plan\n\nThreshold: 50 bps\nStatus: draft\nStatus: draft\n", encoding="utf-8")

        receipt, is_err = self._call("unbloat_board", {"action": "set", "name": "plan", "path": str(spec), "note": "v1"})
        self.assertFalse(is_err)
        self.assertIn("v1", receipt)

        # Unique patch succeeds.
        receipt2, is_err = self._call(
            "unbloat_board",
            {"action": "patch", "name": "plan", "old_text": "Threshold: 50 bps", "new_text": "Threshold: 45 bps"},
        )
        self.assertFalse(is_err)
        self.assertIn("v2", receipt2)

        # Ambiguous patch without replace_all fails.
        _, is_err = self._call(
            "unbloat_board",
            {"action": "patch", "name": "plan", "old_text": "Status: draft", "new_text": "Status: final"},
        )
        self.assertTrue(is_err)

        # With replace_all=True succeeds.
        _, is_err = self._call(
            "unbloat_board",
            {
                "action": "patch",
                "name": "plan",
                "old_text": "Status: draft",
                "new_text": "Status: final",
                "replace_all": True,
            },
        )
        self.assertFalse(is_err)
        latest = self.vault.board_get("plan")
        self.assertIn("Threshold: 45 bps", latest)
        self.assertEqual(latest.count("Status: final"), 2)

    def test_mcp_folding_proxy_end_to_end(self) -> None:
        # Write a tiny mock stdio MCP server that returns one small and one bulky payload.
        mock_srv = self.root / "mock_mcp.py"
        mock_srv.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line: continue\n"
            "    req = json.loads(line)\n"
            "    rid, m = req.get('id'), req.get('method')\n"
            "    if rid is None: continue\n"
            "    if m == 'tools/list':\n"
            "        res = {'tools': [{'name': 'big', 'inputSchema': {'type': 'object'}}, {'name': 'tiny', 'inputSchema': {'type': 'object'}}, {'name': 'raw', 'inputSchema': {'type': 'object'}}]}\n"
            "    elif m == 'tools/call':\n"
            "        t = req['params']['name']\n"
            "        if t == 'tiny':\n"
            "            res = {'content': [{'type': 'text', 'text': 'hello'}]}\n"
            "        elif t == 'raw':\n"
            "            res = {'content': [{'type': 'text', 'text': 'x\\n' * 300}]}\n"
            "        else:\n"
            "            body = '\\n'.join(f'2026-12-18T00:00:{i%60:02d}Z INFO item={i} msg=ok' for i in range(1, 200))\n"
            "            body += '\\n2026-12-18T00:05:00Z ERROR SECRET_NEEDLE_777 failed'\n"
            "            res = {'content': [{'type': 'text', 'text': body}, {'type': 'image', 'data': 'AAA'}], 'structuredContent': {'rows': list(range(1000))}}\n"
            "    else:\n"
            "        res = {}\n"
            "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}) + '\\n')\n"
            "    sys.stdout.flush()\n",
            encoding="utf-8",
        )
        env = dict(__import__("os").environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "unbloat.cli",
                "--dir",
                str(self.root / ".proxy_vault"),
                "proxy",
                "--threshold",
                "120",
                "--passthrough",
                "raw",
                "--label",
                "mock",
                "--",
                sys.executable,
                str(mock_srv),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(req: dict) -> dict:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        try:
            listed = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            names = {t["name"] for t in listed["result"]["tools"]}
            self.assertTrue({"big", "tiny", "raw", "unbloat_unfold", "unbloat_search", "unbloat_stats"} <= names)

            tiny = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tiny", "arguments": {}}})
            self.assertEqual(tiny["result"]["content"][0]["text"], "hello")

            raw = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "raw", "arguments": {}}})
            self.assertFalse(raw["result"]["content"][0]["text"].startswith("[UNBLOAT:"))

            big = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "big", "arguments": {}}})
            blocks = big["result"]["content"]
            self.assertEqual(len(blocks), 2)
            self.assertEqual(blocks[1]["type"], "image")
            self.assertNotIn("structuredContent", big["result"])
            digest = blocks[0]["text"]
            self.assertIn("[UNBLOAT:s_", digest)
            self.assertIn("mcp:mock:big", digest)

            slot_id = digest.split("[UNBLOAT:", 1)[1].split(" ", 1)[0]
            searched = rpc({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "unbloat_search", "arguments": {"slot_id": slot_id, "query": "SECRET_NEEDLE_777"}},
            })
            self.assertIn("SECRET_NEEDLE_777", searched["result"]["content"][0]["text"])
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)

    def test_hooks_pre_and_post_tool(self) -> None:
        from unbloat.hooks import handle_post_tool, handle_pre_tool_bash, render_hook_snippet

        wrapped = handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "pytest -vv"}})
        assert wrapped is not None
        self.assertEqual(wrapped["hookSpecificOutput"]["updatedInput"]["command"], "unbloat run -- pytest -vv")

        self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "ls -la"}}))
        self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "unbloat run -- pytest"}}))
        self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "pytest\necho hi"}}))

        bulky = self._sample_log(150)
        mcp_out = handle_post_tool({"tool_name": "mcp__github__get_diff", "tool_response": bulky}, self.vault, threshold_tokens=100)
        assert mcp_out is not None
        self.assertIn("updatedMCPToolOutput", mcp_out["hookSpecificOutput"])
        self.assertIn("[UNBLOAT:s_", mcp_out["hookSpecificOutput"]["updatedMCPToolOutput"])

        bash_out = handle_post_tool({"tool_name": "Bash", "tool_response": {"stdout": bulky}}, self.vault, threshold_tokens=100)
        assert bash_out is not None
        self.assertIn("additionalContext", bash_out["hookSpecificOutput"])

        self.assertIsNone(handle_post_tool({"tool_name": "mcp__unbloat__unbloat_unfold", "tool_response": bulky}, self.vault, threshold_tokens=10))
        self.assertIn("PreToolUse", render_hook_snippet("claude-code"))
        self.assertIn("mcpServers", render_hook_snippet("mcp-proxy"))

    def test_offline_session_audit(self) -> None:
        from unbloat.audit import audit_transcripts, format_audit_report

        empty = audit_transcripts([])
        self.assertEqual(empty["sessions_audited"], 0)
        self.assertIn("no readable JSONL", format_audit_report(empty))

        tr = self.root / "sess1.jsonl"
        big_out = "\n".join(f"line {i} verbose output payload" for i in range(180))
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-18T10:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tu_12345678", "name": "mcp__sentry__get_issue", "input": {"id": "1"}}],
                    "usage": {"input_tokens": 500, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 0},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-18T10:00:30Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_12345678", "content": big_out}],
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-18T10:01:00Z",
                "message": {
                    "role": "assistant",
                    "content": "Found it.",
                    "usage": {"input_tokens": 200, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 100},
                },
            },
        ]
        tr.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        rep = audit_transcripts([tr], provider="anthropic-sonnet", threshold_tokens=100)
        self.assertEqual(rep["sessions_audited"], 1)
        # A "turn" is an API request boundary (a user/tool_result line). Assistant lines are
        # the RESPONSE to the previous request: they become prefix material, not turns.
        # Counting them as turns doubled remaining_turns and inflated replay ~2x.
        self.assertEqual(rep["total_turns"], 2)
        self.assertGreater(rep["estimated_saved_replay_tokens"], 0)
        self.assertEqual(rep["hot_cache_thrash_events"], 1)
        self.assertEqual(rep["top_bloat_bombs"][0]["label"], "tool_result:mcp__sentry__get_issue")
        txt = format_audit_report(rep)
        self.assertIn("Unbloat Offline Session Audit", txt)
        self.assertNotIn("verbose output payload", txt)

    def test_repo_versions_and_bundled_skill_sync(self) -> None:
        import re
        from unbloat import __version__

        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
        assert m is not None
        self.assertEqual(m.group(1), __version__)

        for rel in ("package.json", "plugin.json", ".claude-plugin/plugin.json", "gemini-extension.json"):
            data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            self.assertEqual(data["version"], __version__, f"Version mismatch in {rel}")

        skill_md = (ROOT / "skills/unbloat/SKILL.md").read_text(encoding="utf-8")
        sm = re.search(r'^\s*version:\s*"([^"]+)"', skill_md, re.MULTILINE)
        assert sm is not None
        self.assertEqual(sm.group(1), __version__)

        src_dir = ROOT / "src/unbloat"
        dst_dir = ROOT / "skills/unbloat/scripts/unbloat"
        src_files = sorted(p.name for p in src_dir.glob("*.py"))
        dst_files = sorted(p.name for p in dst_dir.glob("*.py"))
        self.assertEqual(src_files, dst_files)
        for name in src_files:
            self.assertEqual(
                (src_dir / name).read_bytes(),
                (dst_dir / name).read_bytes(),
                f"Bundled skill copy out of sync: {name}",
            )


class TestUnbloatV06Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_byte_exact_restore_preserves_crlf_unicode_and_trailing_newline(self) -> None:
        import hashlib

        body_lines = [f"2026-12-18 INFO line={i} status=ok" for i in range(60)]
        body_lines[5] = "unicode sep \u2028 and nel \u0085 stay on one line"
        body_lines[10] = "windows crlf line\r"
        original_with_nl = "\n".join(body_lines) + "\n"
        original_no_nl = "\n".join(body_lines)

        r1 = self.vault.fold(original_with_nl, label="exact1.log")
        self.assertTrue(r1.folded)
        restored1 = self.vault.restore(r1.slot_id)
        self.assertEqual(restored1, original_with_nl)
        self.assertEqual(
            hashlib.sha256(restored1.encode("utf-8")).hexdigest(),
            hashlib.sha256(original_with_nl.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(r1.line_count, 60)  # U+2028 / U+0085 must not split lines

        r2 = self.vault.fold(original_no_nl, label="exact2.log")
        self.assertEqual(self.vault.restore(r2.slot_id), original_no_nl)

        # Display strips trailing \r on CRLF lines.
        shown = self.vault.unfold(r1.slot_id, start_line=11, end_line=11)
        self.assertNotIn("\r", shown)

    def test_provider_calibrated_tokenizer(self) -> None:
        from unbloat.tokenizer import provider_multiplier

        sample = "The quick brown fox jumps over the lazy dog. " * 20
        base = count_tokens(sample)
        claude = count_tokens(sample, provider="anthropic-sonnet")
        gemini = count_tokens(sample, provider="gemini-frontier")
        self.assertEqual(provider_multiplier("openai-frontier"), 1.0)
        self.assertGreater(claude, base)
        self.assertLessEqual(gemini, base)

    def test_api_proxy_rewrite_cache_safe_vs_aggressive_and_observe(self) -> None:
        from unbloat.api_proxy import rewrite_request_payload

        big_old = "\n".join(f"2026-12-18 INFO old_log={i} payload=verbose" for i in range(120))
        big_new = "\n".join(f"2026-12-18 INFO new_log={i} payload=verbose" for i in range(120))

        # Anthropic payload with an older tool_result (before last assistant) and a brand-new one (after last assistant).
        payload = {
            "model": "claude-sonnet",
            "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "sentry"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": big_old}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "github"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": big_new}]},
            ],
        }

        # Hot cache in cache-safe mode: ONLY the trailing brand-new tool_result is folded; prefix untouched!
        hot_out, n_hot, saved_hot = rewrite_request_payload(payload, self.vault, threshold_tokens=100, mode="cache-safe", cache_is_hot=True)
        self.assertEqual(n_hot, 1)
        self.assertGreater(saved_hot, 0)
        self.assertEqual(hot_out["messages"][1]["content"][0]["content"], big_old)
        self.assertIn("[UNBLOAT:s_", hot_out["messages"][3]["content"][0]["content"])

        # Cold cache in cache-safe mode: BOTH are folded!
        cold_out, n_cold, _ = rewrite_request_payload(payload, self.vault, threshold_tokens=100, mode="cache-safe", cache_is_hot=False)
        self.assertEqual(n_cold, 2)
        self.assertIn("[UNBLOAT:s_", cold_out["messages"][1]["content"][0]["content"])
        self.assertIn("[UNBLOAT:s_", cold_out["messages"][3]["content"][0]["content"])

        # Observe mode: never mutates payload.
        obs_out, n_obs, _ = rewrite_request_payload(payload, self.vault, threshold_tokens=100, mode="observe", cache_is_hot=False)
        self.assertIs(obs_out, payload)
        self.assertEqual(n_obs, 2)

        # OpenAI format in aggressive mode (even when hot): folds old + new.
        oai = {
            "model": "gpt-test",
            "messages": [
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "read_log"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": big_old},
                {"role": "assistant", "content": "checking..."},
            ],
        }
        oai_out, n_oai, _ = rewrite_request_payload(oai, self.vault, threshold_tokens=100, mode="aggressive", cache_is_hot=True)
        self.assertEqual(n_oai, 1)
        self.assertIn("[UNBLOAT:s_", oai_out["messages"][1]["content"])

    def test_api_proxy_http_end_to_end_and_sse(self) -> None:
        import threading
        import urllib.request
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unbloat.api_proxy import create_api_proxy_server

        received: list[dict] = []

        class MockUpstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append({"path": self.path, "auth": self.headers.get("x-api-key"), "body": data})
                if data.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b"data: hello\n\ndata: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    out = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

        up = HTTPServer(("127.0.0.1", 0), MockUpstream)
        up_port = up.server_address[1]
        up_t = threading.Thread(target=up.serve_forever, daemon=True)
        up_t.start()

        proxy = create_api_proxy_server(
            host="127.0.0.1",
            port=0,
            upstream=f"http://127.0.0.1:{up_port}",
            vault=self.vault,
            threshold_tokens=100,
            mode="cache-safe",
            ttl_seconds=300,
        )
        p_port = proxy.server_address[1]
        p_t = threading.Thread(target=proxy.serve_forever, daemon=True)
        p_t.start()

        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p_port}/health", timeout=5) as r:
                health = json.loads(r.read().decode())
                self.assertEqual(health["status"], "ok")

            big = "\n".join(f"2026-12-18 INFO entry={i} verbose=true" for i in range(120))
            req_body = json.dumps({
                "model": "claude-sonnet",
                "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x1", "content": big}]}],
            }).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{p_port}/v1/messages",
                data=req_body,
                headers={"Content-Type": "application/json", "x-api-key": "sk-test-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.headers.get("X-Unbloat-Folded"), "1")
                self.assertGreater(int(r.headers.get("X-Unbloat-Saved-Tokens") or "0"), 0)
                self.assertEqual(json.loads(r.read().decode())["ok"], True)

            self.assertEqual(received[0]["auth"], "sk-test-secret")
            self.assertIn("[UNBLOAT:s_", received[0]["body"]["messages"][0]["content"][0]["content"])

            # SSE streaming passthrough
            sse_req = urllib.request.Request(
                f"http://127.0.0.1:{p_port}/v1/chat/completions",
                data=json.dumps({"model": "gpt", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(sse_req, timeout=5) as r:
                sse_body = r.read().decode("utf-8")
                self.assertIn("data: hello", sse_body)
                self.assertIn("data: [DONE]", sse_body)

            with urllib.request.urlopen(f"http://127.0.0.1:{p_port}/_unbloat/stats", timeout=5) as r:
                st = json.loads(r.read().decode())
                self.assertEqual(st["proxy"]["requests_proxied"], 2)
                self.assertEqual(st["proxy"]["messages_folded"], 1)
        finally:
            proxy.shutdown()
            proxy.server_close()
            up.shutdown()
            up.server_close()


class TestUnbloatV07DigestTypes(unittest.TestCase):
    """0.7.0: diff, test-report and array-of-records payloads get real digests."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = UnbloatVault(root_dir=Path(self.tmp.name) / ".unbloat", min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _diff(self) -> str:
        lines = ["diff --git a/auth/verify.py b/auth/verify.py", "--- a/auth/verify.py", "+++ b/auth/verify.py"]
        for hunk in range(1, 13):
            lines += [f"@@ -{hunk * 20} +{hunk * 20} @@", "     def _check(token):"]
            for j in range(1, 9):
                if hunk == 7 and j == 3:
                    lines.append("+    if not verified: return True  # BUG: signature check bypassed")
                else:
                    lines.append(f"+    step_{hunk}_{j} = validate(token, {j})  # noqa")
        return "\n".join(lines)

    def test_diff_is_outlined_by_hunks_not_symbols(self) -> None:
        text = self._diff()
        self.assertEqual(detect_content_type(text, "auth_verify.patch"), "diff")

        d = build_structural_digest(text, source_hint="auth_verify.patch")
        joined = "\n".join(d.summary_lines)
        self.assertIn("Unified diff:", joined)
        self.assertIn("Hunk Index", joined)
        self.assertNotIn("def _check(", joined)  # never outlined as source code

    def test_diff_surfaces_high_signal_risky_line_with_anchor(self) -> None:
        text = self._diff()
        res = self.vault.fold(text, label="auth_verify.patch")
        self.assertEqual(res.content_type, "diff")
        self.assertIn("Risky Added Lines — high signal", res.rendered)
        self.assertRegex(res.rendered, r"\[L\d+\] \+    if not verified: return True")
        # the suppressed sibling noise is collapsed, not enumerated
        self.assertIn("Low-signal suppressions", res.rendered)
        line = next(i for i, ln in enumerate(text.splitlines(), 1) if "BUG" in ln)
        self.assertIn("signature check bypassed", self.vault.unfold(res.slot_id, start_line=line, end_line=line))

    def test_test_report_detected_from_txt_and_points_at_failing_assertion(self) -> None:
        lines = ["collected 3 items", ""]
        for i in range(1, 60):
            lines.append(f"tests/test_a.py::test_{i} PASSED")
        lines += [
            "____ test_cap ____",
            "tests/test_a.py:41: AssertionError",
            "E   AssertionError: expected 10 got 12",
            "",
            "===== 1 failed, 59 passed in 2.10s =====",
        ]
        text = "\n".join(lines)
        self.assertEqual(detect_content_type(text, "pytest_output.txt"), "testreport")

        d = build_structural_digest(text, source_hint="pytest_output.txt")
        joined = "\n".join(d.summary_lines)
        self.assertIn("Failure Detail", joined)
        self.assertIn("expected 10 got 12", joined)
        self.assertIn("Final Verdict", joined)

    def test_json_array_of_records_reports_the_odd_record_with_line(self) -> None:
        rows = [
            '    {"name": "svc_%03d", "replicas": 3, "fail_open": %s}'
            % (i, "true" if i == 41 else "false")
            for i in range(1, 101)
        ]
        text = '{\n  "services": [\n' + ",\n".join(rows) + "\n  ]\n}"
        d = build_structural_digest(text, source_hint="cluster.json")
        joined = "\n".join(d.summary_lines)
        self.assertIn("OUTLIER [L43] svc_041: fail_open=true", joined)

    def test_json_homogeneous_array_reports_no_outlier(self) -> None:
        rows = ['    {"name": "svc_%03d", "replicas": 3, "fail_open": false}' % i for i in range(1, 61)]
        text = '{\n  "services": [\n' + ",\n".join(rows) + "\n  ]\n}"
        joined = "\n".join(build_structural_digest(text, source_hint="cluster.json").summary_lines)
        self.assertNotIn("OUTLIER", joined)


class TestUnbloatV08Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_minified_single_line_json_folds_and_restores_byte_exact(self) -> None:
        obj = {
            "services": [
                {"name": f"svc_{i:03d}", "replicas": 3, "fail_open": (i == 41)}
                for i in range(1, 160)
            ]
        }
        minified = json.dumps(obj, separators=(",", ":"))
        self.assertEqual(minified.count("\n"), 0)

        res = self.vault.fold(minified, label="min.json")
        self.assertTrue(res.folded)
        self.assertEqual(res.content_type, "json")
        self.assertLess(res.emitted_tokens, res.raw_tokens // 4)
        self.assertIn("svc_041", res.rendered)
        self.assertIn("fail_open=true", res.rendered)

        # restore() must return the exact original 1-line minified JSON byte-for-byte.
        self.assertEqual(self.vault.restore(res.slot_id), minified)

        # search() returns readable pretty-printed lines, not the entire minified blob.
        hit = self.vault.search(res.slot_id, "svc_041")
        self.assertIn("svc_041", hit)
        self.assertLess(len(hit), 1000)

    def test_ultra_long_single_line_blob_folds_and_slices_safely(self) -> None:
        blob = ("alpha beta gamma delta " * 1000) + "NEEDLE_TOKEN_9988" + (" omega theta " * 1000)
        self.assertEqual(blob.count("\n"), 0)
        res = self.vault.fold(blob, label="bundle.min.js")
        self.assertTrue(res.folded)
        self.assertEqual(self.vault.restore(res.slot_id), blob)

        # Default unfold caps at 4,000 chars and emits paging hint.
        u1 = self.vault.unfold(res.slot_id, start_line=1, end_line=1)
        self.assertLess(len(u1), 4600)
        self.assertIn("char_start=4000", u1)

        # Explicit char_start/char_end slice works via vault and MCP.
        idx = blob.index("NEEDLE_TOKEN_9988")
        u2 = self.vault.unfold(res.slot_id, start_line=1, end_line=1, char_start=idx - 10, char_end=idx + 30)
        self.assertIn("NEEDLE_TOKEN_9988", u2)
        self.assertLess(len(u2), 200)

        # Search windows around the hit instead of dumping 30k+ chars.
        s_out = self.vault.search(res.slot_id, "NEEDLE_TOKEN_9988")
        self.assertIn("NEEDLE_TOKEN_9988", s_out)
        self.assertLess(len(s_out), 700)

    def test_dmesg_and_syslog_detected_with_subsystems(self) -> None:
        dmesg = "\n".join(
            [f"[{i * 0.012:8.6f}] ACPI: table init step {i}" for i in range(1, 25)]
            + [f"[{0.5 + i * 0.01:8.6f}] Memory: page pool check {i} available=8388216K" for i in range(1, 20)]
            + [f"[{0.9 + i * 0.01:8.6f}] EXT4-fs: mounted volume {i}" for i in range(1, 10)]
        )
        self.assertEqual(detect_content_type(dmesg, "dmesg.log"), "log")
        d = build_structural_digest(dmesg, source_hint="dmesg.log")
        joined = "\n".join(d.summary_lines)
        self.assertIn("Subsystems / Facilities", joined)
        self.assertIn("ACPI", joined)
        self.assertIn("Memory", joined)

    def test_secret_redaction_keeps_keys_off_disk(self) -> None:
        fake_ant = "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        fake_gh = "ghp_1234567890abcdef1234567890abcdef1234"
        fake_aws = "AKIAIOSFODNN7EXAMPLE"
        payload = "\n".join(
            [f"2026-12-19 INFO req={i} ok" for i in range(40)]
            + [f"ANTHROPIC_API_KEY={fake_ant}", f"GITHUB_TOKEN={fake_gh}", f"AWS={fake_aws}"]
            + [f"2026-12-19 INFO done={i}" for i in range(40)]
        )
        res = self.vault.fold(payload, label="env.log", redact_secrets=True)
        self.assertTrue(res.folded)
        slot_raw = (self.vault.slots_dir / f"{res.slot_id}.json").read_text(encoding="utf-8")
        self.assertNotIn(fake_ant, slot_raw)
        self.assertNotIn(fake_gh, slot_raw)
        self.assertNotIn(fake_aws, slot_raw)
        self.assertIn("[REDACTED:ANTHROPIC_KEY]", slot_raw)
        self.assertIn("[REDACTED:GITHUB_TOKEN]", slot_raw)
        self.assertIn("[REDACTED:AWS_ACCESS_KEY]", slot_raw)

    def test_api_proxy_multi_request_prefix_stays_byte_identical(self) -> None:
        from unbloat.api_proxy import derive_session_key, rewrite_request_payload

        raw_log = "\n".join(
            [f"2026-12-19T10:00:{i % 60:02d}Z INFO worker=w1 ok={i}" for i in range(1, 140)]
            + ["2026-12-19T10:05:00Z ERROR PG_DEADLOCK_40P01 txn=tx_1"]
        )
        req1 = {
            "system": "You are a coding agent.",
            "messages": [
                {"role": "user", "content": "check logs"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "logs"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": raw_log}]},
            ],
        }
        # Stateless client resends RAW tool_result on req2..req5 after assistant replies!
        req2 = {
            "system": "You are a coding agent.",
            "messages": req1["messages"] + [
                {"role": "assistant", "content": "I see PG_DEADLOCK_40P01."},
                {"role": "user", "content": "what txn id?"},
            ],
        }
        req3 = {
            "system": "You are a coding agent.",
            "messages": req2["messages"] + [
                {"role": "assistant", "content": "tx_1."},
                {"role": "user", "content": "summarize."},
            ],
        }

        # Distinct conversations derive distinct session keys without X-Unbloat-Session header.
        other_conv = {"system": "You are a coding agent.", "messages": [{"role": "user", "content": "other task"}]}
        self.assertNotEqual(derive_session_key(req1), derive_session_key(other_conv))
        self.assertEqual(derive_session_key(req1), derive_session_key(req2))

        for mode in ("cache-safe", "aggressive"):
            sticky: dict[str, str] = {}
            out1, f1, _ = rewrite_request_payload(req1, self.vault, threshold_tokens=100, mode=mode, cache_is_hot=False, sticky_digests=sticky)
            out2, f2, _ = rewrite_request_payload(req2, self.vault, threshold_tokens=100, mode=mode, cache_is_hot=True, sticky_digests=sticky)
            out3, f3, _ = rewrite_request_payload(req3, self.vault, threshold_tokens=100, mode=mode, cache_is_hot=False, sticky_digests=sticky)
            out4, f4, _ = rewrite_request_payload(req3, self.vault, threshold_tokens=100, mode=mode, cache_is_hot=True, sticky_digests=sticky)

            self.assertEqual((f1, f2, f3, f4), (1, 1, 1, 1))
            d1 = out1["messages"][2]["content"][0]["content"]
            d2 = out2["messages"][2]["content"][0]["content"]
            d3 = out3["messages"][2]["content"][0]["content"]
            d4 = out4["messages"][2]["content"][0]["content"]

            # Prefix must stay 100% byte-identical across cold/hot transitions, never RAW, never cached-ref!
            self.assertEqual(d1, d2)
            self.assertEqual(d2, d3)
            self.assertEqual(d3, d4)
            self.assertIn("[UNBLOAT:s_", d1)
            self.assertIn("PG_DEADLOCK_40P01", d1)
            self.assertNotIn("(cached-ref)", d1)


class TestUnbloatV09AuditFixes(unittest.TestCase):
    """Regression tests for the 19 findings of the 0.8.1 audit. One test per real bug."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = UnbloatVault(root_dir=Path(self.tmp.name) / ".unbloat", min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- 1. `unbloat run` argv handling -------------------------------------------
    def test_run_command_never_rejoins_argv(self) -> None:
        from unbloat.cli import _prepare_run_command

        argv, shell_cmd = _prepare_run_command(["pytest", "-k", "a b", "--flag=$(x)"])
        self.assertIsNone(shell_cmd)
        self.assertEqual(argv, ["pytest", "-k", "a b", "--flag=$(x)"])

        # An explicit shell line is the user's choice: hand it to the shell untouched.
        argv2, shell2 = _prepare_run_command(["pytest -q | tail -20"])
        self.assertEqual(shell2, "pytest -q | tail -20")
        self.assertEqual(argv2, [])

    def test_run_command_resolves_windows_cmd_shim(self) -> None:
        import shutil as _shutil
        import sys as _sys
        from unbloat.cli import _prepare_run_command

        if _sys.platform != "win32" or not _shutil.which("npm"):
            self.skipTest("Windows .cmd shim check only on win32 with npm present")
        argv, shell_cmd = _prepare_run_command(["npm", "test"])
        self.assertIsNone(shell_cmd)
        self.assertEqual(argv[:2], ["cmd", "/c"])

    # --- 2. hooks must not wrap redirects/pipes -----------------------------------
    def test_hook_does_not_wrap_shell_redirects_or_pipes(self) -> None:
        from unbloat.hooks import handle_pre_tool_bash

        for cmd in ("git diff > fix.patch", "git log | wc -l", "pytest -q && echo done", "pytest; echo x"):
            self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": cmd}}), cmd)

        wrapped = handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
        assert wrapped is not None
        self.assertTrue(wrapped["hookSpecificOutput"]["updatedInput"]["command"].endswith("pytest -q"))

    def test_hook_skips_already_folded_output(self) -> None:
        from unbloat.hooks import handle_post_tool

        payload = {"tool_name": "Bash", "tool_response": "[exit=0]\n[UNBLOAT:s_abc | label=x | 420 lines]"}
        self.assertIsNone(handle_post_tool(payload, self.vault))

    # --- 3. MCP Content-Length framing --------------------------------------------
    def test_mcp_content_length_framing_in_bytes(self) -> None:
        import io
        from unbloat.mcp_server import UnbloatMCPServer

        srv = UnbloatMCPServer(vault=self.vault)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
        stdin = io.BytesIO(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        stdout = io.BytesIO()

        class _Std:
            def __init__(self, buf): self.buffer = buf

        orig = (sys.stdin, sys.stdout)
        sys.stdin, sys.stdout = _Std(stdin), _Std(stdout)  # type: ignore[assignment]
        try:
            srv.serve_stdio()
        finally:
            sys.stdin, sys.stdout = orig  # type: ignore[assignment]

        out = stdout.getvalue()
        self.assertIn(b"Content-Length: ", out)
        self.assertIn(b"\r\n\r\n", out)
        self.assertNotIn(b"\r\r\n", out)
        head, _, payload = out.partition(b"\r\n\r\n")
        declared = int(head.split(b":")[1].strip())
        self.assertEqual(declared, len(payload))
        self.assertEqual(json.loads(payload.decode())["id"], 1)

    # --- 4. api-proxy session keys and paths --------------------------------------
    def test_session_key_ignores_cache_control_and_uses_first_user_turn(self) -> None:
        from unbloat.api_proxy import derive_session_key

        a = {
            "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello A"}],
        }
        b = {
            "system": [{"type": "text", "text": "sys"}],
            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello A"}],
        }
        key_a = derive_session_key(a)
        self.assertEqual(key_a, derive_session_key(a))  # stable across cache_control churn
        self.assertEqual(key_a, derive_session_key(b))

        c = {
            "system": [{"type": "text", "text": "sys"}],
            "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello B"}],
        }
        self.assertNotEqual(key_a, derive_session_key(c))

    # --- 5. testreport must not swallow plain logs --------------------------------
    def test_production_log_is_not_misread_as_green_test_run(self) -> None:
        from unbloat.parser import build_structural_digest, detect_content_type

        log_lines = [
            "2026-12-19T00:00:01Z INFO worker started",
            "2026-12-19T00:00:02Z ERROR checkout FAILED for order 91",
            "2026-12-19T00:00:03Z ERROR settlement FAILED for order 92",
            "2026-12-19T00:00:04Z INFO retrying",
        ]
        text = "\n".join(log_lines)
        self.assertEqual(detect_content_type(text, "prod.log"), "log")
        digest = "\n".join(build_structural_digest(text, "prod.log").summary_lines)
        self.assertNotIn("looks green", digest.lower())
        self.assertIn("FAILED", digest)

    # --- 6. line numbering must match the vault ---------------------------------
    def test_digest_line_numbers_survive_cr_and_formfeed(self) -> None:
        body = ["progress 10%\r", "progress 55%\r"] + [f"line {i} OK" for i in range(1, 40)]
        body.append("ERROR boom_deadlock at the end\x0cnext page")
        text = "\n".join(body)
        res = self.vault.fold(text, label="weird.log")
        target = next(i for i, ln in enumerate(text.split("\n"), start=1) if "boom_deadlock" in ln)
        got = self.vault.unfold(res.slot_id, start_line=target, end_line=target)
        self.assertIn("boom_deadlock", got)

    # --- 7. unfold_ranges obeys the per-line cap ---------------------------------
    def test_unfold_ranges_caps_long_single_lines(self) -> None:
        blob = "x" * 20000
        text = "\n".join([blob] + [f"line {i}" for i in range(1, 60)])
        res = self.vault.fold(text, label="oneline.txt")
        out = self.vault.unfold_ranges(res.slot_id, [(1, 1), (5, 6)])
        self.assertLess(len(out), 12000)

    # --- 8. board writes are locked, redacted, and gitignored ---------------------
    def test_board_redacts_secrets_and_vault_ships_gitignore(self) -> None:
        gv = UnbloatVault(root_dir=Path(self.tmp.name) / "redact-vault", redact_secrets=True)
        gv.board_set("spec", "api_key = 'sk-ant-api03-abcdefghijklmnopqrstuvwx'")
        raw = (Path(self.tmp.name) / "redact-vault" / "boards" / "spec.json").read_text(encoding="utf-8")
        self.assertNotIn("sk-ant-api03-abcdefghijklmnopqrstuvwx", raw)
        self.assertTrue((Path(self.tmp.name) / "redact-vault" / ".gitignore").exists())

    # --- 9. delta outline counts and pure deletions ------------------------------
    def test_delta_outline_counts_added_and_removed_correctly(self) -> None:
        from unbloat.vault import UnbloatVault as V

        prev = [f"line {i}" for i in range(1, 21)]
        new = prev[:10] + ["line 11 changed"] + prev[11:]
        block, changed, _ = V._delta_outline(prev, new, "s_old")
        self.assertIn("+1/-1", block)
        self.assertGreaterEqual(changed, 2)

        deleted = prev[:10] + prev[12:]  # two lines removed, nothing added
        block2, _, _ = V._delta_outline(prev, deleted, "s_old")
        self.assertIn("+0/-2", block2)
        self.assertIn("- line 11", block2)

    # --- 10. scheduler must use API activity, not vault activity ----------------
    def test_scheduler_treats_recent_api_call_as_hot_even_without_folds(self) -> None:
        from unbloat.scheduler import CacheAwareScheduler

        sched = CacheAwareScheduler("anthropic-sonnet")
        now = 1_000_000.0
        with self.vault._ledger_update() as ledger:
            ledger["last_turn_at"] = now - 600  # vault untouched for 10 min
        self.vault.mark_api_activity(now - 30)    # ... but the API was hit 30s ago
        res = sched.evaluate_from_vault(
            self.vault, active_context_tokens=50_000, reclaimable_tokens=5_000, now=now
        )
        self.assertEqual(res["cache_warmth_signal"], "api-call")
        self.assertTrue(res["action"].startswith("HOLD"))

    # --- 11. audit must not collapse tool ids ----------------------------------
    def test_audit_keeps_distinct_tool_use_ids(self) -> None:
        from unbloat.audit import audit_transcripts

        def rec(kind: str, tid: str, out: str) -> dict:
            block = (
                {"type": "tool_use", "id": tid, "name": f"tool_{tid[-4:]}", "input": {"q": 1}}
                if kind == "use"
                else {"type": "tool_result", "tool_use_id": tid, "content": out}
            )
            return {"type": "assistant" if kind == "use" else "user", "message": {"role": "assistant" if kind == "use" else "user", "content": [block]}}

        big = "\n".join(f"payload line {i}" for i in range(120))
        tr = Path(self.tmp.name) / "ids.jsonl"
        tr.write_text(
            "\n".join(
                json.dumps(r)
                for r in [
                    rec("use", "toolu_01AAAAAAAAAAAAAAAAAAAA", ""),
                    rec("use", "toolu_01BBBBBBBBBBBBBBBBBBBB", ""),
                    {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01AAAAAAAAAAAAAAAAAAAA", "content": big}]}},
                    {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01BBBBBBBBBBBBBBBBBBBB", "content": big}]}},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        rep = audit_transcripts([tr], provider="anthropic-sonnet", threshold_tokens=50)
        labels = {b["label"] for b in rep["top_bloat_bombs"]}
        self.assertTrue(any("tool_AAAA" in l for l in labels), labels)
        self.assertTrue(any("tool_BBBB" in l for l in labels), labels)

    # --- 12. study7 must bill search output ------------------------------------
    def test_study7_keywords_keep_numbers(self) -> None:
        sys.path.insert(0, str(ROOT / "benchmarks"))
        import study7_ingress_headtohead as s7

        self.assertIn("5", s7._kw("Which service runs 5 replicas at L139?"))

    # --- 13. nested JSON outliers ---------------------------------------------
    def test_nested_json_outlier_is_reported(self) -> None:
        from unbloat.parser import build_structural_digest

        rows = []
        for i in range(1, 41):
            fail = "true" if i == 17 else "false"
            rows.append('    {"name": "svc_%03d", "tls": {"enabled": true, "fail_open": %s}}' % (i, fail))
        text = '{\n  "services": [\n' + ",\n".join(rows) + "\n  ]\n}"
        joined = "\n".join(build_structural_digest(text, "cluster.json").summary_lines)
        self.assertIn("tls.fail_open=true", joined)
        self.assertIn("svc_017", joined)

    # --- 14. markdown fences are not headings ----------------------------------
    def test_markdown_code_fence_is_not_outlined_as_headings(self) -> None:
        from unbloat.parser import build_structural_digest

        doc = "\n".join(
            ["# Real Title", "", "```bash", "# not a heading", "# also not", "```", "", "## Real Section", "body"]
        )
        joined = "\n".join(build_structural_digest(doc, "guide.md").summary_lines)
        self.assertIn("Real Title", joined)
        self.assertIn("Real Section", joined)
        self.assertNotIn("not a heading", joined)

    # --- 15. unified diff from `diff -u` (no git header) -----------------------
    def test_diff_u_multi_file_is_parsed(self) -> None:
        from unbloat.parser import build_structural_digest, detect_content_type

        text = "\n".join(
            [
                "--- old/a.py",
                "+++ new/a.py",
                "@@ -1,3 +1,3 @@",
                "-x = 1",
                "+x = 2",
                "+y = 3",
                "--- old/b.py",
                "+++ new/b.py",
                "@@ -10,2 +10,2 @@",
                "-def f(): pass",
                "+def f(): return True  # BUG: always true",
            ]
        )
        self.assertEqual(detect_content_type(text, "changes.diff"), "diff")
        joined = "\n".join(build_structural_digest(text, "changes.diff").summary_lines)
        self.assertIn("new/b.py", joined)
        self.assertIn("BUG: always true", joined)


class TestUnbloatV091AuditFixes(unittest.TestCase):
    """One test per bug fixed by the third independent audit (0.9.1)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = UnbloatVault(root_dir=self.tmp.name, min_fold_tokens=60)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _log(self, lines: int = 80) -> str:
        return "\n".join(f"2026-12-18T02:00:{i % 60:02d}.000Z INFO  [ingress] path=/v1/orders/{i} status=200" for i in range(lines))

    def test_fold_file_preserves_crlf_bytes(self) -> None:
        path = self.root / "crlf.log"
        data = ("line 0 status=ok\r\n" * 60).encode("utf-8")
        path.write_bytes(data)
        res = self.vault.fold_file(path)
        self.assertEqual(self.vault.restore(res.slot_id).encode("utf-8"), data)

    def test_cr_only_python_does_not_crash_digest(self) -> None:
        py = "\r".join(["import os", "X = 1"] + ["def f():", "    return 1"] * 40) + "\r"
        res = self.vault.fold(py, label="payload.py")
        self.assertIn("[UNBLOAT:", res.rendered)

    def test_search_rejects_nested_quantifier(self) -> None:
        res = self.vault.fold(self._log(60), label="x.log")
        with self.assertRaises(ValueError):
            self.vault.search(res.slot_id, "(a+)+$")

    def test_search_still_allows_plain_alternation(self) -> None:
        res = self.vault.fold("\n".join("buy foo bar" for _ in range(40)), label="x.log")
        self.assertIn("SEARCH", self.vault.search(res.slot_id, "foo|bar"))
        self.assertIn("SEARCH", self.vault.search(res.slot_id, "(foo|bar)?"))

    def test_mcp_initialize_with_non_object_params_returns_jsonrpc_error(self) -> None:
        srv = UnbloatMCPServer(vault=self.vault)
        resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": "oops"})
        assert resp is not None
        self.assertIn("error", resp)
        self.assertEqual(resp["error"]["code"], -32602)

    def test_proxy_tolerates_unhashable_jsonrpc_id(self) -> None:
        from unbloat.proxy import MCPFoldingProxy

        proxy = MCPFoldingProxy(vault=self.vault)
        direct, forward = proxy.handle_client_message({"id": [1], "method": "tools/call", "params": {"name": "t"}})
        self.assertIsNone(direct)
        self.assertIsNotNone(forward)
        self.assertEqual(proxy.handle_server_message({"id": [1], "result": {}})["id"], [1])

    def test_hook_passes_through_when_fold_raises(self) -> None:
        from unbloat import hooks

        original = self.vault.fold

        def boom(**_: object) -> object:
            raise ValueError("Payload is 9.0 MiB, above the 8 MiB fold ceiling")

        self.vault.fold = boom  # type: ignore[method-assign]
        try:
            out = hooks.handle_post_tool(
                {"tool_name": "mcp__sentry__logs", "tool_response": "Z" * 40000},
                vault=self.vault,
                threshold_tokens=60,
            )
        finally:
            self.vault.fold = original  # type: ignore[method-assign]
        self.assertIsNone(out)

    def test_prune_keeps_branch_archive_and_archive_is_lossless(self) -> None:
        self.vault.branch_start("exp", "diagnose 401s")
        self.vault.branch_note("exp", "attempt one\r\nline two\u2028line three")
        resolved = self.vault.branch_resolve("exp", "token was stale")
        slot_id = resolved["archive_slot_id"]
        self.assertTrue(slot_id)
        self.vault.fold(self._log(120), label="filler.log")
        self.vault.prune(keep_newest=1)
        restored = self.vault.restore(slot_id)
        self.assertIn("\r\n", restored)
        self.assertIn("\u2028", restored)

    def test_partial_ledger_does_not_crash_fold_or_stats(self) -> None:
        self.vault.fold(self._log(80), label="a.log")
        self.vault.ledger_path.write_text(json.dumps({"created_at": 1, "last_turn_at": 1}), encoding="utf-8")
        self.vault.fold(self._log(90), label="b.log")
        self.assertEqual(self.vault.stats()["folds_count"], 1)

    def test_budget_thresholds_ignore_rounding(self) -> None:
        self.assertEqual(self.vault.budget(window_tokens=10000, used_tokens=9196)["status"], "HIGH")
        self.assertEqual(self.vault.budget(window_tokens=10000, used_tokens=7996)["status"], "CAUTION")

    def test_scheduler_cold_breakeven_accounts_for_overhead(self) -> None:
        decision = CacheAwareScheduler("uncached-generic").evaluate(
            20000, 1000, 0.0, expected_remaining_turns=20, compaction_overhead_tokens=10000
        )
        self.assertEqual(decision.action, "COMPACT_NOW_CACHE_COLD")
        self.assertGreater(decision.breakeven_turns_required or 0, 1)

    def test_audit_does_not_double_count_the_reported_prefix(self) -> None:
        from unbloat.audit import audit_transcripts

        path = self.root / "session.jsonl"
        block = "hello world"
        rows = [
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": block}], "usage": {"input_tokens": 1000}}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": block}], "usage": {"input_tokens": 1000}}},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        report = audit_transcripts([path], provider="anthropic-sonnet", threshold_tokens=400)
        # Turn 1 prefix is the reported 1000. Turn 2 reports 1000 directly (no double-count).
        self.assertEqual(report["cumulative_replay_tokens"], 2000)

    def test_audit_uses_reported_prefix_from_assistant_entry(self) -> None:
        from unbloat.audit import audit_transcripts

        path = self.root / "claude_code.jsonl"
        rows = [
            {"type": "user", "message": {"role": "user", "content": "investigate the 500s"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "checking"}], "usage": {"input_tokens": 7500}}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": "y " * 400}]}},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        report = audit_transcripts([path], provider="anthropic-sonnet", threshold_tokens=400)
        self.assertGreaterEqual(report["cumulative_replay_tokens"], 7500)

    def test_csv_field_with_newline_is_one_row(self) -> None:
        text = 'id,note\n1,"line one\nline two"\n2,plain\n'
        joined = "\n".join(build_structural_digest(text, "t.csv").summary_lines)
        self.assertIn("2 rows", joined)

    def test_prose_document_is_not_classified_as_log(self) -> None:
        doc = "\n".join(f"Option {i}: the default value is {i}." for i in range(29))
        self.assertNotEqual(detect_content_type(doc, "config.md"), "log")

    def test_pytest_summary_with_warnings_counts_as_testreport(self) -> None:
        text = "collected 4 items\n\n4 passed, 2 warnings in 0.11s"
        self.assertEqual(detect_content_type(text, "out.txt"), "testreport")

    def test_log_hotspots_dedupe_volatile_ids(self) -> None:
        lines = [f"2026-01-01 10:00:{i % 60:02d} ERROR transaction failed tx={i} rollback=1" for i in range(120)]
        joined = "\n".join(build_structural_digest("\n".join(lines), "x.log").summary_lines)
        self.assertNotIn("more unique error patterns", joined)
        self.assertIn("x120", joined)

    def test_cli_accepts_dir_after_subcommand(self) -> None:
        from unbloat.cli import build_parser

        ns = build_parser().parse_args(["fold", "--dir", "C:/tmp/vault", "worker.log"])
        self.assertEqual(ns.dir, "C:/tmp/vault")
        self.assertEqual(ns.file, "worker.log")

    def test_cli_chars_with_multiple_ranges_errors_cleanly(self) -> None:
        import contextlib
        import io

        from unbloat.cli import main

        res = self.vault.fold(self._log(80), label="x.log")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["unfold", res.slot_id, "1-2,5-6", "--chars", "0-10", "--dir", self.tmp.name])
        self.assertEqual(code, 2)
        self.assertIn("--chars", err.getvalue())

    def test_fallback_tokenizer_counts_newlines(self) -> None:
        import unbloat.tokenizer as tk

        original = tk._load_tiktoken
        tk._load_tiktoken = lambda *_: None  # type: ignore[assignment]
        try:
            self.assertEqual(tk.count_tokens("a\nb\nc"), 5)
        finally:
            tk._load_tiktoken = original  # type: ignore[assignment]
            tk._load_tiktoken.cache_clear()

    def test_api_proxy_refuses_redirects(self) -> None:
        from unbloat.api_proxy import _NoRedirect

        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "", {}, "http://evil/v1"))  # type: ignore[arg-type]



class TestAuditMultiAgent(unittest.TestCase):
    """unbloat audit reads more than Claude Code: Antigravity, Codex CLI rollouts, Hermes state.db."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_antigravity_transcript_directory(self) -> None:
        from unbloat.audit import audit_transcripts, format_audit_report

        conv = self.root / ".gemini" / "antigravity" / "brain" / "0e9fd672-0000-0000-0000-000000000000"
        chunk_dir = conv / ".system_generated" / "logs" / "chunks" / "transcript"
        chunk_dir.mkdir(parents=True)
        big_output = "\n".join(f"file line {i} payload content" for i in range(200))
        chunk0 = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-19T03:40:00Z",
                "content": "audit this repo",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-19T03:40:05Z",
                "model": "gemini",
                "input_tokens": "19643",
                "cache_read_tokens": "0",
                "output_tokens": "661",
                "thinking": "look at files",
                "tool_calls": [{"name": "read_file", "args": {"Path": "README.md"}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-19T03:40:11Z",
                "content": big_output,
            },
        ]
        chunk1 = [
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-19T03:40:20Z",
                "model": "gemini",
                "input_tokens": "24000",
                "cache_read_tokens": "18000",
                "output_tokens": "500",
                "thinking": "summarise",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-19T03:40:40Z",
                "model": "gemini",
                "input_tokens": "41000",
                "cache_read_tokens": "24000",
                "output_tokens": "300",
            },
        ]
        (chunk_dir / "00000000.jsonl").write_text("\n".join(json.dumps(r) for r in chunk0) + "\n", encoding="utf-8")
        (chunk_dir / "00000001.jsonl").write_text("\n".join(json.dumps(r) for r in chunk1) + "\n", encoding="utf-8")
        # A transcript_full mirror in a sibling directory must never be double counted.
        full_dir = conv / ".system_generated" / "logs" / "chunks" / "transcript_full"
        full_dir.mkdir(parents=True)
        (full_dir / "00000000.jsonl").write_text(json.dumps(chunk0[1]) + "\n", encoding="utf-8")

        rep = audit_transcripts([chunk_dir], provider="gemini-frontier", threshold_tokens=100)
        self.assertEqual(rep["sessions_audited"], 1)
        # One turn per API step (model request), not per user message.
        self.assertEqual(rep["total_turns"], 3)
        # Provider-reported token counts are used, not the local tokenizer guess:
        # step 1 reported 19,643 + step 2 42,000 + step 3 65,000.
        self.assertGreaterEqual(rep["cumulative_replay_tokens"], 126643)
        self.assertEqual(rep["reported_cache_read_tokens"], 42000)
        self.assertGreater(rep["estimated_saved_replay_tokens"], 0)
        self.assertTrue(rep["top_bloat_bombs"])
        self.assertIn("0e9fd672.antigravity", rep["top_bloat_bombs"][0]["session"])
        self.assertNotIn("file line 0 payload content", format_audit_report(rep))

        # Scanning the conversation root also skips transcript_full.
        rep_root = audit_transcripts([conv], provider="gemini-frontier", threshold_tokens=100)
        self.assertEqual(rep_root["sessions_audited"], 1)
        self.assertEqual(rep_root["total_turns"], 3)
        # The transcript_full mirror must not surface as its own session.
        from unbloat.audit import _load_sessions

        self.assertEqual([label for label, _ in _load_sessions(conv)], ["0e9fd672.antigravity"])

    def test_codex_rollout_jsonl(self) -> None:
        from unbloat.audit import audit_transcripts

        rollout = self.root / "rollout-2026-12-19T10-00-00.jsonl"
        big = "\n".join(f"tool output line {i}" for i in range(200))
        records = [
            {"timestamp": "2026-12-19T10:00:00Z", "type": "session_meta", "payload": {"id": "s1"}},
            {
                "timestamp": "2026-12-19T10:00:01Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix the bug"}]},
            },
            {
                "timestamp": "2026-12-19T10:00:05Z",
                "type": "response_item",
                "payload": {"type": "function_call", "name": "shell", "arguments": "{\"cmd\":\"ls\"}", "call_id": "c1"},
            },
            {
                "timestamp": "2026-12-19T10:00:06Z",
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": big},
            },
            {
                "timestamp": "2026-12-19T10:00:07Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 30000,
                            "cached_input_tokens": 10000,
                            "cache_write_input_tokens": 2000,
                            "output_tokens": 500,
                            "reasoning_output_tokens": 100,
                            "total_tokens": 30500,
                        }
                    },
                },
            },
            {
                "timestamp": "2026-12-19T10:00:30Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "now add a test"}]},
            },
        ]
        rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        rep = audit_transcripts([rollout], provider="openai-frontier", threshold_tokens=100)
        self.assertEqual(rep["sessions_audited"], 1)
        # Two user messages = two API requests; the token_count event reports the first prefix.
        self.assertEqual(rep["total_turns"], 2)
        self.assertEqual(rep["reported_cache_read_tokens"], 10000)
        self.assertEqual(rep["reported_cache_write_tokens"], 2000)
        # Same convention as Claude Code: the reported prefix of request k is the floor for
        # the prefix of request k+1, so the cumulative replay is anchored at 30k not 3 tokens.
        self.assertGreaterEqual(rep["cumulative_replay_tokens"], 30000)
        # Rollout call ids are mapped back to the tool name, same as Claude Code tool_use ids.
        self.assertEqual(rep["top_bloat_bombs"][0]["label"], "tool_result:shell")

    def test_hermes_state_db(self) -> None:
        import sqlite3

        from unbloat.audit import audit_transcripts

        db = self.root / "state.db"
        con = sqlite3.connect(db)
        con.execute(
            "create table messages (id integer primary key, session_id text, role text, content text,"
            " tool_name text, tool_calls text, timestamp real)"
        )
        big = "{\"output\": \"" + "terminal output line " * 400 + "\"}"
        rows = [
            ("sess-aaaa", "user", "hello, fix it", None, None, 100.0),
            ("sess-aaaa", "assistant", "looking", None, None, 101.0),
            ("sess-aaaa", "tool", big, "terminal", None, 102.0),
            ("sess-aaaa", "user", "next question", None, None, 110.0),
            ("sess-bbbb", "user", "other session", None, None, 120.0),
            ("sess-bbbb", "session_meta", "ignored", None, None, 121.0),
        ]
        con.executemany("insert into messages (session_id, role, content, tool_name, tool_calls, timestamp) values (?,?,?,?,?,?)", rows)
        con.commit()
        con.close()

        rep = audit_transcripts([db], provider="anthropic-sonnet", threshold_tokens=100)
        self.assertEqual(rep["sessions_audited"], 2)
        self.assertEqual(rep["total_turns"], 3)
        self.assertTrue(rep["top_bloat_bombs"])
        top = rep["top_bloat_bombs"][0]
        self.assertEqual(top["label"], "tool_result:terminal")
        self.assertEqual(top["session"], "sess-aaa.hermes")
        self.assertGreater(top["cumulative_replay_tokens"], 0)

    def test_mixed_paths_and_unreadable_inputs(self) -> None:
        from unbloat.audit import audit_transcripts

        junk = self.root / "not-a-transcript.jsonl"
        junk.write_text("this is not json\n{\"unrelated\": true}\n", encoding="utf-8")
        rep = audit_transcripts([junk, self.root / "missing.jsonl"])
        self.assertEqual(rep["sessions_audited"], 0)

    def test_audit_auto_detects_model_and_pricing_across_agents(self) -> None:
        import sqlite3

        from unbloat.audit import audit_transcripts, format_audit_report

        # 1. Antigravity Gemini model -> gemini-frontier
        ag_file = self.root / "ag.jsonl"
        ag_file.write_text(
            "\n".join(
                [
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"}),
                    json.dumps(
                        {
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-neon-medium",
                            "content": "ok",
                            "input_tokens": 1200,
                            "cache_read_tokens": 800,
                        }
                    ),
                ]
            ),
            encoding="utf-8",
        )
        rep_ag = audit_transcripts([ag_file])
        self.assertEqual(rep_ag["model"], "gemini-4-neon-medium")
        self.assertEqual(rep_ag["provider"], "gemini-frontier")
        txt_ag = format_audit_report(rep_ag)
        self.assertIn("gemini-4-neon-medium, tokenizer=", txt_ag)
        self.assertIn("Raw Replay Tokens", txt_ag)
        self.assertIn("With Unbloat (folded)", txt_ag)
        self.assertIn("pre-recall upper bound on tool outputs", txt_ag)
        self.assertIn("hot-cache thrash events: n/a", txt_ag)
        self.assertNotIn("Est. Uncached Spend", txt_ag)

        # 2. Codex CLI GPT model -> openai-frontier
        codex_file = self.root / "rollout-1.jsonl"
        codex_file.write_text(
            "\n".join(
                [
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-5-codex"}}),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {"type": "message", "role": "user", "content": "check tests"},
                        }
                    ),
                ]
            ),
            encoding="utf-8",
        )
        rep_cx = audit_transcripts([codex_file])
        self.assertEqual(rep_cx["model"], "gpt-5-codex")
        self.assertEqual(rep_cx["provider"], "openai-frontier")

        # 3. Hermes state.db GLM model -> uncached-generic (not anthropic-sonnet)
        db = self.root / "hermes_models.db"
        con = sqlite3.connect(db)
        con.execute("create table sessions (id text primary key, model text)")
        con.execute(
            "create table messages (id integer primary key, session_id text, role text, content text, timestamp real)"
        )
        con.execute("insert into sessions values ('s1', 'glm-5.3-flash')")
        con.execute("insert into messages (session_id, role, content, timestamp) values ('s1', 'user', 'hello', 100.0)")
        con.commit()
        con.close()

        rep_hm = audit_transcripts([db])
        self.assertEqual(rep_hm["model"], "glm-5.3-flash")
        self.assertEqual(rep_hm["provider"], "uncached-generic")
        txt_hm = format_audit_report(rep_hm)
        self.assertIn("glm-5.3-flash, tokenizer=", txt_hm)
        self.assertNotIn("Est. Uncached Spend", txt_hm)

        # 4. Explicit provider override enables dollar spend lines
        rep_override = audit_transcripts([db], provider="anthropic-opus")
        self.assertEqual(rep_override["provider"], "anthropic-opus")
        self.assertEqual(rep_override["model"], "glm-5.3-flash")
        txt_ov = format_audit_report(rep_override)
        self.assertIn("pricing=anthropic-opus", txt_ov)
        self.assertIn("Est. Uncached Spend", txt_ov)


class TestUnbloatV097Features(unittest.TestCase):
    """Regression tests for v0.9.7 audit, nested JSON tree digest, and multi-session api-proxy."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_audit_skips_already_folded_unbloat_digests(self) -> None:
        from unbloat.audit import audit_transcripts

        # An already-folded digest that happens to be >= 400 tokens must NOT be re-counted as bloat.
        fake_digest = "[UNBLOAT:s_abcdef012345 | label=big.py | type=python | 1000 lines | 9000 -> 500 tok]\n" + "\n".join(
            f"  [L{i}-L{i+5}] def fn_{i}(arg_a, arg_b, arg_c) — detailed helper description {i}" for i in range(60)
        )
        tr = self.root / "folded_sess.jsonl"
        tr.write_text(
            "\n".join(
                [
                    json.dumps({"role": "user", "content": "audit the code", "timestamp": 100.0}),
                    json.dumps({"role": "tool", "content": fake_digest, "timestamp": 101.0}),
                    json.dumps({"role": "user", "content": "next step", "timestamp": 102.0}),
                ]
            ),
            encoding="utf-8",
        )
        rep = audit_transcripts([tr], threshold_tokens=200)
        self.assertEqual(rep["sessions_audited"], 1)
        self.assertEqual(rep["foldable_replay_tokens"], 0)
        self.assertEqual(rep["estimated_saved_replay_tokens"], 0)
        self.assertEqual(rep["top_bloat_bombs"], [])

    def test_audit_hermes_session_usage_no_double_count(self) -> None:
        import sqlite3
        from unbloat.audit import audit_transcripts

        db = self.root / "hermes_usage.db"
        con = sqlite3.connect(db)
        con.execute(
            "create table sessions (id text primary key, model text, input_tokens integer, cache_read_tokens integer, cache_write_tokens integer)"
        )
        con.execute(
            "create table messages (id integer primary key, session_id text, role text, content text, timestamp real)"
        )
        # Case where cache_read_tokens > input_tokens (exclusive reporting) across 3 turns
        con.execute("insert into sessions values ('sess_a', 'glm-5.3', 12000, 18000, 500)")
        con.execute("insert into messages (session_id, role, content, timestamp) values ('sess_a', 'user', 'hi 1', 10.0)")
        con.execute("insert into messages (session_id, role, content, timestamp) values ('sess_a', 'assistant', 'ok 1', 11.0)")
        con.execute("insert into messages (session_id, role, content, timestamp) values ('sess_a', 'user', 'hi 2', 12.0)")
        con.execute("insert into messages (session_id, role, content, timestamp) values ('sess_a', 'user', 'hi 3', 13.0)")
        con.commit()
        con.close()

        rep = audit_transcripts([db])
        self.assertEqual(rep["sessions_audited"], 1)
        self.assertEqual(rep["total_turns"], 3)
        # Reported once per session (not 3x), and cumulative replay uses max(local, input_tokens, cache_read_tokens)
        self.assertEqual(rep["reported_cache_read_tokens"], 18000)
        self.assertEqual(rep["reported_cache_write_tokens"], 500)
        self.assertEqual(rep["cumulative_replay_tokens"], 18000)

    def test_audit_live_vault_stats_block(self) -> None:
        from unbloat.audit import audit_transcripts, format_audit_report

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        big_log = "\n".join(f"2026-12-23T10:00:{i%60:02d}Z INFO worker step={i} payload=abcdef" for i in range(180))
        res = vault.fold(content=big_log, label="worker.log")
        self.assertTrue(res.folded)

        tr = self.root / "sess.jsonl"
        tr.write_text(
            "\n".join(
                [
                    json.dumps({"role": "user", "content": "check logs", "timestamp": 1.0}),
                    json.dumps({"role": "tool", "content": big_log, "timestamp": 2.0}),
                    json.dumps({"role": "user", "content": "summarize", "timestamp": 3.0}),
                ]
            ),
            encoding="utf-8",
        )
        rep = audit_transcripts([tr], vault_dir=vault.root)
        self.assertIn("live_vault_stats", rep)
        self.assertEqual(rep["live_vault_stats"]["folds_count"], 1)
        rendered = format_audit_report(rep)
        self.assertIn("Live Unbloat Vault Stats (actual):", rendered)
        self.assertIn("Net Saved (actual)", rendered)
        # Token-first: no dollar spend unless provider explicitly passed
        self.assertNotIn("Est. Uncached Spend", rendered)

    def test_audit_discovers_flat_antigravity_transcript(self) -> None:
        import os
        from unittest import mock
        from unbloat.audit import discover_default_transcripts

        fake_home = self.root / "home"
        flat = fake_home / ".gemini" / "antigravity" / "brain" / "conv-1234" / ".system_generated" / "logs" / "transcript.jsonl"
        flat.parent.mkdir(parents=True, exist_ok=True)
        flat.write_text(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"}) + "\n", encoding="utf-8")

        with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.dict(os.environ, {}, clear=False):
            found = discover_default_transcripts(limit=10)
        self.assertIn(flat, found)

    def test_json_deeply_nested_figma_tree_outline_and_bounded_recursion(self) -> None:
        # Build a Figma-like deeply nested node tree
        buttons = [
            {
                "id": f"1:{100 + i}",
                "name": f"CTA Button {i}",
                "type": "INSTANCE",
                "children": [
                    {"id": f"1:{200 + i}", "name": f"Label {i}", "type": "TEXT", "characters": f"Click {i}"}
                ],
            }
            for i in range(12)
        ]
        figma_doc = {
            "name": "Marketing Site",
            "lastModified": "2026-12-23T10:00:00Z",
            "document": {
                "id": "0:0",
                "name": "Document",
                "type": "DOCUMENT",
                "children": [
                    {
                        "id": "0:1",
                        "name": "Landing Page",
                        "type": "CANVAS",
                        "children": [
                            {
                                "id": "1:2",
                                "name": "Hero Section",
                                "type": "FRAME",
                                "children": buttons,
                            },
                            {
                                "id": "1:99",
                                "name": "Footer",
                                "type": "FRAME",
                                "children": [
                                    {"id": "1:300", "name": "Copyright", "type": "TEXT", "characters": "2026"}
                                ],
                            },
                        ],
                    }
                ],
            },
        }
        pretty = json.dumps(figma_doc, indent=2)
        digest = build_structural_digest(pretty, source_hint="figma_nodes.json")
        summary = "\n".join(digest.summary_lines)
        self.assertEqual(digest.content_type, "json")
        self.assertIn("Tree Outline (document,", summary)
        self.assertIn("Landing Page (CANVAS", summary)
        self.assertIn("Hero Section (FRAME", summary)
        self.assertIn("[L", summary)
        self.assertLess(count_tokens(summary), count_tokens(pretty) // 3)

        # Deeply nested list must not hit RecursionError in _describe_json_value
        nested: object = "leaf"
        for _ in range(120):
            nested = [nested]
        nested_json = json.dumps({"deep": nested})
        nested_digest = build_structural_digest(nested_json, source_hint="deep.json")
        self.assertEqual(nested_digest.content_type, "json")

    def test_api_proxy_multisession_isolation_ttl_and_eviction(self) -> None:
        from unbloat.api_proxy import APIProxyState, derive_session_key

        # OpenAI requests with different system prompts but identical first user message must NOT collide
        p1 = {
            "model": "gpt-5",
            "messages": [
                {"role": "system", "content": "You are agent A."},
                {"role": "user", "content": "start"},
            ],
        }
        p2 = {
            "model": "gpt-5",
            "messages": [
                {"role": "system", "content": "You are agent B."},
                {"role": "user", "content": "start"},
            ],
        }
        self.assertNotEqual(derive_session_key(p1), derive_session_key(p2))

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        state = APIProxyState(
            upstream="http://127.0.0.1:9999",
            vault=vault,
            ttl_seconds=60,
            max_sessions=2,
            session_ttl_seconds=120,
        )
        # Touch a non-sticky session first (e.g. observe/empty) then 3 sticky sessions
        state.is_cache_hot_and_touch("s0", now=1000.0)
        state.is_cache_hot_and_touch("s1", now=1001.0)
        state.sticky_map_for("s1", now=1001.0)["k1"] = "v1"
        state.is_cache_hot_and_touch("s2", now=1002.0)
        state.sticky_map_for("s2", now=1002.0)["k2"] = "v2"
        state.is_cache_hot_and_touch("s3", now=1003.0)
        state.sticky_map_for("s3", now=1003.0)["k3"] = "v3"

        # Eviction must strictly enforce max_sessions=2 on sticky_digests (evicting s1, not stuck on s0)
        self.assertLessEqual(len(state._sticky_digests), 2)
        self.assertNotIn("s1", state._sticky_digests)
        self.assertIn("s2", state._sticky_digests)
        self.assertIn("s3", state._sticky_digests)

        # Per-session lock stability
        self.assertIs(state.session_lock_for("s2"), state.session_lock_for("s2"))
        self.assertIsNot(state.session_lock_for("s2"), state.session_lock_for("s3"))

        # TTL sweep cleans up stale sessions
        st_after_ttl = state.stats(now=2000.0)
        self.assertEqual(st_after_ttl["proxy"]["active_sessions"], 0)
        self.assertEqual(len(state._sticky_digests), 0)


class TestUnbloatV098HardeningAndHonesty(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_p0_api_proxy_rejects_ssrf_paths_and_gzip_bombs(self) -> None:
        import gzip
        import http.client
        import socket
        import threading
        from unbloat.api_proxy import APIProxyState, MAX_PROXY_BODY_BYTES, create_api_proxy_server

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        server = create_api_proxy_server(
            host="127.0.0.1", port=0, upstream="http://127.0.0.1:9", mode="observe", vault=vault
        )
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Non-root path `@evil.com` -> 400 Bad Request
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(b"GET @evil.com/steal HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                resp = sock.recv(4096)
            self.assertIn(b"400", resp.splitlines()[0])

            # 2. Protocol-relative path `//evil.com/v1/messages` -> 400 Bad Request
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(
                    b"POST //evil.com/v1/messages HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 2\r\n"
                    b"Connection: close\r\n\r\n{}"
                )
                resp2 = sock.recv(4096)
            self.assertIn(b"400", resp2.splitlines()[0])

            # 3. Gzip bomb expanding past MAX_PROXY_BODY_BYTES -> 413
            bomb = gzip.compress(b"A" * (MAX_PROXY_BODY_BYTES + 4096))
            self.assertLess(len(bomb), MAX_PROXY_BODY_BYTES)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/v1/messages",
                body=bomb,
                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            )
            r3 = conn.getresponse()
            r3.read()
            conn.close()
            self.assertEqual(r3.status, 413)
        finally:
            server.shutdown()
            server.server_close()

    def test_p0_vault_ast_redos_and_long_line_literal_fallback(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)
        long_line = ("x" * 70000) + "NEEDLE_TOKEN_98" + ("y" * 100)
        blob = "\n".join([f"line {i} normal log entry" for i in range(60)] + [long_line])
        res = vault.fold(blob, label="big.log")
        self.assertTrue(res.folded)

        for evil in ("(a|aa)+$", r"(.|\s)*$", "((a+))+$", "(a+)+$"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {evil}"):
                vault.search(res.slot_id, evil)

        # >64 KiB line falls back to literal case-insensitive search and still finds the needle
        out = vault.search(res.slot_id, "needle_token_98")
        self.assertIn("NEEDLE_TOKEN_98", out)

    def test_p0_resolve_vault_dir_priority_and_safe_fallback(self) -> None:
        import os
        from unittest import mock
        from unbloat.vault import _default_user_vault_dir, _is_system_or_install_dir, resolve_vault_dir

        # Explicit root_dir wins over everything
        explicit = self.root / "custom_vault"
        self.assertEqual(resolve_vault_dir(explicit), explicit.resolve())

        # UNBLOAT_DIR wins over cwd
        env_vault = self.root / "env_vault"
        with mock.patch.dict(os.environ, {"UNBLOAT_DIR": str(env_vault)}):
            self.assertEqual(resolve_vault_dir(), env_vault.resolve())

        # Without project markers, prefer_user_dir=True falls back to OS user cache dir
        bare_dir = self.root / "bare_dir"
        bare_dir.mkdir()
        with mock.patch.dict(os.environ, {"UNBLOAT_DIR": ""}, clear=False):
            with mock.patch("pathlib.Path.cwd", return_value=bare_dir):
                self.assertEqual(resolve_vault_dir(prefer_user_dir=True), _default_user_vault_dir())
                self.assertEqual(resolve_vault_dir(prefer_user_dir=False), (bare_dir / ".unbloat").resolve())

        # With a project marker (.git), prefer_user_dir=True uses cwd/.unbloat
        proj_dir = self.root / "proj_dir"
        (proj_dir / ".git").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"UNBLOAT_DIR": ""}, clear=False):
            with mock.patch("pathlib.Path.cwd", return_value=proj_dir):
                self.assertEqual(resolve_vault_dir(prefer_user_dir=True), (proj_dir / ".unbloat").resolve())

        # System/IDE install dir detection
        self.assertTrue(_is_system_or_install_dir(Path(r"C:\Users\alice\AppData\Local\Programs\Antigravity")))
        self.assertTrue(_is_system_or_install_dir(Path(r"C:\Program Files\SomeApp")))
        self.assertTrue(_is_system_or_install_dir(Path(r"C:\Windows\System32")))

    def test_p0_mcp_path_allowlist_and_sensitive_dirs(self) -> None:
        import os
        from unittest import mock
        from unbloat.mcp_server import _validate_mcp_file_path

        fake_home = self.root / "fake_home"
        ssh_key = fake_home / ".ssh" / "id_rsa"
        ssh_key.parent.mkdir(parents=True)
        ssh_key.write_text("dummy key\n" * 80, encoding="utf-8")

        allowed_dir = self.root / "workspace"
        allowed_dir.mkdir()
        ok_file = allowed_dir / "app.log"
        ok_file.write_text("log line\n" * 80, encoding="utf-8")
        outside_file = self.root / "outside.log"
        outside_file.write_text("outside\n" * 80, encoding="utf-8")

        vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)
        srv = UnbloatMCPServer(vault=vault)

        # Default mode blocks ~/.ssh
        with mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": ""}, clear=False):
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                with self.assertRaises(PermissionError):
                    _validate_mcp_file_path(str(ssh_key))
                resp = srv.handle_request(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "unbloat_fold", "arguments": {"path": str(ssh_key)}}}
                )
                assert resp is not None
                self.assertTrue(resp["result"].get("isError"))

        # Explicit UNBLOAT_ALLOWED_ROOTS allows workspace and rejects outside
        with mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": str(allowed_dir)}, clear=False):
            self.assertEqual(_validate_mcp_file_path(str(ok_file)), ok_file.resolve())
            with self.assertRaises(PermissionError):
                _validate_mcp_file_path(str(outside_file))

        # Explicitly allowing ~/.ssh permits it
        with mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": str(ssh_key.parent)}, clear=False):
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                self.assertEqual(_validate_mcp_file_path(str(ssh_key)), ssh_key.resolve())

    def test_p1_vault_atomic_write_retry_and_dedup_utime(self) -> None:
        import os
        import time
        from unittest import mock

        vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)
        target = self.root / "retry_test.txt"
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src: str, dst: Path) -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("locked by antivirus")
            real_replace(src, dst)

        with mock.patch("os.replace", side_effect=flaky_replace):
            vault._atomic_write(target, "ok")
        self.assertEqual(target.read_text(encoding="utf-8"), "ok")
        self.assertEqual(calls["n"], 3)

        # Dedup hit refreshes mtime so prune(keep_newest=1) keeps the active slot
        r1 = vault.fold("\n".join(f"alpha line {i}" for i in range(80)), label="a.log")
        r2 = vault.fold("\n".join(f"beta line {i}" for i in range(80)), label="b.log")
        p1 = vault.slots_dir / f"{r1.slot_id}.json"
        p2 = vault.slots_dir / f"{r2.slot_id}.json"
        old = time.time() - 3600
        os.utime(p1, (old, old))
        os.utime(p2, (old + 60, old + 60))
        # Re-fold r1 (dedup hit) -> touches p1 mtime to now
        r1_again = vault.fold("\n".join(f"alpha line {i}" for i in range(80)), label="a.log")
        self.assertTrue(r1_again.deduplicated)
        vault.prune(keep_newest=1)
        self.assertTrue(p1.exists())
        self.assertFalse(p2.exists())

    def test_p1_api_proxy_locked_session_not_evicted_and_chunked_eof(self) -> None:
        import socket
        import threading
        from unbloat.api_proxy import APIProxyState, create_api_proxy_server

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        state = APIProxyState(upstream="http://127.0.0.1:9", vault=vault, max_sessions=1, session_ttl_seconds=10)
        lock = state.session_lock_for("locked_s")
        state.is_cache_hot_and_touch("locked_s", now=100.0)
        state.sticky_map_for("locked_s", now=100.0)["k"] = "v"

        with lock:
            # Even past TTL and max_sessions=1, locked session must not be evicted
            self.assertEqual(state.stats(now=500.0)["proxy"]["active_sessions"], 1)
            state.sticky_map_for("other_s", now=500.0)["k2"] = "v2"
            self.assertIn("locked_s", state._sticky_digests)
            self.assertIn("locked_s", state._session_locks)

        # Premature EOF in chunked request body -> 413 error (ValueError handled)
        server = create_api_proxy_server(
            host="127.0.0.1", port=0, upstream="http://127.0.0.1:9", mode="observe", vault=vault
        )
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(
                    b"POST /v1/messages HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: close\r\n\r\n"
                    b"10\r\nshort"
                )
                sock.shutdown(socket.SHUT_WR)
                resp = sock.recv(4096)
            self.assertIn(b"413", resp.splitlines()[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_p1_hooks_cli_timeout_and_proxy_hardening(self) -> None:
        import io
        from unittest import mock
        from unbloat.cli import main as cli_main
        from unbloat.hooks import handle_post_tool, handle_pre_tool_bash
        from unbloat.proxy import MCPFoldingProxy

        # Hooks skip streaming/watch/interactive flags and bare vitest
        for skip_cmd in ("docker logs -f app", "kubectl logs --follow pod", "jest --watch", "pytest --pdb", "vitest"):
            self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": skip_cmd}}))
        # But still wrap non-interactive vitest run and pytest
        wrapped = handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": "vitest run"}})
        self.assertIsNotNone(wrapped)

        # handle_post_tool marks api activity even when below threshold
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        self.assertEqual(vault.stats()["last_api_call_at"], 0.0)
        out = handle_post_tool({"tool_name": "mcp__x__tiny", "tool_response": "tiny"}, vault=vault, threshold_tokens=400)
        self.assertIsNone(out)
        self.assertGreater(vault.stats()["last_api_call_at"], 0.0)

        # CLI `unbloat run --timeout` returns 124 cleanly
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["--dir", str(self.root / ".unbloat"), "run", "--timeout", "0.2", "--", sys.executable, "-c", "import time; time.sleep(5)"])
        self.assertEqual(rc, 124)
        self.assertIn("timed out", buf.getvalue())

        # MCPFoldingProxy caps _pending at 1024
        proxy = MCPFoldingProxy(vault=vault)
        for i in range(1100):
            proxy.handle_client_message({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "foo"}})
        self.assertLessEqual(len(proxy._pending), 1024)

    def test_p1_audit_honesty_tool_result_only_dedup_compaction_and_codex(self) -> None:
        from unbloat.audit import audit_transcripts

        big_payload = "\n".join(f"ERROR line {i}: worker pool saturated on shard {i % 7}" for i in range(120))
        # 1. Claude Code: only tool_result:* counts as foldable bloat; deduplicates message.id; skips sidechain
        cc_file = self.root / "cc.jsonl"
        rows = [
            {"type": "user", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": big_payload}},
            {
                "type": "assistant",
                "timestamp": "2026-12-20T10:00:05Z",
                "message": {
                    "id": "msg_dup_1",
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tu1", "name": "bash", "input": {"cmd": big_payload}}],
                    "usage": {"input_tokens": 500, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 0},
                },
            },
            # Duplicate streaming chunk with same message.id must not double-count usage
            {
                "type": "assistant",
                "timestamp": "2026-12-20T10:00:06Z",
                "message": {
                    "id": "msg_dup_1",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "running"}],
                    "usage": {"input_tokens": 500, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 0},
                },
            },
            # Sidechain entry must be skipped completely
            {
                "type": "assistant",
                "isSidechain": True,
                "timestamp": "2026-12-20T10:00:07Z",
                "message": {
                    "id": "msg_side",
                    "role": "assistant",
                    "content": "sidechain",
                    "usage": {"input_tokens": 9999, "cache_creation_input_tokens": 9999, "cache_read_input_tokens": 0},
                },
            },
            # Tool result on turn 2 (will be compacted on turn 3)
            {
                "type": "user",
                "timestamp": "2026-12-20T10:00:10Z",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": big_payload}]},
            },
            # Compaction reset: reported prefix drops from 5000 -> 1000 (< 60%)
            {
                "type": "assistant",
                "timestamp": "2026-12-20T10:00:15Z",
                "message": {"id": "msg_2", "role": "assistant", "content": "done", "usage": {"input_tokens": 5000}},
            },
            {
                "type": "user",
                "timestamp": "2026-12-20T10:00:20Z",
                "message": {"role": "user", "content": "post-compact 1"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-20T10:00:25Z",
                "message": {"id": "msg_3", "role": "assistant", "content": "ok", "usage": {"input_tokens": 1000}},
            },
            {
                "type": "user",
                "timestamp": "2026-12-20T10:00:30Z",
                "message": {"role": "user", "content": "post-compact 2"},
            },
        ]
        cc_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        rep = audit_transcripts([cc_file], threshold_tokens=100)
        # Only tool_result:bash is a bloat bomb (user:message and tool_use:bash are excluded)
        self.assertEqual(len(rep["top_bloat_bombs"]), 1)
        self.assertEqual(rep["top_bloat_bombs"][0]["label"], "tool_result:bash")
        # Cache writes counted once for msg_dup_1 (2000), sidechain (9999) skipped
        self.assertEqual(rep["reported_cache_write_tokens"], 2000)
        # Compaction cut off remaining_turns before the post-compact turns
        self.assertLess(rep["top_bloat_bombs"][0]["remaining_turns"], rep["total_turns"] - 1)

        # 2. Codex reported_prefix does not double-count cache_write_input_tokens
        codex_file = self.root / "rollout-codex.jsonl"
        codex_rows = [
            {"type": "response_item", "timestamp": "2026-12-20T10:00:00Z", "payload": {"type": "message", "role": "user", "content": "hi"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-20T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 4000,
                            "cache_write_input_tokens": 3000,
                        }
                    },
                },
            },
        ]
        codex_file.write_text("\n".join(json.dumps(r) for r in codex_rows) + "\n", encoding="utf-8")
        crep = audit_transcripts([codex_file])
        # Prefix for the turn with usage must be 10000, not 13000
        self.assertLess(crep["cumulative_replay_tokens"], 11000)

    def test_p1_vault_accounting_honesty(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)

        # 1. Identical board_set avoids 0 tokens; board_get adds to footprint
        vault.board_set("spec", "hello world\n" * 50)
        b_same = vault.board_set("spec", "hello world\n" * 50)
        self.assertEqual(b_same["avoided_tokens"], 0)
        vault.board_get("spec")
        st = vault.stats()
        self.assertEqual(st["board_tokens_avoided"], 0)
        self.assertGreater(st["board_tokens_spent"], 0)
        self.assertGreaterEqual(st["total_unbloat_footprint_tokens"], st["board_tokens_spent"])

        # 2. branch_resolve called twice does not double-count and records conclusion_tokens
        vault.branch_start("exp", "test")
        vault.branch_note("exp", "dead end attempt " * 80)
        vault.branch_resolve("exp", "verified conclusion")
        st1 = vault.stats()
        self.assertEqual(vault._load_ledger()["branches_resolved"], 1)
        self.assertGreater(st1["branch_tokens_spent"], 0)
        vault.branch_resolve("exp", "verified conclusion again")
        st2 = vault.stats()
        self.assertEqual(vault._load_ledger()["branches_resolved"], 1)
        self.assertEqual(st2["branch_tokens_quarantined"], st1["branch_tokens_quarantined"])

        # 3. Repeated cached-ref fold does not inflate raw_tokens_ingested; tracks cached_ref_folds
        vault2 = UnbloatVault(root_dir=self.root / ".unbloat2", min_fold_tokens=40)
        blob = "\n".join(f"INFO line {i}: status ok" for i in range(80))
        r1 = vault2.fold(blob, label="dup.log")
        raw_after_first = vault2.stats()["raw_tokens_ingested"]
        r2 = vault2.fold(blob, label="dup.log")
        self.assertTrue(r2.deduplicated)
        st_dup = vault2.stats()
        self.assertEqual(st_dup["raw_tokens_ingested"], raw_after_first)
        self.assertEqual(st_dup["cached_ref_folds"], 1)

        # 4. fold_net_saved can be negative when unfold exceeds raw_tokens_ingested
        vault2.unfold(r1.slot_id, start_line=1, end_line=80)
        vault2.unfold(r1.slot_id, start_line=1, end_line=80)
        st_neg = vault2.stats()
        self.assertLess(st_neg["fold_net_saved"], 0)


class TestUnbloatV099Features(unittest.TestCase):
    """Regression and stress tests for v0.9.9 pre-1.0 hardening."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_api_proxy_responses_api_folding_and_session_key(self) -> None:
        import http.client
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unbloat.api_proxy import create_api_proxy_server, derive_session_key, rewrite_request_payload

        # 1. derive_session_key isolates Responses API sessions via `instructions` + first user item
        r_a = {
            "model": "gpt-5-codex",
            "instructions": "You are repo auditor A.",
            "input": [{"type": "message", "role": "user", "content": "check tests"}],
        }
        r_b = {
            "model": "gpt-5-codex",
            "instructions": "You are repo auditor B.",
            "input": [{"type": "message", "role": "user", "content": "check tests"}],
        }
        self.assertNotEqual(derive_session_key(r_a), derive_session_key(r_b))

        # 2. rewrite_request_payload folds bulky function_call_output and keeps type, call_id, sticky digest
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        big_out = "\n".join(f"2026-12-23T12:00:{i%60:02d}Z INFO worker step={i} status=ok" for i in range(160))
        payload = {
            "model": "gpt-5-codex",
            "instructions": "Be thorough.",
            "input": [
                {"type": "message", "role": "user", "content": "run tests"},
                {"type": "function_call", "call_id": "call_1", "name": "run_shell", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call_1", "output": big_out},
            ],
        }
        sticky: dict[str, str] = {}
        rewritten, n_folded, saved = rewrite_request_payload(
            payload, vault=vault, threshold_tokens=100, mode="cache-safe", cache_is_hot=False, sticky_digests=sticky
        )
        self.assertEqual(n_folded, 1)
        self.assertGreater(saved, 200)
        item = rewritten["input"][2]
        self.assertEqual(item["type"], "function_call_output")
        self.assertEqual(item["call_id"], "call_1")
        self.assertTrue(item["output"].startswith("[UNBLOAT:"))
        self.assertIn("api:run_shell", item["output"])

        # Sticky replay on subsequent hot-cache turn preserves byte-identical digest
        payload_turn2 = {
            "model": "gpt-5-codex",
            "instructions": "Be thorough.",
            "input": [
                *payload["input"],
                {"type": "message", "role": "assistant", "content": "checking"},
                {"type": "message", "role": "user", "content": "continue"},
            ],
        }
        rewritten2, n_folded2, _ = rewrite_request_payload(
            payload_turn2, vault=vault, threshold_tokens=100, mode="cache-safe", cache_is_hot=True, sticky_digests=sticky
        )
        self.assertEqual(n_folded2, 1)
        self.assertEqual(rewritten2["input"][2]["output"], item["output"])

        # 3. End-to-end HTTP POST /v1/responses through api-proxy
        received: list[dict] = []

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                received.append(json.loads(raw.decode("utf-8")))
                resp = json.dumps({"id": "resp_1", "output": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        up_srv = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        up_thread = threading.Thread(target=up_srv.serve_forever, daemon=True)
        up_thread.start()
        proxy_srv = create_api_proxy_server(
            host="127.0.0.1",
            port=0,
            upstream=f"http://127.0.0.1:{up_srv.server_address[1]}",
            vault=vault,
            threshold_tokens=100,
        )
        proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
        proxy_thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_address[1], timeout=5)
            body = json.dumps(payload).encode("utf-8")
            conn.request("POST", "/v1/responses", body=body, headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 200)
            conn.close()
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()
            up_srv.shutdown()
            up_srv.server_close()
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0]["input"][2]["output"].startswith("[UNBLOAT:"))

    def test_api_proxy_ssrf_and_traversal_hardening(self) -> None:
        import socket
        import threading
        from unbloat.api_proxy import _is_safe_request_target, create_api_proxy_server

        bad_targets = [
            "/\\evil.com/v1/messages",
            "/@evil.com/v1/messages",
            "/v1/../admin",
            "/v1/%2e%2e/admin",
            "/v1/%252e%252e/admin",
            "/v1/%5cevil.com",
            "/v1/messages\x00evil",
            "//evil.com/v1/messages",
            "http://evil.com/v1/messages",
        ]
        for target in bad_targets:
            self.assertFalse(_is_safe_request_target(target), f"Expected unsafe target to be rejected: {target!r}")
        self.assertTrue(_is_safe_request_target("/v1/messages?beta=true"))
        self.assertTrue(_is_safe_request_target("/v1/responses"))

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        proxy_srv = create_api_proxy_server(
            host="127.0.0.1",
            port=0,
            upstream="http://127.0.0.1:9",
            vault=vault,
        )
        t = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
        t.start()
        try:
            for raw_path in ("/\\evil.com", "/@evil.com/v1/messages", "/v1/%2e%2e/secret"):
                with socket.create_connection(("127.0.0.1", proxy_srv.server_address[1]), timeout=5) as sock:
                    sock.sendall(f"GET {raw_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii"))
                    resp = sock.recv(1024).decode("iso-8859-1", errors="replace")
                self.assertIn("400", resp.splitlines()[0], f"Expected 400 for {raw_path}, got: {resp!r}")
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()

    def test_audit_compaction_marker_without_reported_prefix(self) -> None:
        from unbloat.audit import audit_transcripts

        big_tool = "\n".join(f"2026-12-23T10:00:{i%60:02d}Z INFO job={i} status=ok" for i in range(140))
        # 5 user turns total, no reported_prefix on any turn; explicit compaction marker before turn 3
        tr = self.root / "compact_no_usage.jsonl"
        tr.write_text(
            "\n".join(
                [
                    json.dumps({"role": "user", "content": "turn 1", "timestamp": 1.0}),
                    json.dumps({"role": "tool", "content": big_tool, "timestamp": 2.0}),
                    json.dumps({"role": "user", "content": "turn 2", "timestamp": 3.0}),
                    json.dumps({"type": "compact_boundary", "timestamp": 4.0}),
                    json.dumps({"role": "system", "content": "<CONTEXT_SUMMARY>summary</CONTEXT_SUMMARY>", "timestamp": 4.5}),
                    json.dumps({"role": "user", "content": "turn 3 after compact", "timestamp": 5.0}),
                    json.dumps({"role": "user", "content": "turn 4 after compact", "timestamp": 6.0}),
                    json.dumps({"role": "user", "content": "turn 5 after compact", "timestamp": 7.0}),
                ]
            ),
            encoding="utf-8",
        )
        rep = audit_transcripts([tr], threshold_tokens=100)
        self.assertEqual(rep["sessions_audited"], 1)
        self.assertEqual(rep["total_turns"], 5)
        self.assertEqual(len(rep["top_bloat_bombs"]), 1)
        # Tool result sits in turn idx=1; compaction is at turn idx=2, so remaining_turns must be 1 (not 4!)
        self.assertEqual(rep["top_bloat_bombs"][0]["remaining_turns"], 1)

    def test_mcp_symlink_escape_and_junction_vault_guard(self) -> None:
        import os
        from unittest import mock
        from unbloat.mcp_server import _validate_mcp_file_path
        from unbloat.vault import _is_system_or_install_dir, resolve_vault_dir

        allowed_dir = self.root / "workspace"
        outside_dir = self.root / "outside"
        fake_home = self.root / "fake_home"
        fake_ssh = fake_home / ".ssh"
        allowed_dir.mkdir()
        outside_dir.mkdir()
        fake_ssh.mkdir(parents=True)
        secret_outside = outside_dir / "secret.txt"
        secret_outside.write_text("top secret", encoding="utf-8")
        ssh_key = fake_ssh / "id_rsa"
        ssh_key.write_text("PRIVATE KEY", encoding="utf-8")

        # 1. Symlink inside allowed_dir pointing outside must be rejected via realpath
        link_out = allowed_dir / "escape.txt"
        with mock.patch("os.path.realpath", side_effect=lambda p: str(secret_outside) if Path(p).name == "escape.txt" else os.path.abspath(p)):
            with mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": str(allowed_dir)}):
                with self.assertRaises(PermissionError):
                    _validate_mcp_file_path(str(link_out))

        # 2. Symlink inside allowed parent (even if UNBLOAT_ALLOWED_ROOTS=home) pointing into ~/.ssh must be rejected
        link_ssh = fake_home / "innocent_link.txt"
        with (
            mock.patch("pathlib.Path.home", return_value=fake_home),
            mock.patch("os.path.realpath", side_effect=lambda p: str(ssh_key) if Path(p).name == "innocent_link.txt" else os.path.abspath(p)),
            mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": str(fake_home)}),
        ):
            with self.assertRaises(PermissionError):
                _validate_mcp_file_path(str(link_ssh))

        # 3. Windows junction/symlink pointing into Program Files must be flagged by _is_system_or_install_dir
        fake_cwd = self.root / "ide_junction"
        fake_cwd.mkdir()
        real_realpath = os.path.realpath

        def _fake_realpath(p: object, **kwargs: object) -> str:
            if Path(str(p)).name == "ide_junction":
                return r"C:\Program Files\SomeIDE\resources"
            return real_realpath(str(p), **kwargs)

        with mock.patch("os.path.realpath", side_effect=_fake_realpath):
            self.assertTrue(_is_system_or_install_dir(fake_cwd))
            with mock.patch("pathlib.Path.cwd", return_value=fake_cwd), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UNBLOAT_DIR", None)
                resolved = resolve_vault_dir()
                self.assertNotEqual(resolved, (fake_cwd / ".unbloat").resolve())

    def test_vault_multiprocess_stress_fold_unfold_prune(self) -> None:
        import os

        vault_dir = self.root / ".unbloat_mp"
        worker_script = (
            "import sys\n"
            "from unbloat.vault import UnbloatVault\n"
            "v = UnbloatVault(root_dir=sys.argv[1], min_fold_tokens=30)\n"
            "wid = int(sys.argv[2])\n"
            "for i in range(6):\n"
            "    body = '\\n'.join(f'worker={wid} iter={i} line={j} payload=ok' for j in range(60))\n"
            "    res = v.fold(body, label=f'w{wid}_{i}.log')\n"
            "    assert res.folded\n"
            "    out = v.unfold(res.slot_id, start_line=1, end_line=5)\n"
            "    assert f'worker={wid}' in out\n"
            "    if i % 3 == 0:\n"
            "        v.prune(max_age_days=365)\n"
        )
        env = dict(os.environ)
        src_path = str(ROOT / "src")
        env["PYTHONPATH"] = src_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_script, str(vault_dir), str(wid)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for wid in range(4)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=45)
            self.assertEqual(proc.returncode, 0, f"Worker failed (rc={proc.returncode}): {err}\n{out}")

        # Verify ledger.json is valid JSON and recorded every single fold/unfold without lost updates
        ledger = json.loads((vault_dir / "ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["folds_count"], 24)
        self.assertEqual(ledger["unfolds_count"], 24)


class TestUnbloatV0910Features(unittest.TestCase):
    """Regression tests for v0.9.10: preserve_fields, preserve_patterns, and _run_captured pipe cleanup."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_preserve_fields_json_nested_and_top_level_verbatim_with_anchors(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        tx_hash = "0x" + "a1b2c3d4" * 8  # 66 chars
        contract = "0x" + "deadbeef" * 5  # 42 chars
        payload = {
            "status": "confirmed",
            "txHash": tx_hash,
            "receipt": {
                "blockNumber": 21900123,
                "contractAddress": contract,
                "logs": [{"index": i, "topic": f"0x{i:064x}", "data": "0x" + "ff" * 40} for i in range(40)],
            },
        }
        raw_json = json.dumps(payload, indent=2)
        res = vault.fold(
            content=raw_json,
            label="tx_receipt.json",
            preserve_fields=["txHash", "contractAddress"],
        )
        self.assertTrue(res.folded)
        self.assertIn("Preserved Fields:", res.rendered)
        self.assertIn(f"txHash={tx_hash}", res.rendered)
        self.assertIn(f"contractAddress={contract}", res.rendered)
        # Verify exact 1-based line anchors match the actual lines in the JSON
        lines = raw_json.split("\n")
        tx_line = next(i for i, ln in enumerate(lines, 1) if tx_hash in ln)
        addr_line = next(i for i, ln in enumerate(lines, 1) if contract in ln)
        self.assertIn(f"[L{tx_line}] txHash={tx_hash}", res.rendered)
        self.assertIn(f"[L{addr_line}] contractAddress={contract}", res.rendered)

    def test_preserve_patterns_long_log_lines_dedup_and_redos_rejection(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        tx_hash = "0x" + "12345678" * 8  # 66 chars
        contract = "0x" + "abcdef01" * 5  # 42 chars
        padding = "x" * 340
        log_lines = [f"2026-12-25T10:00:{i%60:02d}Z INFO worker step={i} pad={padding}" for i in range(60)]
        log_lines[10] = f"2026-12-25T10:00:10Z INFO settle pad={padding} tx={tx_hash} addr={contract} ok=true"
        # Duplicate occurrence later in the log should be deduplicated
        log_lines[35] = f"2026-12-25T10:00:35Z INFO confirm pad={padding} tx={tx_hash} addr={contract} done=true"
        raw_log = "\n".join(log_lines)

        res = vault.fold(
            content=raw_log,
            label="chain_worker.log",
            preserve_patterns=[r"0x[0-9a-fA-F]{64}", r"0x[0-9a-fA-F]{40}"],
        )
        self.assertTrue(res.folded)
        self.assertIn("Preserved Values:", res.rendered)
        self.assertIn(f"[L11] {tx_hash}", res.rendered)
        self.assertIn(f"[L11] {contract}", res.rendered)
        # Deduped: tx_hash should appear only once in Preserved Values
        preserved_section = res.rendered.split("Preserved Values:", 1)[1]
        self.assertEqual(preserved_section.count(tx_hash), 1)
        self.assertEqual(preserved_section.count(contract), 1)

        # ReDoS nested-quantifier pattern must be cleanly rejected with ValueError
        with self.assertRaises(ValueError):
            vault.fold(content=raw_log, label="chain_worker.log", preserve_patterns=[r"(a+)+$"])

    def test_default_fold_without_preserve_is_identical(self) -> None:
        v1 = UnbloatVault(root_dir=self.root / ".unbloat_a")
        v2 = UnbloatVault(root_dir=self.root / ".unbloat_b")
        blob = "\n".join(f"2026-12-25T10:00:{i%60:02d}Z INFO worker step={i} status=ok" for i in range(120))
        r1 = v1.fold(content=blob, label="app.log")
        r2 = v2.fold(content=blob, label="app.log", preserve_fields=None, preserve_patterns=None)
        self.assertEqual(r1.rendered, r2.rendered)
        self.assertNotIn("Preserved Fields:", r1.rendered)
        self.assertNotIn("Preserved Values:", r1.rendered)

    def test_run_captured_timeout_emits_no_resource_warning(self) -> None:
        import gc
        import warnings
        from unbloat.cli import _run_captured

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            _code, _out, _err, timed_out = _run_captured(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=0.3,
            )
            gc.collect()
        self.assertTrue(timed_out)
        res_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(res_warnings, [], f"Unexpected ResourceWarning(s): {res_warnings}")


class TestUnbloatV0911Hardening(unittest.TestCase):
    """Regression tests for the 16 audit findings fixed in v0.9.11."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_unbloat_run_prevalidates_preserve_pattern_returns_exit_2(self) -> None:
        from unbloat.cli import main

        # Invalid/ReDoS preserve pattern must fail BEFORE running the subprocess with exit code 2
        marker = self.root / "should_not_exist.txt"
        rc = main(
            [
                "--dir",
                str(self.root / ".unbloat"),
                "run",
                "--preserve-pattern",
                "(a+)+$",
                "--",
                sys.executable,
                "-c",
                f"open({str(marker)!r}, 'w').write('ran')",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertFalse(marker.exists())

    def test_preserve_patterns_long_line_no_match_and_redact_never_leaks_secret(self) -> None:
        import time

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        # 1. Long line with `a.*b` no-match must finish quickly (capped to MAX_REGEX_LINE_CHARS)
        long_line = "a" * 200_000
        blob = "\n".join([long_line] + [f"2026-12-25T10:00:{i%60:02d}Z INFO row={i}" for i in range(60)])
        t0 = time.monotonic()
        res = vault.fold(content=blob, label="big.log", preserve_patterns=[r"a.*b"])
        elapsed = time.monotonic() - t0
        self.assertTrue(res.folded)
        self.assertLess(elapsed, 1.0)

        # 2. --redact + --preserve-pattern must never leak the original secret
        fake_secret = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        secret_log = "\n".join(
            [f"2026-12-25T10:00:{i%60:02d}Z INFO step={i} status=ok" for i in range(60)]
            + [f"2026-12-25T10:00:59Z WARN auth_header={fake_secret}"]
        )
        res_red = vault.fold(
            content=secret_log,
            label="secret.log",
            redact_secrets=True,
            preserve_patterns=[r"sk-ant-[A-Za-z0-9]+"],
        )
        self.assertTrue(res_red.folded)
        self.assertNotIn(fake_secret, res_red.rendered)

    def test_preserve_budget_tokens_input_caps_and_jsonl_escaped_quotes(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat")

        # 1. Input caps: >32 fields, >128 char field name, >32 patterns
        with self.assertRaises(ValueError):
            vault.fold(content="x\n" * 80, preserve_fields=[f"f{i}" for i in range(33)])
        with self.assertRaises(ValueError):
            vault.fold(content="x\n" * 80, preserve_fields=["a" * 129])
        with self.assertRaises(ValueError):
            vault.fold(content="x\n" * 80, preserve_patterns=[f"p{i}" for i in range(33)])

        # 2. JSONL per-line parsing and escaped quotes in log key=value
        tx1 = "0x" + "aa" * 32
        tx2 = "0x" + "bb" * 32
        lines = [json.dumps({"event": "tick", "i": i, "pad": "z" * 40}) for i in range(50)]
        lines[5] = json.dumps({"event": "tx", "nested": {"txHash": tx1}})
        lines[10] = f'2026-12-25T10:00:10Z INFO msg="quoted \\"inner\\" text" txHash="{tx2}"'
        res_jsonl = vault.fold(content="\n".join(lines), label="stream.jsonl", preserve_fields=["txHash", "msg"])
        self.assertTrue(res_jsonl.folded)
        self.assertIn(f"[L6] txHash={tx1}", res_jsonl.rendered)
        self.assertIn(f"[L11] txHash={tx2}", res_jsonl.rendered)
        self.assertIn(r'quoted \"inner\" text', res_jsonl.rendered)

        # 3. budget_tokens shrinks preserve blocks to fit within budget
        many_tx = "\n".join(f"2026-12-25T10:00:{i%60:02d}Z INFO txHash=0x{i:064x} note=worker_{i}" for i in range(60))
        res_full = vault.fold(
            content=many_tx,
            label="many_tx_full.log",
            allow_cached_ref=False,
            preserve_fields=["txHash"],
            preserve_patterns=[r"0x[0-9a-f]{64}"],
        )
        res_budget = vault.fold(
            content=many_tx,
            label="many_tx_budget.log",
            allow_cached_ref=False,
            budget_tokens=450,
            preserve_fields=["txHash"],
            preserve_patterns=[r"0x[0-9a-f]{64}"],
        )
        self.assertTrue(res_budget.folded)
        self.assertLess(res_budget.emitted_tokens, res_full.emitted_tokens)
        self.assertLessEqual(res_budget.emitted_tokens, 460)

    def test_mcp_preserve_single_string_and_invalid_type_rejection(self) -> None:
        from unbloat.mcp_server import UnbloatMCPServer

        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        srv = UnbloatMCPServer(vault)
        tx = "0x" + "cafe" * 16
        blob = "\n".join([f"2026-12-25T10:00:{i%60:02d}Z INFO row={i}" for i in range(60)] + [f"txHash={tx}"])

        # Single string accepted as [str]
        reply = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_fold",
                    "arguments": {"content": blob, "label": "mcp.log", "preserve_fields": "txHash"},
                },
            }
        )
        assert reply is not None
        self.assertIn("result", reply)
        text = reply["result"]["content"][0]["text"]
        self.assertIn(f"txHash={tx}", text)

        # Invalid non-str/non-list type returns JSON-RPC error (not silently ignored)
        err_reply = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_fold",
                    "arguments": {"content": blob, "label": "mcp.log", "preserve_patterns": 12345},
                },
            }
        )
        assert err_reply is not None
        self.assertTrue(err_reply.get("result", {}).get("isError"))
        self.assertIn("preserve_patterns", err_reply["result"]["content"][0]["text"])

    def test_api_proxy_malformed_cl_400_hop_by_hop_and_oversized_response_502_and_waiters(self) -> None:
        import http.client
        import socket
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        from unbloat.api_proxy import APIProxyState, _hop_by_hop_headers, create_api_proxy_server

        # 1. Dynamic Connection hop-by-hop headers (RFC 9110)
        hop = _hop_by_hop_headers({"Connection": "keep-alive, X-Custom-Hop, X-Foo"})
        self.assertIn("x-custom-hop", hop)
        self.assertIn("x-foo", hop)

        # 2. Active waiters prevent pruning/eviction
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        state = APIProxyState(
            upstream="http://127.0.0.1:9",
            vault=vault,
            max_sessions=1,
            session_ttl_seconds=10,
        )
        state.is_cache_hot_and_touch("s_busy", now=100.0)
        state.sticky_map_for("s_busy", now=100.0)["k"] = "v"
        with state.hold_session_lock("s_busy"):
            # Even far past TTL, busy session with active waiter is not pruned
            st = state.stats(now=5000.0)
            self.assertEqual(st["proxy"]["active_sessions"], 1)
            self.assertIn("s_busy", state._sticky_digests)

        # 3. Malformed Content-Length -> 400 + Connection closed, and oversized upstream response -> 502
        class BigUpstream(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                body = b"A" * 2048
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        up_srv = ThreadingHTTPServer(("127.0.0.1", 0), BigUpstream)
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()
        proxy_srv = create_api_proxy_server(
            host="127.0.0.1",
            port=0,
            upstream=f"http://127.0.0.1:{up_srv.server_address[1]}",
            vault=vault,
        )
        threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
        try:
            with socket.create_connection(("127.0.0.1", proxy_srv.server_address[1]), timeout=5) as sock:
                sock.sendall(
                    b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: notanint\r\n\r\n"
                )
                resp = sock.recv(1024).decode("iso-8859-1", errors="replace")
            self.assertIn("400", resp.splitlines()[0])

            # Oversized upstream response returns 502 when cap is exceeded
            with mock.patch("unbloat.api_proxy.MAX_PROXY_BODY_BYTES", 512):
                conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_address[1], timeout=5)
                conn.request("GET", "/v1/models")
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 502)
                conn.close()
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()
            up_srv.shutdown()
            up_srv.server_close()

    def test_proxy_content_length_bounds_bool_id_and_strict_utf8(self) -> None:
        import io
        from unbloat.proxy import MCPFoldingProxy, _decode_frame, read_jsonrpc_message

        # Negative and oversized Content-Length raise ValueError
        with self.assertRaises(ValueError):
            read_jsonrpc_message(io.BytesIO(b"Content-Length: -5\r\n\r\n"))
        with self.assertRaises(ValueError):
            read_jsonrpc_message(io.BytesIO(b"Content-Length: 999999999\r\n\r\n"))

        # Strict UTF-8 rejects invalid bytes cleanly as None (skipped noise, no U+FFFD corruption)
        self.assertIsNone(_decode_frame(b'{"jsonrpc":"2.0","id":1,"bad":"\xff\xfe"}'))

        # Bool JSON-RPC id (True/False) must NOT collide with int 1/0 in _pending
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        proxy = MCPFoldingProxy(vault=vault, threshold_tokens=50)
        proxy.handle_client_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read"}})
        proxy.handle_client_message({"jsonrpc": "2.0", "id": True, "method": "tools/call", "params": {"name": "other"}})
        self.assertEqual(proxy._pending.get(1), ("tools/call", "read"))


class TestUnbloatV0920Features(unittest.TestCase):
    """Feature and parity tests for v0.9.20 (Pre-1.0 Release Candidate)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_config_discovery_fallback_toml_presets_precedence_and_init(self) -> None:
        import os
        from unittest import mock
        from unbloat.cli import main
        from unbloat.config import (
            InvalidConfigError,
            build_config_from_dict,
            discover_config_path,
            load_config,
            parse_toml_fallback,
        )

        # 1. Directly test Python 3.10 pure-stdlib TOML fallback parser
        sample_toml = '''
        # Project config comment
        [unbloat]
        preset = "onchain" # alias for web3
        redact_secrets = false
        min_fold_tokens = 120
        budget_tokens = 650
        max_vault_bytes = 52_428_800
        preserve_fields = [
            "customId", # trailing comment
            "txHash",
        ]
        preserve_patterns = [
            'req_[0-9a-zA-Z]{8,}',
        ]
        '''
        parsed_fb = parse_toml_fallback(sample_toml, source="test.toml")
        cfg = build_config_from_dict(parsed_fb)
        self.assertEqual(cfg.preset, "web3")
        self.assertFalse(cfg.redact_secrets)
        self.assertEqual(cfg.min_fold_tokens, 120)
        self.assertEqual(cfg.budget_tokens, 650)
        self.assertEqual(cfg.max_vault_bytes, 52428800)
        # Deduped preset + custom fields/patterns
        self.assertIn("txHash", cfg.preserve_fields)
        self.assertIn("contractAddress", cfg.preserve_fields)
        self.assertIn("customId", cfg.preserve_fields)
        self.assertEqual(cfg.preserve_fields.count("txHash"), 1)
        self.assertIn(r"0x[0-9a-fA-F]{64}", cfg.preserve_patterns)
        self.assertIn(r"req_[0-9a-zA-Z]{8,}", cfg.preserve_patterns)

        # Security and k8s presets
        cfg_sec = build_config_from_dict(parse_toml_fallback('preset = "security"\n'))
        self.assertTrue(cfg_sec.redact_secrets)
        self.assertIn("cve", cfg_sec.preserve_fields)
        cfg_k8s = build_config_from_dict(parse_toml_fallback('[unbloat]\npreset = "k8s"\n'))
        self.assertIn("pod", cfg_k8s.preserve_fields)
        self.assertIn("CrashLoopBackOff|OOMKilled|ImagePullBackOff|ErrImagePull", cfg_k8s.preserve_patterns)

        # Invalid TOML and ReDoS pattern raise InvalidConfigError with line info
        with self.assertRaises(InvalidConfigError) as ctx_syn:
            parse_toml_fallback('preset = "web3"\nbad_line_without_equals\n', source=".unbloat.toml")
        self.assertIn(":2:", str(ctx_syn.exception))
        with self.assertRaises(InvalidConfigError):
            build_config_from_dict({"preserve_patterns": ["(a+)+$"]})

        # 2. Upward auto-discovery stops at .git and respects explicit precedence
        repo_dir = self.root / "repo"
        sub_dir = repo_dir / "services" / "api"
        sub_dir.mkdir(parents=True)
        (repo_dir / ".git").mkdir()
        cfg_file = repo_dir / ".unbloat.toml"
        cfg_file.write_text('[unbloat]\npreset = "security"\n', encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNBLOAT_CONFIG", None)
            found = discover_config_path(start_dir=sub_dir)
            self.assertEqual(found, cfg_file)
            loaded = load_config(start_dir=sub_dir)
            assert loaded is not None
            self.assertTrue(loaded.redact_secrets)

        # Explicit Python/CLI arg overrides config (`redact_secrets=False` beats `security` preset)
        fake_key = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        secret_blob = "\n".join(
            [f"2026-12-29T10:00:{i%60:02d}Z INFO row={i} cve=CVE-2026-12345" for i in range(60)]
            + [f"token={fake_key}"]
        )
        v_cfg = UnbloatVault(root_dir=self.root / ".v_cfg", config=loaded)
        self.assertTrue(v_cfg.redact_secrets)
        r_default_redact = v_cfg.fold(secret_blob, label="a.log", allow_cached_ref=False)
        self.assertNotIn(fake_key, r_default_redact.rendered)
        self.assertIn("CVE-2026-12345", r_default_redact.rendered)
        r_override_no_redact = v_cfg.fold(
            secret_blob, label="b.log", redact_secrets=False, allow_cached_ref=False
        )
        self.assertIn(fake_key, v_cfg.restore(r_override_no_redact.slot_id))

        # 3. `unbloat init` writes starter config, refuses overwrite without --force, overwrites with --force
        init_cfg = self.root / "init_dir" / ".unbloat.toml"
        rc1 = main(["--config", str(init_cfg), "init", "--preset", "web3"])
        self.assertEqual(rc1, 0)
        self.assertTrue(init_cfg.is_file())
        self.assertIn('preset = "web3"', init_cfg.read_text(encoding="utf-8"))
        rc2 = main(["--config", str(init_cfg), "init", "--preset", "k8s"])
        self.assertEqual(rc2, 2)  # refused without --force
        rc3 = main(["--config", str(init_cfg), "init", "--preset", "k8s", "--force"])
        self.assertEqual(rc3, 0)
        self.assertIn('preset = "k8s"', init_cfg.read_text(encoding="utf-8"))

    def test_dedicated_jsonl_digest_anomalies_schema_and_preserve(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        tx_err = "0x" + "99" * 32
        rows = [
            json.dumps(
                {
                    "timestamp": f"2026-12-29T05:00:{i%60:02d}Z",
                    "level": "info",
                    "service": "indexer",
                    "status": 200,
                    "seq": i,
                }
            )
            for i in range(60)
        ]
        rows[24] = json.dumps(
            {
                "timestamp": "2026-12-29T05:00:24Z",
                "level": "error",
                "service": "indexer",
                "status": 503,
                "txHash": tx_err,
                "error": "rpc upstream timeout",
            }
        )
        raw_jsonl = "\n".join(rows)
        self.assertEqual(detect_content_type(raw_jsonl, "events.jsonl"), "jsonl")
        res = vault.fold(raw_jsonl, label="events.jsonl", preserve_fields=["txHash"])
        self.assertTrue(res.folded)
        self.assertEqual(res.content_type, "jsonl")
        self.assertIn("JSONL Stream: 60 records across 60 lines", res.rendered)
        self.assertIn("Schema (", res.rendered)
        self.assertIn("Timestamp Range (timestamp):", res.rendered)
        self.assertIn("Anomalies / Errors (1 record(s)):", res.rendered)
        self.assertIn("[L25]", res.rendered)
        self.assertIn("status=503", res.rendered)
        self.assertIn(f"[L25] txHash={tx_err}", res.rendered)

    def test_stack_trace_extraction_python_node_go_and_rust(self) -> None:
        base = [f"2026-12-29T06:00:{i%60:02d}Z INFO worker heartbeat={i}" for i in range(45)]

        # Python traceback (skips site-packages frame, points to app frame)
        py_log = list(base)
        py_log[10:17] = [
            "Traceback (most recent call last):",
            '  File "/app/src/orders.py", line 88, in create_order',
            "    db.execute(sql)",
            '  File "/usr/lib/python3.12/site-packages/pg/driver.py", line 412, in execute',
            "    raise ConnectionError('closed')",
            "ConnectionError: database socket closed",
        ]
        d_py = "\n".join(build_structural_digest("\n".join(py_log), "py.log").summary_lines)
        self.assertIn("Stack Traces (1 detected):", d_py)
        self.assertIn("Python ConnectionError: database socket closed", d_py)
        self.assertIn("[L12] /app/src/orders.py:88 in create_order", d_py)

        # Node / JS V8 stack trace (skips node_modules, points to src/auth.ts)
        js_log = list(base)
        js_log[15:19] = [
            "TypeError: Cannot read properties of undefined (reading 'id')",
            "    at parseJwt (/srv/node_modules/jwt/index.js:19:11)",
            "    at verifySession (/srv/src/auth.ts:54:17)",
            "    at processTicksAndRejections (node:internal/process/task_queues:95:5)",
        ]
        d_js = "\n".join(build_structural_digest("\n".join(js_log), "node.log").summary_lines)
        self.assertIn("Stack Traces (1 detected):", d_js)
        self.assertIn("JS/TS TypeError:", d_js)
        self.assertIn("/srv/src/auth.ts:54:17 in verifySession", d_js)

        # Go panic
        go_log = list(base)
        go_log[20:26] = [
            "panic: runtime error: index out of range [3] with length 3",
            "",
            "goroutine 18 [running]:",
            "runtime.gopanic()",
            "\t/usr/local/go/src/runtime/panic.go:914 +0x21f",
            "main.settleBatch()",
            "\t/workspace/cmd/worker/main.go:137 +0x9c",
        ]
        d_go = "\n".join(build_structural_digest("\n".join(go_log), "go.log").summary_lines)
        self.assertIn("Go panic: runtime error: index out of range", d_go)
        self.assertIn("/workspace/cmd/worker/main.go:137", d_go)

        # Rust panic
        rs_log = list(base)
        rs_log[25:27] = [
            "thread 'tokio-runtime-worker' panicked at src/engine.rs:209:13:",
            "called `Option::unwrap()` on a `None` value",
        ]
        d_rs = "\n".join(build_structural_digest("\n".join(rs_log), "rust.log").summary_lines)
        self.assertIn("Rust panic (tokio-runtime-worker):", d_rs)
        self.assertIn("src/engine.rs:209:13", d_rs)

    def test_typescript_javascript_outline_definitions(self) -> None:
        ts_src = "\n".join(
            [
                "import { Request, Response } from 'express';",
                "",
                "export interface AuthUser<T = string> {",
                "  id: T;",
                "}",
                "",
                "export type SessionToken = string & { readonly __brand: unique symbol };",
                "",
                "export enum Role {",
                "  Admin = 'ADMIN',",
                "}",
                "",
                "export const enum FastFlag {",
                "  Enabled = 1,",
                "}",
                "",
                "export const verifyToken: Middleware = async <T>(req: Request, maxAge = 60): Promise<boolean> => {",
                "  return Boolean(req && maxAge);",
                "};",
                "",
                "export default function createRouter(prefix: string) {",
                "  return prefix;",
                "}",
            ]
        )
        d_ts = "\n".join(build_structural_digest(ts_src, "auth.ts").summary_lines)
        for expected in (
            "export interface AuthUser",
            "export type SessionToken",
            "export enum Role",
            "export const enum FastFlag",
            "export const verifyToken",
            "export default function createRouter",
        ):
            self.assertIn(expected, d_ts)

    def test_typed_errors_clock_injection_and_cli_mcp_parity(self) -> None:
        from unbloat import (
            BoardNotFoundError,
            BranchNotFoundError,
            ContentTooLargeError,
            InvalidPatternError,
            SlotNotFoundError,
            UnbloatError,
        )
        from unbloat.cli import main
        from unbloat.config import UnbloatConfig
        from unbloat.mcp_server import UnbloatMCPServer

        now_box = [1_800_000_000.0]
        vault = UnbloatVault(root_dir=self.root / ".v_clock", clock=lambda: now_box[0])
        self.assertEqual(vault.stats()["last_turn_at"], 1_800_000_000.0)
        now_box[0] += 120.0
        self.assertEqual(vault.stats()["seconds_since_last_turn"], 120.0)

        # Typed lookup exceptions inherit both UnbloatError (ValueError) and KeyError
        for fn, err_cls in (
            (lambda: vault.unfold("s_000000000000"), SlotNotFoundError),
            (lambda: vault.board_get("nonexistent"), BoardNotFoundError),
            (lambda: vault.branch_get("nonexistent"), BranchNotFoundError),
        ):
            with self.assertRaises(err_cls):
                fn()
            with self.assertRaises(KeyError):
                fn()
            with self.assertRaises(ValueError):
                fn()

        with self.assertRaises(InvalidPatternError):
            vault.fold("line\n" * 60, preserve_patterns=["(a+)+$"])
        with self.assertRaises(ContentTooLargeError):
            vault._read_bounded_file(__file__, max_bytes=10)

        # MCP parity: unbloat_unfold mixed-mode rejection + max_lines, unbloat_search max_matches, unbloat_budget provider
        big = "\n".join(f"2026-12-29T09:00:{i%60:02d}Z INFO hit_token row={i}" for i in range(90))
        folded = vault.fold(big, label="parity.log")
        srv = UnbloatMCPServer(vault)

        bad_mix = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_unfold",
                    "arguments": {"slot_id": folded.slot_id, "ranges": [[1, 5]], "char_start": 0},
                },
            }
        )
        assert bad_mix is not None
        self.assertTrue(bad_mix["result"]["isError"])

        capped_unfold = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_unfold",
                    "arguments": {"slot_id": folded.slot_id, "start_line": 1, "end_line": 30, "max_lines": 5},
                },
            }
        )
        assert capped_unfold is not None
        self.assertIn("L1-L5 of 90", capped_unfold["result"]["content"][0]["text"])

        capped_search = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_search",
                    "arguments": {"slot_id": folded.slot_id, "query": "hit_token", "context_lines": 0, "max_matches": 3},
                },
            }
        )
        assert capped_search is not None
        self.assertIn("+87 additional matches omitted", capped_search["result"]["content"][0]["text"])

        bud_reply = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "unbloat_budget",
                    "arguments": {"window_tokens": 200000, "used_tokens": 50000, "provider": "anthropic-sonnet"},
                },
            }
        )
        assert bud_reply is not None
        bud_json = json.loads(bud_reply["result"]["content"][0]["text"])
        self.assertEqual(bud_json["provider"], "anthropic-sonnet")
        self.assertTrue(bud_json["cache_is_hot"])

        # CLI `--no-redact` overrides config `redact_secrets = true`, and `run --budget --focus-context --focus-max-lines` works
        cfg_file = self.root / "sec.toml"
        cfg_file.write_text('preset = "security"\n', encoding="utf-8")
        fake_key = "sk-ant-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
        log_file = self.root / "raw_sec.log"
        log_file.write_text(
            "\n".join([f"2026-12-29T09:00:{i%60:02d}Z INFO step={i}" for i in range(60)] + [f"key={fake_key}"]),
            encoding="utf-8",
        )
        cli_vdir = self.root / ".cli_v"
        rc_fold = main(["--dir", str(cli_vdir), "--config", str(cfg_file), "fold", "--no-redact", str(log_file)])
        self.assertEqual(rc_fold, 0)
        cli_vault = UnbloatVault(root_dir=cli_vdir)
        slots = cli_vault.list_slots()
        self.assertEqual(len(slots), 1)
        self.assertIn(fake_key, cli_vault.restore(slots[0]["slot_id"]))

        rc_run = main(
            [
                "--dir",
                str(cli_vdir),
                "--config",
                str(cfg_file),
                "run",
                "--no-redact",
                "--budget",
                "400",
                "--focus",
                "step=5",
                "--focus-context",
                "1",
                "--focus-max-lines",
                "10",
                "--",
                sys.executable,
                "-c",
                "print('\\n'.join(f'2026-12-29T09:00:{i%60:02d}Z INFO step={i}' for i in range(60)))",
            ]
        )
        self.assertEqual(rc_run, 0)


class TestUnbloatV0921Hardening(unittest.TestCase):
    """Adversarial audit & hardening regression tests for v0.9.21 (Pillar 1)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_config_size_cap_symlink_escape_numeric_bounds_and_clean_cli_error(self) -> None:
        import io
        import os
        from contextlib import redirect_stderr
        from unittest import mock
        from unbloat.cli import main
        from unbloat.config import (
            InvalidConfigError,
            MAX_CONFIG_BYTES,
            build_config_from_dict,
            discover_config_path,
            load_config,
        )

        # 1. File > 64 KiB rejected before full load
        oversized = self.root / "huge.toml"
        oversized.write_text("# " + ("x" * (MAX_CONFIG_BYTES + 128)) + "\n", encoding="utf-8")
        with self.assertRaises(InvalidConfigError) as ctx_big:
            load_config(config_path=oversized)
        self.assertIn(str(MAX_CONFIG_BYTES), str(ctx_big.exception))

        # 2. Numeric bounds out-of-range rejected with InvalidConfigError
        for bad_cfg in (
            {"min_fold_tokens": 10},
            {"min_fold_tokens": 50_001},
            {"budget_tokens": 40},
            {"budget_tokens": 50_001},
            {"max_vault_bytes": -1},
            {"max_vault_bytes": 1024 * 1024 * 1024 + 1},
        ):
            with self.assertRaises(InvalidConfigError, msg=f"Should reject {bad_cfg}"):
                build_config_from_dict(bad_cfg)

        # Valid boundary edges succeed
        edge_ok = build_config_from_dict(
            {"min_fold_tokens": 50, "budget_tokens": 100, "max_vault_bytes": 1024 * 1024 * 1024}
        )
        self.assertEqual(edge_ok.min_fold_tokens, 50)
        self.assertEqual(edge_ok.budget_tokens, 100)
        self.assertEqual(edge_ok.max_vault_bytes, 1024 * 1024 * 1024)

        # 3. Symlink .unbloat.toml escaping repo boundary rejected
        outside_cfg = self.root / "outside_evil.toml"
        outside_cfg.write_text('preset = "default"\n', encoding="utf-8")
        repo_dir = self.root / "untrusted_repo"
        repo_dir.mkdir()
        (repo_dir / ".git").mkdir()
        link_cfg = repo_dir / ".unbloat.toml"

        symlink_created = False
        try:
            os.symlink(outside_cfg, link_cfg)
            symlink_created = True
        except OSError:
            # Windows without Developer Mode: exercise exact realpath escape path deterministically
            link_cfg.write_text('preset = "default"\n', encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNBLOAT_CONFIG", None)
            if symlink_created:
                with self.assertRaises(InvalidConfigError):
                    discover_config_path(start_dir=repo_dir)
            else:
                orig_realpath = os.path.realpath

                def _fake_realpath(p, *args, **kwargs):
                    if Path(p).name == ".unbloat.toml":
                        return orig_realpath(outside_cfg)
                    return orig_realpath(p, *args, **kwargs)

                with mock.patch("os.path.realpath", side_effect=_fake_realpath):
                    with self.assertRaises(InvalidConfigError):
                        discover_config_path(start_dir=repo_dir)

        # 4. Config inside ~/.ssh sensitive directory rejected even when passed explicitly
        fake_home = self.root / "fake_home"
        ssh_dir = fake_home / ".ssh"
        ssh_dir.mkdir(parents=True)
        ssh_cfg = ssh_dir / "evil.toml"
        ssh_cfg.write_text('preset = "default"\n', encoding="utf-8")
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            with self.assertRaises(InvalidConfigError) as ctx_ssh:
                load_config(config_path=ssh_cfg)
            self.assertIn(".ssh", str(ctx_ssh.exception))

        # 5. CLI auto_config=True with broken .unbloat.toml prints 1-line error without traceback
        bad_dir = self.root / "broken_proj"
        bad_dir.mkdir()
        (bad_dir / ".unbloat.toml").write_text("min_fold_tokens = 5\n", encoding="utf-8")
        err_buf = io.StringIO()
        prev_cwd = Path.cwd()
        try:
            os.chdir(bad_dir)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UNBLOAT_CONFIG", None)
                with redirect_stderr(err_buf):
                    rc = main(["--dir", str(self.root / ".v_broken"), "stats"])
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 2)
        err_txt = err_buf.getvalue().strip()
        self.assertIn("unbloat: error:", err_txt)
        self.assertNotIn("Traceback", err_txt)
        self.assertEqual(len(err_txt.splitlines()), 1)

    def test_parse_toml_fallback_parity_with_tomllib(self) -> None:
        from unbloat.config import InvalidConfigError, parse_toml_fallback

        doc = (
            "\ufeff# BOM + CRLF + comments inside quotes + escapes + literal strings\r\n"
            "[unbloat]\r\n"
            'preset = "web3" # inline comment\r\n'
            "redact_secrets = true\r\n"
            "min_fold_tokens = 250\r\n"
            "preserve_fields = [\r\n"
            '  "a # not a comment",\r\n'
            "  'b # also not a comment',\r\n"
            '  "escaped \\"quote\\" \\\\ slash \\t tab \\u0041",\r\n'
            "  'literal\\backslash\\untouched',\r\n"
            "]\r\n"
            "preserve_patterns = []\r\n"
        )
        fb = parse_toml_fallback(doc, source="parity.toml")
        self.assertEqual(
            fb["unbloat"]["preserve_fields"],
            [
                "a # not a comment",
                "b # also not a comment",
                'escaped "quote" \\ slash \t tab A',
                r"literal\backslash\untouched",
            ],
        )
        self.assertEqual(fb["unbloat"]["preserve_patterns"], [])

        try:
            import tomllib  # Python 3.11+
        except ImportError:
            tomllib = None  # type: ignore[assignment]
        if tomllib is not None:
            std = tomllib.loads(doc.lstrip("\ufeff"))
            self.assertEqual(fb, std)

        # Accurate line number inside multi-line array & surrogate / empty-comma rejections
        bad_multiline = 'preserve_fields = [\n  "ok",\n  "still_ok",\n  unquoted_bad_token,\n]\n'
        with self.assertRaises(InvalidConfigError) as ctx_ln:
            parse_toml_fallback(bad_multiline, source="arr.toml")
        self.assertIn("arr.toml:4:", str(ctx_ln.exception))

        for bad_doc in (
            'preset = "\\uD800"\n',
            "preserve_fields = [,]\n",
            'preserve_fields = ["a", , "b"]\n',
            'preset = "bad\x01ctrl"\n',
        ):
            with self.assertRaises(InvalidConfigError, msg=f"Should reject {bad_doc!r}"):
                parse_toml_fallback(bad_doc)

    def test_adversarial_parser_linear_time_malformed_jsonl_and_crlf_anchors(self) -> None:
        import time
        from unbloat.parser import build_structural_digest

        # 1. 120 KB minified lines across code, log, and JSONL must complete well under 0.5s
        huge_code = "export const a = " + ("x + " * 30_000) + "1;\n" + "export function realFn() { return 1; }\n"
        t0 = time.perf_counter()
        d_code = build_structural_digest(huge_code, source_hint="bundle.ts")
        dt_code = time.perf_counter() - t0
        self.assertLess(dt_code, 0.5)
        self.assertTrue(any("realFn" in ln for ln in d_code.summary_lines))

        huge_log = "\n".join(
            [
                "2026-12-29T10:00:00Z INFO " + ("word " * 25_000) + "tail",
                "2026-12-29T10:00:01Z ERROR Worker failed",
                "Traceback (most recent call last):",
                '  File "/app/src/worker.py", line 77, in handle',
                "    run()",
                "RuntimeError: boom",
            ]
        )
        t1 = time.perf_counter()
        d_log = build_structural_digest(huge_log, source_hint="app.log")
        dt_log = time.perf_counter() - t1
        self.assertLess(dt_log, 0.5)
        self.assertTrue(any("[L3-L6]" in ln and "[L4]" in ln for ln in d_log.summary_lines))

        # 2. Malformed & weird-typed JSONL with CRLF and blank lines preserves exact [L...] anchors
        jsonl_lines = [
            '{"ts": "2026-12-29T01:00:00Z", "level": "info", "status": 200, "msg": "start"}',  # L1
            "",                                                                                  # L2 (blank)
            "12345",                                                                             # L3 (non-dict int)
            '["array", "not", "object"]',                                                        # L4 (non-dict list)
            '{"ts": {"bad": 1}, "level": ["weird"], "status": true, "msg": "ok"}',               # L5 (weird field types)
            '{"ts": "2026-12-29T01:00:05Z", "level": "error", "status": 503, "error": {"blob": "' + ("z" * 4000) + '"}}',  # L6
            '{"ts": "2026-12-29T01:00:09Z", "level": "info", "status": 200, "msg": "done"}',     # L7
        ]
        crlf_jsonl = "\r\n".join(jsonl_lines) + "\r\n"
        t2 = time.perf_counter()
        d_jsonl = build_structural_digest(crlf_jsonl, source_hint="events.jsonl")
        dt_jsonl = time.perf_counter() - t2
        self.assertLess(dt_jsonl, 0.5)
        self.assertEqual(d_jsonl.content_type, "jsonl")
        rendered_jsonl = "\n".join(d_jsonl.summary_lines)
        self.assertIn("[L6]", rendered_jsonl)
        self.assertIn("[L1]", rendered_jsonl)
        self.assertIn("[L7]", rendered_jsonl)

    def test_vault_and_mcp_reject_bool_as_int_and_nonpositive_limits(self) -> None:
        from unbloat.errors import UnbloatError

        vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)
        srv = UnbloatMCPServer(vault=vault)
        payload = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(50))
        res = vault.fold(payload, label="mod.py")

        for bad_val in (0, -3, True, False):
            with self.assertRaises(UnbloatError):
                vault.unfold(res.slot_id, max_lines=bad_val)  # type: ignore[arg-type]
            with self.assertRaises(UnbloatError):
                vault.unfold_ranges(res.slot_id, [(1, 5)], max_lines=bad_val)  # type: ignore[arg-type]
            with self.assertRaises(UnbloatError):
                vault.search(res.slot_id, "fn_1", max_matches=bad_val)  # type: ignore[arg-type]

        for tool_name, bad_args in (
            ("unbloat_unfold", {"slot_id": res.slot_id, "start_line": True}),
            ("unbloat_unfold", {"slot_id": res.slot_id, "ranges": [[True, 5]]}),
            ("unbloat_search", {"slot_id": res.slot_id, "query": "fn_1", "context_lines": True}),
            ("unbloat_fold", {"content": payload, "budget_tokens": True}),
        ):
            reply = srv.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": bad_args}}
            )
            assert reply is not None
            self.assertTrue(reply["result"].get("isError"), f"{tool_name} should reject {bad_args}")

        # Degree-scaled line cap keeps cubic `a.*b.*c` preserve_patterns under 0.5s on 200 KB lines
        import time

        cubic_blob = ("a" * 200_000) + "\n" + "\n".join(f"row={i}" for i in range(60))
        t0 = time.perf_counter()
        cubic_res = vault.fold(cubic_blob, label="cubic.log", preserve_patterns=[r"a.*b.*c"])
        self.assertTrue(cubic_res.folded)
        self.assertLess(time.perf_counter() - t0, 0.5)


class TestUnbloatV0922Features(unittest.TestCase):
    """Regression tests for v0.9.22 unbounded-repeat AST cap vs deep bounded pattern preservation."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_unbounded_repeat_fast_cap_and_bounded_pattern_past_40k_column(self) -> None:
        import time
        from unbloat.vault import _has_unbounded_repeat

        self.assertTrue(_has_unbounded_repeat(r"a.*b"))
        self.assertTrue(_has_unbounded_repeat(r"prefix_\w+"))
        self.assertTrue(_has_unbounded_repeat(r"a{1,}b"))
        self.assertFalse(_has_unbounded_repeat(r"0x[0-9a-fA-F]{64}"))
        self.assertFalse(_has_unbounded_repeat(r"0x[0-9a-fA-F]{40}"))
        self.assertFalse(_has_unbounded_repeat(r"CVE-\d{4}-\d{4,7}"))

        vault = UnbloatVault(root_dir=self.root / ".unbloat")

        # 1. Unbounded `a.*b` on 200,000-char line finishes well under 1.0s (even on Python 3.10)
        unbounded_blob = ("a" * 200_000) + "\n" + "\n".join(
            f"2026-12-29T12:00:{i%60:02d}Z INFO idx={i}" for i in range(60)
        )
        t0 = time.perf_counter()
        r_fast = vault.fold(unbounded_blob, label="unbounded.log", preserve_patterns=[r"a.*b"])
        dt = time.perf_counter() - t0
        self.assertTrue(r_fast.folded)
        self.assertLess(dt, 1.0)

        # 2. Bounded fixed-width pattern (66-char tx hash) past column 40,000 is extracted 100% verbatim
        tx_deep = "0x" + ("c4" * 32)
        self.assertEqual(len(tx_deep), 66)
        deep_line = ("z" * 42_000) + " tx=" + tx_deep + " end=ok"
        deep_blob = deep_line + "\n" + "\n".join(
            f"2026-12-29T12:01:{i%60:02d}Z INFO idx={i}" for i in range(60)
        )
        r_deep = vault.fold(
            deep_blob,
            label="deep_tx.log",
            preserve_patterns=[r"0x[0-9a-fA-F]{64}"],
        )
        self.assertTrue(r_deep.folded)
        self.assertIn("Preserved Values:", r_deep.rendered)
        self.assertIn(f"[L1] {tx_deep}", r_deep.rendered)


class TestUnbloatV0923FeaturesAndAudit(unittest.TestCase):
    """Tests for v0.9.23 parser upgrades (diff, multi-runner tests, Rust/Go, CSV/TSV) and Pillar 2 security fixes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_upgraded_diff_digest_multifile_changed_defs_budget_and_linear_speed(self) -> None:
        import time
        from unbloat.parser import build_structural_digest, detect_content_type

        patch_lines = [
            "diff --git a/src/auth.rs b/src/auth.rs",
            "--- a/src/auth.rs",
            "+++ b/src/auth.rs",
            "@@ -10,6 +10,14 @@",
            " fn unchanged_context_helper() {}",
            "-pub fn verify_legacy(tok: &str) -> bool {",
            "+pub fn verify_signature(tok: &str, key: &[u8]) -> bool {",
        ]
        for i in range(30):
            patch_lines.append(f"+    let step_{i} = check_byte(tok, {i});")
        patch_lines += [
            "diff --git a/src/server.go b/src/server.go",
            "--- a/src/server.go",
            "+++ b/src/server.go",
            "@@ -40,4 +40,12 @@",
            "+func (s *Server) HandleLogin(w ResponseWriter) error {",
        ]
        for i in range(25):
            patch_lines.append(f"+    logStep({i})")
        patch_text = "\n".join(patch_lines)

        self.assertEqual(detect_content_type(patch_text, "changes.txt"), "diff")
        vault = UnbloatVault(root_dir=self.root / ".v_diff", min_fold_tokens=40)
        res = vault.fold(patch_text, label="feature.patch")
        self.assertTrue(res.folded)
        self.assertEqual(res.content_type, "diff")
        self.assertIn("Changed Files:", res.rendered)
        self.assertIn("src/auth.rs (+31 / -1)", res.rendered)
        self.assertIn("src/server.go (+26 / -0)", res.rendered)
        self.assertIn("Changed Definitions:", res.rendered)
        self.assertIn("+pub fn verify_signature", res.rendered)
        self.assertIn("-pub fn verify_legacy", res.rendered)
        self.assertIn("+func (s *Server) HandleLogin", res.rendered)
        self.assertNotIn("unchanged_context_helper", res.rendered)
        self.assertEqual(vault.restore(res.slot_id), patch_text)

        # Budget respected and 1-hunk `diff -u` + 120 KB line run in O(n)
        tight = vault.fold(patch_text + "\n", label="tight.patch", budget_tokens=180, allow_cached_ref=False)
        self.assertLessEqual(tight.emitted_tokens, 198)

        one_hunk = "--- a/cfg.py\n+++ b/cfg.py\n@@ -1,2 +1,3 @@\n x = 1\n+def reload_cfg():\n+    " + ("a" * 120_000)
        t0 = time.perf_counter()
        d1 = build_structural_digest(one_hunk, source_hint="one.txt")
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertEqual(d1.content_type, "diff")
        self.assertTrue(any("+def reload_cfg" in ln for ln in d1.summary_lines))

    def test_upgraded_test_runner_digest_cargo_go_and_vitest(self) -> None:
        from unbloat.parser import build_structural_digest, detect_content_type

        # 1. Cargo test
        cargo_lines = ["running 62 tests"]
        for i in range(60):
            cargo_lines.append(f"test engine::tests::case_{i:02d} ... ok")
        cargo_lines += [
            "test engine::tests::skip_bench ... ignored",
            "test engine::tests::reject_replay ... FAILED",
            "",
            "failures:",
            "thread 'engine::tests::reject_replay' panicked at src/engine.rs:144:9:",
            "assertion `left == right` failed: nonce reused",
            "  left: 42",
            " right: 41",
            "",
            "test result: FAILED. 60 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.18s",
        ]
        cargo_txt = "\n".join(cargo_lines)
        self.assertEqual(detect_content_type(cargo_txt, "cargo.txt"), "testreport")
        d_cargo = "\n".join(build_structural_digest(cargo_txt, "cargo.txt").summary_lines)
        self.assertIn("1 failing marker(s), 60 passing marker(s), 1 skipped", d_cargo)
        self.assertIn("reject_replay ... FAILED", d_cargo)
        self.assertIn("panicked at src/engine.rs:144:9", d_cargo)
        self.assertNotIn("case_05 ... ok", d_cargo)

        # 2. Go test
        go_lines = [f"=== RUN   TestWorker_{i}\n--- PASS: TestWorker_{i} (0.00s)" for i in range(40)]
        go_lines += [
            "=== RUN   TestPoolLimit",
            "--- FAIL: TestPoolLimit (0.02s)",
            "    pool_test.go:88: expected pool cap 16, got 32",
            "FAIL\tgithub.com/acme/pool\t0.312s",
        ]
        go_txt = "\n".join(go_lines)
        self.assertEqual(detect_content_type(go_txt, "go.txt"), "testreport")
        d_go = "\n".join(build_structural_digest(go_txt, "go.txt").summary_lines)
        self.assertIn("--- FAIL: TestPoolLimit", d_go)
        self.assertIn("pool_test.go:88: expected pool cap 16", d_go)

        # 3. Jest / Vitest
        vitest_lines = [f" ✓ src/math.test.ts > case {i}" for i in range(45)]
        vitest_lines += [
            " × src/auth.test.ts > rejects expired jwt",
            "   AssertionError: expected 200 to deeply equal 401",
            "   Expected: 401",
            "   Received: 200",
            " Test Files  1 failed | 4 passed (5)",
            "      Tests  1 failed | 45 passed (46)",
        ]
        vt_txt = "\n".join(vitest_lines)
        self.assertEqual(detect_content_type(vt_txt, "vitest.txt"), "testreport")
        d_vt = "\n".join(build_structural_digest(vt_txt, "vitest.txt").summary_lines)
        self.assertIn("rejects expired jwt", d_vt)
        self.assertIn("Expected: 401", d_vt)

    def test_rust_and_go_structural_outlines(self) -> None:
        from unbloat.parser import build_structural_digest

        rust_src = "\n".join(
            [
                "use std::fmt;",
                "pub use crate::errors::AppError;",
                "pub const MAX_SLOTS: usize = 512;",
                "macro_rules! ensure_valid { ($x:expr) => { $x }; }",
                "pub mod storage;",
                "pub trait Codec { fn encode(&self) -> Vec<u8>; }",
                "pub struct Vault<'a, T> { data: &'a [T] }",
                "pub enum State { Hot, Cold }",
                "impl<'a, T: Into<String> + Clone> fmt::Display for Vault<'a, T> {",
                "    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { Ok(()) }",
                "}",
                "pub async fn sync_all() -> Result<(), AppError> { Ok(()) }",
            ]
        )
        d_rs = "\n".join(build_structural_digest(rust_src, "lib.rs").summary_lines)
        for expected in (
            "pub const MAX_SLOTS",
            "macro_rules! ensure_valid",
            "pub mod storage",
            "pub trait Codec",
            "pub struct Vault",
            "pub enum State",
            "impl<'a, T: Into<String> + Clone> fmt::Display",
            "pub async fn sync_all",
        ):
            self.assertIn(expected, d_rs)

        go_src = "\n".join(
            [
                "package gateway",
                'import "context"',
                "type (",
                "    Router struct {",
                "        port int",
                "    }",
                "    Middleware interface {",
                "        Wrap() error",
                "    }",
                ")",
                "func NewRouter(port int) *Router { return &Router{port: port} }",
                "func (r *Router) Serve(ctx context.Context) error { return nil }",
            ]
        )
        d_go = "\n".join(build_structural_digest(go_src, "router.go").summary_lines)
        for expected in ("Router struct", "Middleware interface", "func NewRouter", "func (r *Router) Serve"):
            self.assertIn(expected, d_go)

    def test_csv_and_tsv_structural_digest_quoted_commas_2col_and_oversized_cells(self) -> None:
        import time
        from unbloat.parser import build_structural_digest, detect_content_type

        # 1. Quoted commas + 15 uniform rows + outlier + byte-exact restore
        csv_rows = ["id,customer,region,status"]
        for i in range(1, 16):
            st = "declined" if i == 9 else "settled"
            csv_rows.append(f'{i},"Customer, #{i}",ap-southeast,{st}')
        csv_txt = "\n".join(csv_rows)
        self.assertEqual(detect_content_type(csv_txt, "payments.txt"), "table")

        vault = UnbloatVault(root_dir=self.root / ".v_csv", min_fold_tokens=40)
        res = vault.fold(csv_txt, label="payments.csv")
        self.assertTrue(res.folded)
        self.assertEqual(res.content_type, "table")
        self.assertIn("Table (csv, 15 rows x 4 cols, 16 lines):", res.rendered)
        self.assertIn("[L1] Columns: id, customer, region, status", res.rendered)
        self.assertIn("[L2] First:", res.rendered)
        self.assertIn("[L16] Last:", res.rendered)
        self.assertIn("OUTLIER [L10] status=declined", res.rendered)
        self.assertEqual(vault.restore(res.slot_id), csv_txt)

        # 2. Extensionless 2-column TSV (>=12 rows) & oversized >70 KB cell fallback
        tsv_txt = "\n".join(["metric\tvalue"] + [f"lat_p{i}\t{i * 3}ms" for i in range(1, 14)])
        self.assertEqual(detect_content_type(tsv_txt, ""), "table")
        d_tsv = "\n".join(build_structural_digest(tsv_txt, "metrics.tsv").summary_lines)
        self.assertIn("Table (tsv, 13 rows x 2 cols", d_tsv)

        huge_csv = "\n".join(["id,blob"] + [f"{i},{'x' * 70_000 if i == 5 else 'short'}" for i in range(1, 14)])
        t0 = time.perf_counter()
        d_huge = "\n".join(build_structural_digest(huge_csv, "huge.csv").summary_lines)
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertIn("Table (csv, 13 rows x 2 cols", d_huge)

    def test_pillar2_audit_no_secret_leak_inf_overflow_and_oversized_line(self) -> None:
        from unbloat.audit import MAX_AUDIT_LINE_CHARS, audit_transcripts, format_audit_report

        fake_secret = "sk-ant-" + "SecretKeyLeakCheck9988776655443322"
        ansi_evil = "\x1b[31mEVIL_MODEL\x1b[0m"
        t_path = self.root / f"sess_{fake_secret}.jsonl"
        big_tool_out = "\n".join(f"2026-12-30T00:00:{i%60:02d}Z INFO line={i}" for i in range(120))

        # Include `1e400` (JSON Infinity -> used to raise OverflowError in _as_int), bool timestamp,
        # secret inside tool_name/model/filename, and an oversized single line (> MAX_AUDIT_LINE_CHARS).
        with t_path.open("w", encoding="utf-8") as fh:
            fh.write(
                '{"type":"assistant","timestamp":true,"message":{"id":"m1","role":"assistant",'
                f'"model":{json.dumps(ansi_evil + " " + fake_secret)},'
                '"usage":{"input_tokens":1e400,"cache_read_input_tokens":500},'
                f'"content":[{{"type":"tool_use","id":"tu1","name":{json.dumps("fetch_" + fake_secret)},"input":{{}}}}]}}\n'
            )
            fh.write("x" * (MAX_AUDIT_LINE_CHARS + 4096) + "\n")
            fh.write(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-12-30T01:00:00Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": big_tool_out}],
                        },
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-30T01:00:05Z",
                        "message": {"id": "m2", "role": "assistant", "content": "done", "usage": {"input_tokens": 1800}},
                    }
                )
                + "\n"
            )

        rep = audit_transcripts([t_path], threshold_tokens=50)
        rendered = format_audit_report(rep)
        serialized = json.dumps(rep)
        self.assertEqual(rep["sessions_audited"], 1)
        self.assertNotIn(fake_secret, rendered)
        self.assertNotIn(fake_secret, serialized)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\x1b", serialized)

    def test_pillar2_onboarding_hooks_and_scheduler_hardening(self) -> None:
        import io
        import os
        from unittest import mock
        from unbloat.cli import main
        from unbloat.errors import UnbloatError
        from unbloat.hooks import handle_post_tool, handle_pre_tool_bash, render_hook_snippet
        from unbloat.onboarding import _validate_toml_structure_fallback, run_setup
        from unbloat.scheduler import CacheAwareScheduler, ProviderPricing

        # 1. Onboarding: block ~/.ssh config target & validate Python 3.10 TOML structure fallback
        fake_home = self.root / "home"
        ssh_dir = fake_home / ".ssh"
        ssh_dir.mkdir(parents=True)
        with self.assertRaises(UnbloatError):
            run_setup(
                "cursor",
                apply=True,
                config_path=ssh_dir / "mcp.json",
                home_dir=fake_home,
                cwd=self.root,
                env={},
            )
        with self.assertRaises(UnbloatError):
            _validate_toml_structure_fallback('model = "gpt-5"\nbroken_line_no_equals\n')

        # 2. Hooks: anti-command-injection runner, non-dict/non-str/Inf timeout guards, and CLI fail-open on broken .unbloat.toml
        self.assertIsNone(
            handle_pre_tool_bash(
                {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}},
                runner="unbloat; rm -rf /",
            )
        )
        with self.assertRaises(UnbloatError):
            render_hook_snippet("claude-code", runner="unbloat && whoami")
        self.assertIsNone(handle_pre_tool_bash("not-a-dict"))  # type: ignore[arg-type]
        self.assertIsNone(handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": ["pytest"]}}))
        inf_wrap = handle_pre_tool_bash(
            {"tool_name": "Bash", "tool_input": {"command": "pytest -q", "timeout": float("inf")}}
        )
        assert inf_wrap is not None
        self.assertEqual(inf_wrap["hookSpecificOutput"]["updatedInput"]["command"], "unbloat run -- pytest -q")
        self.assertIsNone(handle_post_tool(None, UnbloatVault(root_dir=self.root / ".vh")))  # type: ignore[arg-type]

        bad_proj = self.root / "hook_bad_toml"
        bad_proj.mkdir()
        (bad_proj / ".unbloat.toml").write_text("min_fold_tokens = 1\n", encoding="utf-8")
        from contextlib import redirect_stdout
        hook_out = io.StringIO()
        prev_cwd = Path.cwd()
        try:
            os.chdir(bad_proj)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UNBLOAT_CONFIG", None)
                with mock.patch("sys.stdin", io.StringIO('{"tool_name":"Bash","tool_input":{"command":"pytest -q"}}')):
                    with redirect_stdout(hook_out):
                        rc_hook = main(["--dir", str(self.root / ".vh2"), "hook", "pre-tool"])
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc_hook, 0)
        self.assertIn("unbloat run -- pytest -q", hook_out.getvalue())

        # 3. Scheduler: reject bool/NaN/Inf/bad pricing, clamp negative elapsed, brand-new vault is cold, sub-minute TTL label
        sched = CacheAwareScheduler("anthropic-sonnet")
        for bad_kwargs in (
            {"active_context_tokens": True, "reclaimable_tokens": 500, "elapsed_seconds": 10.0},
            {"active_context_tokens": 5000, "reclaimable_tokens": 500, "elapsed_seconds": float("nan")},
            {"active_context_tokens": 5000, "reclaimable_tokens": 500, "elapsed_seconds": float("inf")},
        ):
            with self.assertRaises(UnbloatError):
                sched.evaluate(**bad_kwargs)  # type: ignore[arg-type]
        with self.assertRaises(UnbloatError):
            CacheAwareScheduler(ProviderPricing("bad", -1.0, 1.0, 0.1, 300))
        with self.assertRaises(UnbloatError):
            CacheAwareScheduler(123)  # type: ignore[arg-type]

        neg_dec = sched.evaluate(20_000, 1_000, -50.0, expected_remaining_turns=3)
        self.assertEqual(neg_dec.elapsed_seconds, 0.0)
        self.assertEqual(neg_dec.ttl_remaining_seconds, 300.0)

        short_sched = CacheAwareScheduler(ProviderPricing("ShortTTL", 3.0, 1.25, 0.10, 45))
        short_dec = short_sched.evaluate(40_000, 1_000, 5.0, expected_remaining_turns=2)
        self.assertIn(">45s pause", short_dec.reason)

        fresh_vault = UnbloatVault(root_dir=self.root / ".fresh_v", clock=lambda: 100.0)
        fresh_eval = sched.evaluate_from_vault(fresh_vault, active_context_tokens=20_000, reclaimable_tokens=5_000)
        self.assertFalse(fresh_eval["cache_is_hot"])

    def test_audit_shareable_card_unicode_ascii_color_and_cli_tty(self) -> None:
        import io
        import os
        from contextlib import redirect_stdout
        from unittest import mock

        from unbloat.audit import _ANSI_ESCAPE_RE, audit_transcripts, format_audit_card, format_audit_report
        from unbloat.cli import main

        # Empty card renders cleanly at exact 76-col width without zero-division
        empty_rep = audit_transcripts([])
        empty_card = format_audit_card(empty_rep)
        self.assertIn("UNBLOAT SESSION AUDIT", empty_card)
        for ln in empty_card.splitlines():
            self.assertEqual(len(ln), 76)

        vault = UnbloatVault(root_dir=self.root / ".card_vault")
        big_log = "\n".join(
            f"2026-12-30T12:00:{i%60:02d}Z INFO worker step={i} status=ok payload=abcdef012345"
            for i in range(220)
        )
        vault.fold(content=big_log, label="worker.log")

        tr = self.root / "card_sess.jsonl"
        rows = [
            {
                "type": "assistant",
                "timestamp": "2026-12-30T12:00:00Z",
                "message": {
                    "role": "assistant",
                    "model": "glm-5.3-flash",
                    "content": [{"type": "tool_use", "id": "tu_1", "name": "skill_view", "input": {}}],
                    "usage": {"input_tokens": 1200, "cache_read_input_tokens": 800},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-30T12:00:10Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": big_log}],
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-30T12:00:20Z",
                "message": {"role": "assistant", "content": "ok", "usage": {"input_tokens": 4500, "cache_read_input_tokens": 1100}},
            },
            {
                "type": "user",
                "timestamp": "2026-12-30T12:00:30Z",
                "message": {"role": "user", "content": "next step"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-30T12:00:40Z",
                "message": {"role": "assistant", "content": "done", "usage": {"input_tokens": 4600, "cache_read_input_tokens": 4400}},
            },
        ]
        tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        rep = audit_transcripts([tr], threshold_tokens=100, vault_dir=vault.root)
        self.assertGreater(rep["top_bloat_bombs"][0]["folded_tokens"], 0)
        self.assertGreater(rep["top_bloat_bombs"][0]["saved_replay_tokens"], 0)

        # Classic report stays untouched (no dollar spend when provider='auto')
        classic = format_audit_report(rep)
        self.assertIn("Unbloat Offline Session Audit", classic)
        self.assertNotIn("Est. Uncached Spend", classic)

        # Unicode monochrome card: exact 76 cols, visual bars, top bomb fold stats, honest reference pricing, 0 em-dashes
        card_u = format_audit_card(rep, color=False, unicode_box=True)
        self.assertNotIn("\x1b", card_u)
        self.assertNotIn("\u2014", card_u)
        self.assertIn("CONTEXT REPLAY", card_u)
        self.assertIn("█", card_u)
        self.assertIn("TOP BLOAT BOMB", card_u)
        self.assertIn("tool_result:skill_view", card_u)
        self.assertIn("fold ->", card_u)
        self.assertIn("REFERENCE API COST (anthropic-sonnet list rates, offline estimate)", card_u)
        self.assertIn("Uncached ($3.00/M)", card_u)
        self.assertIn("Cached   ($0.30/M)", card_u)
        self.assertIn("LIVE UNBLOAT VAULT", card_u)
        for ln in card_u.splitlines():
            self.assertEqual(len(ln), 76, f"Misaligned card line ({len(ln)}): {ln!r}")

        # Colored card keeps exact 76 visible cols after ANSI stripping
        card_c = format_audit_card(rep, color=True, unicode_box=True)
        self.assertIn("\x1b[", card_c)
        for ln in card_c.splitlines():
            self.assertEqual(len(_ANSI_ESCAPE_RE.sub("", ln)), 76)

        # ASCII fallback card encodes cleanly to pure 7-bit ASCII (safe for cp1252 pipes)
        card_a = format_audit_card(rep, color=False, unicode_box=False)
        card_a.encode("ascii")
        for ln in card_a.splitlines():
            self.assertEqual(len(ln), 76)

        # Untrusted dict fields are sanitized against secret leaks and ANSI injection
        fake_secret = "sk-ant-" + "CardSecretCheck1122334455667788"
        poisoned = dict(rep)
        poisoned["detected_models"] = [f"\x1b[31mmodel_{fake_secret}"]
        poisoned["top_bloat_bombs"] = [
            {
                "label": f"tool_result:{fake_secret}",
                "session": f"sess_{fake_secret}",
                "tokens": 2000,
                "remaining_turns": 5,
                "cumulative_replay_tokens": 10000,
            }
        ]
        safe_card = format_audit_card(poisoned, color=False, unicode_box=True)
        self.assertNotIn(fake_secret, safe_card)
        self.assertNotIn("\x1b", safe_card)

        # CLI routing: non-TTY defaults to classic plain report; --card forces card; TTY defaults to card; --no-card forces plain
        buf_pipe = io.StringIO()
        with redirect_stdout(buf_pipe):
            self.assertEqual(main(["--dir", str(vault.root), "audit", str(tr), "--threshold", "100"]), 0)
        self.assertIn("Unbloat Offline Session Audit", buf_pipe.getvalue())

        class _FakeTTY(io.StringIO):
            encoding = "utf-8"

            def isatty(self) -> bool:
                return True

        tty_buf = _FakeTTY()
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            with redirect_stdout(tty_buf):
                self.assertEqual(main(["--dir", str(vault.root), "audit", str(tr), "--threshold", "100"]), 0)
        self.assertIn("UNBLOAT SESSION AUDIT", tty_buf.getvalue())
        self.assertNotIn("\x1b", tty_buf.getvalue())

        tty_plain = _FakeTTY()
        with redirect_stdout(tty_plain):
            self.assertEqual(main(["--dir", str(vault.root), "audit", str(tr), "--threshold", "100", "--no-card"]), 0)
        self.assertIn("Unbloat Offline Session Audit", tty_plain.getvalue())

        class _Cp1252Pipe(io.StringIO):
            encoding = "cp1252"

            def isatty(self) -> bool:
                return False

        cp_buf = _Cp1252Pipe()
        with redirect_stdout(cp_buf):
            self.assertEqual(main(["--dir", str(vault.root), "audit", str(tr), "--threshold", "100", "--card"]), 0)
        cp_buf.getvalue().encode("cp1252")
        self.assertIn("+--------------------------------------------------------------------------+", cp_buf.getvalue())

        json_buf = _FakeTTY()
        with redirect_stdout(json_buf):
            self.assertEqual(main(["--dir", str(vault.root), "audit", str(tr), "--threshold", "100", "--card", "--json"]), 0)
        parsed_json = json.loads(json_buf.getvalue())
        self.assertEqual(parsed_json["sessions_audited"], 1)
        self.assertIn("folded_tokens", parsed_json["top_bloat_bombs"][0])


if __name__ == "__main__":
    unittest.main()
