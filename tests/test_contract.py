"""Public contract, backward-compatibility, and property tests for Unbloat (0.9.20+ / 1.0 RC)."""

from __future__ import annotations

import json
import random
import re
import tempfile
import unittest
from pathlib import Path

import unbloat
from unbloat import (
    BoardNotFoundError,
    BranchNotFoundError,
    ContentTooLargeError,
    FoldResult,
    InvalidConfigError,
    InvalidPatternError,
    SlotNotFoundError,
    UnbloatConfig,
    UnbloatError,
    UnbloatVault,
    VAULT_SCHEMA_VERSION,
    count_tokens,
)
from unbloat.cli import build_parser
from unbloat.mcp_server import TOOLS_SCHEMA
from unbloat.vault import SLOT_ID_RE


class TestPublicContract(unittest.TestCase):
    """Lock the public MCP, CLI, Python export, wire-envelope, and legacy vault contracts."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mcp_tools_schema_names_and_required_fields(self) -> None:
        by_name = {tool["name"]: tool for tool in TOOLS_SCHEMA}
        expected_required = {
            "unbloat_fold": set(),
            "unbloat_unfold": {"slot_id"},
            "unbloat_search": {"slot_id", "query"},
            "unbloat_board": {"action"},
            "unbloat_branch": {"action"},
            "unbloat_checkpoint": {"active_context_tokens", "reclaimable_tokens"},
            "unbloat_budget": {"window_tokens", "used_tokens"},
            "unbloat_stats": set(),
            "unbloat_prune": set(),
        }
        self.assertEqual(set(by_name.keys()), set(expected_required.keys()))
        for name, req in expected_required.items():
            schema = by_name[name]["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertEqual(set(schema.get("required", [])), req, f"Mismatch on {name}")

    def test_cli_subcommand_tree_contract(self) -> None:
        parser = build_parser()
        sub_actions = [a for a in parser._actions if isinstance(a, type(parser._subparsers._group_actions[0]))]
        self.assertEqual(len(sub_actions), 1)
        choices = set(sub_actions[0].choices.keys())
        expected = {
            "fold",
            "run",
            "unfold",
            "search",
            "restore",
            "board",
            "branch",
            "checkpoint",
            "budget",
            "stats",
            "prune",
            "mcp",
            "mcp-proxy",
            "proxy",
            "api-proxy",
            "hook",
            "audit",
            "init",
            "doctor",
            "setup",
        }
        self.assertEqual(choices, expected)

    def test_python_public_exports_and_error_hierarchy(self) -> None:
        required_exports = {
            "__version__",
            "VAULT_SCHEMA_VERSION",
            "count_tokens",
            "tokenizer_backend",
            "UnbloatVault",
            "FoldResult",
            "UnbloatConfig",
            "load_config",
            "discover_config_path",
            "BUILTIN_PRESETS",
            "CacheAwareScheduler",
            "ProviderPricing",
            "PRICING_PRESETS",
            "UnbloatError",
            "SlotNotFoundError",
            "BoardNotFoundError",
            "BranchNotFoundError",
            "InvalidPatternError",
            "ContentTooLargeError",
            "InvalidConfigError",
        }
        self.assertTrue(required_exports.issubset(set(unbloat.__all__)))
        for sym in unbloat.__all__:
            self.assertTrue(hasattr(unbloat, sym), f"Missing attribute for __all__ entry {sym}")

        self.assertTrue(issubclass(UnbloatError, ValueError))
        for lookup_cls in (SlotNotFoundError, BoardNotFoundError, BranchNotFoundError):
            self.assertTrue(issubclass(lookup_cls, UnbloatError))
            self.assertTrue(issubclass(lookup_cls, ValueError))
            self.assertTrue(issubclass(lookup_cls, KeyError))
            inst = lookup_cls("missing item")
            self.assertEqual(str(inst), "missing item")
        for err_cls in (InvalidPatternError, ContentTooLargeError, InvalidConfigError):
            self.assertTrue(issubclass(err_cls, UnbloatError))
            self.assertTrue(issubclass(err_cls, ValueError))

    def test_digest_wire_envelope_and_schema_version_on_disk(self) -> None:
        vault = UnbloatVault(root_dir=self.root / ".unbloat")
        payload = "\n".join(f"2026-12-29T08:00:{i%60:02d}Z INFO worker step={i} ok=true" for i in range(100))
        res = vault.fold(content=payload, label="service.log")
        self.assertIsInstance(res, FoldResult)
        self.assertTrue(res.folded)
        self.assertRegex(res.slot_id, SLOT_ID_RE)
        lines = res.rendered.split("\n")
        self.assertRegex(
            lines[0],
            rf"^\[UNBLOAT:{re.escape(res.slot_id)} \| label=service\.log \| type=log \| 100 lines \| \d+ -> \d+ tok \(-[\d.]+%\)\]$",
        )
        self.assertTrue(lines[-1].startswith("Recall: "))
        self.assertIn(res.slot_id, lines[-1])

        vault.board_set("plan", "step 1\nstep 2\n", note="init")
        vault.branch_start("bug-1", "check race")

        ledger_on_disk = json.loads((vault.root / "ledger.json").read_text(encoding="utf-8"))
        slot_on_disk = json.loads((vault.slots_dir / f"{res.slot_id}.json").read_text(encoding="utf-8"))
        board_on_disk = json.loads((vault.boards_dir / "plan.json").read_text(encoding="utf-8"))
        branch_on_disk = json.loads((vault.branches_dir / "bug-1.json").read_text(encoding="utf-8"))
        for doc in (ledger_on_disk, slot_on_disk, board_on_disk, branch_on_disk):
            self.assertEqual(doc.get("schema_version"), VAULT_SCHEMA_VERSION)

    def test_legacy_v09x_vault_without_schema_version_opens_losslessly(self) -> None:
        vdir = self.root / ".legacy_unbloat"
        (vdir / "slots").mkdir(parents=True)
        (vdir / "boards").mkdir(parents=True)
        (vdir / "branches").mkdir(parents=True)

        # Write 0.9.x-format ledger, regular CRLF slot, minified JSON slot, board, and branch (NO schema_version)
        (vdir / "ledger.json").write_text(
            json.dumps(
                {
                    "created_at": 1700000000.0,
                    "last_turn_at": 1700000100.0,
                    "folds_count": 2,
                    "unfolds_count": 0,
                    "searches_count": 0,
                    "raw_tokens_ingested": 1500,
                    "folded_tokens_emitted": 200,
                    "unfold_tokens_spent": 0,
                    "board_updates": 1,
                    "board_tokens_avoided": 0,
                    "branch_tokens_quarantined": 0,
                }
            ),
            encoding="utf-8",
        )
        raw_crlf = "alpha\r\nbeta\u2028gamma\r\n"
        (vdir / "slots" / "s_0123456789ab.json").write_text(
            json.dumps(
                {
                    "slot_id": "s_0123456789ab",
                    "label": "legacy.txt",
                    "sha256": "0" * 64,
                    "content_type": "document",
                    "created_at": 1700000010.0,
                    "line_count": 2,
                    "raw_tokens": 500,
                    "has_trailing_newline": True,
                    "lines": ["alpha\r", "beta\u2028gamma\r"],
                }
            ),
            encoding="utf-8",
        )
        raw_minified = '{"price":19.90,"items":[1,2,3]}'
        (vdir / "slots" / "s_abcdef012345.json").write_text(
            json.dumps(
                {
                    "slot_id": "s_abcdef012345",
                    "label": "min.json",
                    "sha256": "a" * 64,
                    "content_type": "json",
                    "created_at": 1700000020.0,
                    "line_count": 7,
                    "raw_tokens": 1000,
                    "has_trailing_newline": False,
                    "lines": ['{', '  "price": 19.90,', '  "items": [1, 2, 3]', '}'],
                    "minified_pretty": True,
                    "raw_content": raw_minified,
                }
            ),
            encoding="utf-8",
        )
        (vdir / "boards" / "roadmap.json").write_text(
            json.dumps(
                {
                    "name": "roadmap",
                    "version": 1,
                    "updated_at": 1700000030.0,
                    "note": "legacy board",
                    "current_tokens": 20,
                    "line_count": 2,
                    "delta_summary": "initial revision",
                    "current_content": "milestone 1\nmilestone 2",
                    "previous_content": None,
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        (vdir / "branches" / "legacy-exp.json").write_text(
            json.dumps(
                {
                    "name": "legacy-exp",
                    "goal": "check legacy branch",
                    "status": "active",
                    "started_at": 1700000040.0,
                    "attempts": [],
                    "resolution": None,
                    "archive_slot_id": None,
                }
            ),
            encoding="utf-8",
        )

        vault = UnbloatVault(root_dir=vdir)
        self.assertEqual(vault.restore("s_0123456789ab"), raw_crlf)
        self.assertEqual(vault.restore("s_abcdef012345"), raw_minified)
        self.assertIn("alpha", vault.unfold("s_0123456789ab", start_line=1, end_line=2))
        self.assertIn("milestone 1", vault.board_get("roadmap"))
        self.assertEqual(vault.branch_get("legacy-exp")["goal"], "check legacy branch")
        st = vault.stats()
        self.assertEqual(st["folds_count"], 2)
        self.assertEqual(st["unfolds_count"], 1)

    def test_randomized_property_byte_exact_restore_and_budget_invariants(self) -> None:
        rng = random.Random(20261229)

        def _gen_payload(kind: int) -> tuple[str, str]:
            if kind == 0:  # JSON
                obj = {
                    "txHash": "0x" + f"{rng.randrange(16**8):08x}" * 8,
                    "items": [
                        {"id": i, "status": "fail" if i == 7 else "ok", "amount": i * 10}
                        for i in range(35)
                    ],
                }
                sep = (",\r\n", ": ") if rng.random() < 0.5 else None
                raw = json.dumps(obj, indent=2 if sep is None else None)
                return raw + ("\n" if rng.random() < 0.5 else ""), "payload.json"
            if kind == 1:  # JSONL
                rows = [
                    json.dumps(
                        {
                            "ts": f"2026-12-29T00:00:{i%60:02d}Z",
                            "level": "error" if i == 12 else "info",
                            "status": 502 if i == 12 else 200,
                            "txHash": f"0x{i:064x}",
                            "msg": f"event_{i}_" + ("x" * 25),
                        }
                    )
                    for i in range(45)
                ]
                eol = "\r\n" if rng.random() < 0.5 else "\n"
                return eol.join(rows) + (eol if rng.random() < 0.5 else ""), "events.jsonl"
            if kind == 2:  # Log + Python stack trace
                lines = [f"2026-12-29T01:00:{i%60:02d}Z INFO worker seq={i} txHash=0x{i:064x}" for i in range(50)]
                lines[20:24] = [
                    "Traceback (most recent call last):",
                    '  File "/app/service/billing.py", line 142, in charge_card',
                    "    return gateway.capture(amount)",
                    "RuntimeError: upstream gateway timeout",
                ]
                return "\n".join(lines) + "\u2028tail_marker", "worker.log"
            if kind == 3:  # TypeScript code
                ts_lines = ["import { Client } from './sdk';", ""]
                for i in range(25):
                    ts_lines.extend(
                        [
                            f"export interface Payload{i} {{ id: string; txHash: string; }}",
                            f"export const handleItem{i} = async (p: Payload{i}): Promise<boolean> => {{",
                            f"  return p.id.length > {i};",
                            "};",
                        ]
                    )
                return "\r\n".join(ts_lines) + "\r\n", "handlers.ts"
            # Unified diff
            diff_lines = ["diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py", "@@ -1,30 +1,30 @@"]
            for i in range(50):
                diff_lines.append(f"+    line_{i} = process_item({i}, '0x{i:040x}')")
            return "\n".join(diff_lines), "change.diff"

        vault = UnbloatVault(root_dir=self.root / ".prop_vault", min_fold_tokens=40)
        for trial in range(30):
            payload, hint = _gen_payload(trial % 5)
            use_redact = (trial % 7 == 6)
            budget = rng.choice([None, 180, 320, 600])
            p_fields = ["txHash"] if (trial % 3 == 0) else None
            p_pats = [r"0x[0-9a-fA-F]{40,64}"] if (trial % 4 == 0) else None
            focus_q = "RuntimeError|status" if (trial % 5 == 2 and budget is None) else None

            res = vault.fold(
                content=payload,
                label=f"t{trial}_{hint}",
                budget_tokens=budget,
                focus=focus_q,
                redact_secrets=use_redact,
                preserve_fields=p_fields,
                preserve_patterns=p_pats,
                allow_cached_ref=False,
            )
            self.assertLessEqual(res.emitted_tokens, res.raw_tokens)
            if res.folded:
                self.assertEqual(res.emitted_tokens, count_tokens(res.rendered))
                if not use_redact:
                    self.assertEqual(vault.restore(res.slot_id), payload, f"Restore mismatch on trial {trial}")
                if budget is not None and focus_q is None:
                    if f"budget {budget} exceeded: floor is" not in res.rendered:
                        # Header re-stamping adds the `raw -> emitted tok (-pct%)` token tag (~10 tok)
                        self.assertLessEqual(res.emitted_tokens, budget + 18, f"Budget overflow on trial {trial}")

    def test_vault_and_fold_result_keyword_only_signature_contract(self) -> None:
        import inspect

        expected_pos_and_kw = {
            "fold": (["self", "content"], {"label", "budget_tokens", "focus", "redact_secrets", "preserve_fields", "preserve_patterns"}),
            "fold_file": (["self", "path"], {"label", "budget_tokens", "focus", "redact_secrets", "preserve_fields", "preserve_patterns"}),
            "unfold": (["self", "slot_id"], {"start_line", "end_line", "max_lines", "char_start", "char_end"}),
            "unfold_ranges": (["self", "slot_id", "ranges"], {"max_lines"}),
            "search": (["self", "slot_id", "query"], {"context_lines", "max_matches"}),
            "board_set": (["self", "name", "content"], {"note"}),
            "board_set_file": (["self", "name", "path"], {"note"}),
            "board_patch": (["self", "name", "old_text", "new_text"], {"note", "replace_all"}),
            "board_get": (["self", "name"], {"since_version"}),
            "prune": (["self"], {"max_age_days", "keep_newest", "max_bytes", "dry_run", "exclude_slot_ids"}),
        }
        for method_name, (pos_names, required_kw_only) in expected_pos_and_kw.items():
            sig = inspect.signature(getattr(UnbloatVault, method_name))
            actual_pos = [
                p.name
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            actual_kw = {
                p.name
                for p in sig.parameters.values()
                if p.kind == inspect.Parameter.KEYWORD_ONLY
            }
            self.assertEqual(actual_pos, pos_names, f"Positional args drifted on UnbloatVault.{method_name}")
            self.assertTrue(
                required_kw_only.issubset(actual_kw),
                f"Missing keyword-only args on UnbloatVault.{method_name}: {required_kw_only - actual_kw}",
            )

        # FoldResult must require keyword construction
        with self.assertRaises(TypeError):
            FoldResult("s_0123456789ab", True, "log", 10, 100, 20, 80, False, "x")  # type: ignore[misc]
        fr = FoldResult(
            slot_id="s_0123456789ab",
            folded=True,
            content_type="log",
            line_count=10,
            raw_tokens=100,
            emitted_tokens=20,
            saved_tokens=80,
            deduplicated=False,
            rendered="x",
        )
        self.assertEqual(fr.auto_pruned, 0)

        # Positional optional arguments on locked methods must raise TypeError
        vault = UnbloatVault(root_dir=self.root / ".kw_vault")
        with self.assertRaises(TypeError):
            vault.fold("hello", "bad_positional_label")  # type: ignore[misc]
        with self.assertRaises(TypeError):
            vault.unfold("s_0123456789ab", 1, 10)  # type: ignore[misc]
        with self.assertRaises(TypeError):
            vault.prune(14)  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
