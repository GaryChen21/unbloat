"""Unit and integration test suite for Context Origami."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from context_origami.mcp_server import OrigamiMCPServer
from context_origami.parser import build_structural_digest, detect_content_type
from context_origami.scheduler import CacheAwareScheduler
from context_origami.tokenizer import count_tokens
from context_origami.vault import OrigamiVault


class TestContextOrigami(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = OrigamiVault(root_dir=self.tmp.name, min_fold_tokens=60)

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
        srv = OrigamiMCPServer(vault=self.vault)
        init_resp = srv.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "context-origami")

        tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp is not None
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("origami_fold", names)
        self.assertIn("origami_unfold", names)
        self.assertIn("origami_checkpoint", names)

        big_json = json.dumps({f"service_{i}": {"port": 8000 + i, "healthy": True} for i in range(60)}, indent=2)
        call_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "origami_fold", "arguments": {"content": big_json, "label": "services.json"}},
            }
        )
        assert call_resp is not None
        rendered = call_resp["result"]["content"][0]["text"]
        self.assertIn("[ORIGAMI:s_", rendered)

    def test_cli_roundtrip(self) -> None:
        sample = Path(self.tmp.name) / "sample.md"
        sample.write_text(
            "\n".join([f"# Section {i}\nDetailed content paragraph {i} with numbers {i * 17}.\n" for i in range(35)]),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-m", "context_origami.cli", "--dir", self.tmp.name, "fold", str(sample)],
            cwd=str(ROOT / "src"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[ORIGAMI:s_", proc.stdout)


if __name__ == "__main__":
    unittest.main()
