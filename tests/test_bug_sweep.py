"""Regression tests for the post-0.9.9 bug sweep.

Each one fails on 0.9.9, except `test_credential_guard_compares_file_identity`, which guards
behaviour that already held on Windows.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from unbloat import vault as vault_mod
from unbloat.cli import main as cli_main
from unbloat.hooks import handle_pre_tool_bash
from unbloat.mcp_server import UnbloatMCPServer, _validate_mcp_file_path
from unbloat.parser import build_structural_digest
from unbloat.proxy import MCPFoldingProxy
from unbloat.vault import UnbloatVault, redact_secrets_text

FAKE_KEY = "sk-ant-" + "FAKEfake0000" * 3
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}


def child_env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"}


def digest(text: str, hint: str) -> str:
    return "\n".join(build_structural_digest(text, source_hint=hint).summary_lines)


class TempVaultCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.vault = UnbloatVault(root_dir=self.root / ".unbloat", min_fold_tokens=40)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def cli(self, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "unbloat.cli", "--dir", str(self.vault.root), *args],
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            env=child_env(),
            timeout=60,
        )


class TestVaultFixes(TempVaultCase):
    def test_search_and_focus_on_a_line_above_64_kib(self) -> None:
        bundle = "var a=1;" * 9300
        res = self.vault.fold(bundle, label="bundle.min.js", focus="var a")
        self.assertIn(">L1: var a=1", res.rendered)
        self.assertIn(">L1: var a=1", self.vault.search(res.slot_id, "var a"))

        # The marker follows the match, not whatever the previous line matched.
        mixed = "\n".join(["plain line"] * 40 + ["x" * 70000 + "NEEDLE"])
        out = self.vault.search(self.vault.fold(mixed, label="m.log").slot_id, "needle")
        self.assertIn(">L41:", out)
        self.assertIn(" L40: plain line", out)

    def test_search_budget_stops_a_match_inside_one_line(self) -> None:
        text = "first timeout status\n" + "a status ok " * 5000 + "\n" + "tail\n" * 30
        slot = self.vault.fold(text, label="one.log").slot_id
        started = time.monotonic()
        with mock.patch.object(vault_mod, "MAX_SEARCH_SECONDS", 1.5):
            out = self.vault.search(slot, "timeout.*status|status.*ok.*timeout")
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn("search stopped after", out)
        self.assertIn(">L1: first timeout status", out)  # found before the deadline, so still reported

    def test_search_end_anchor_matches_crlf_lines(self) -> None:
        text = "\r\n".join(f"row {i} ERROR" if i == 7 else f"row {i} fine and well" for i in range(60))
        out = self.vault.search(self.vault.fold(text, label="crlf.log").slot_id, "ERROR$")
        self.assertIn(">L8: row 7 ERROR", out)

    def test_refolding_a_large_log_is_not_quadratic(self) -> None:
        # Records that repeat the same few lines are the worst case for difflib.
        def listing(first: int) -> str:
            return "\n".join(f'  {{\n    "id": {i},\n    "ok": true,\n  }},' for i in range(first, first + 7000))

        self.vault.fold(listing(0), label="mcp:list")
        started = time.monotonic()
        res = self.vault.fold(listing(7), label="mcp:list")
        self.assertLess(time.monotonic() - started, 6)
        self.assertIn("Changed vs", res.rendered)

    def test_bounded_diff_describes_both_sides_exactly(self) -> None:
        rng = random.Random(7)
        for cells in (vault_mod.MAX_DIFF_CELLS, 0):  # difflib path, then the anchor path
            with mock.patch.object(vault_mod, "MAX_DIFF_CELLS", cells):
                for _ in range(150):
                    a = [str(rng.randint(0, 40)) for _ in range(rng.randint(0, 60))]
                    b = [x if rng.random() < 0.8 else "new" for x in a if rng.random() < 0.9]
                    rebuilt: list[str] = []
                    at = 0
                    for tag, i1, i2, j1, j2 in vault_mod._diff_opcodes(a, b):
                        self.assertEqual((i1, j1), (at, len(rebuilt)))
                        if tag == "equal":
                            self.assertEqual(a[i1:i2], b[j1:j2])
                        rebuilt += b[j1:j2]
                        at = i2
                    self.assertEqual((at, rebuilt), (len(a), b))

    def test_delta_digest_says_how_many_spans_it_left_out(self) -> None:
        lines = [f"def {'abcdefgh'[i % 8]}_{i}_view(request): return process(request, {i})" for i in range(400)]
        self.vault.fold("\n".join(lines), label="h.py")
        for i in range(0, 400, 20):
            lines[i] += "  # changed"
        out = self.vault.fold("\n".join(lines), label="h.py", max_outline_items=400).rendered
        self.assertIn("Changed vs", out)
        self.assertIn("(+8 more changed spans not listed)", out)

    def test_non_ascii_names_do_not_overwrite_each_other(self) -> None:
        names = ["迁移计划", "回滚计划", "План", "🚀", "🔥", "कि", "की", "!!!", "???"]
        for name in names:
            self.vault.board_set(name, f"content of {name}")
        for name in names:
            self.assertIn(f"content of {name}", self.vault.board_get(name))
        self.assertEqual(len(self.vault.list_boards()), len(names))
        for board in self.vault.list_boards():  # the listed name must open the same board
            self.assertIn("content of", self.vault.board_get(board["name"]))

        self.vault.branch_start("登录问题", "login")
        self.vault.branch_note("登录问题", "first attempt")
        self.vault.branch_start("支付问题", "payment")
        attempts = {b["goal"]: b["attempts"] for b in self.vault.list_branches()}
        self.assertEqual(attempts, {"login": 1, "payment": 0})

        self.assertEqual(self.vault.board_set("Design Doc v2!", "x")["name"], "design-doc-v2")

    def test_board_delta_keeps_lines_that_look_like_diff_headers(self) -> None:
        body = [f"SELECT {i} FROM accounts WHERE region = 'eu';" for i in range(40)]
        self.vault.board_set("sql", "\n".join(["-- DO NOT RUN ON PROD", *body]))
        receipt = self.vault.board_set("sql", "\n".join([*body, "++counter"]))
        self.assertIn("+1/-1", receipt["delta_summary"])
        delta = self.vault.board_get("sql", since_version=1)
        self.assertIn("--- DO NOT RUN ON PROD", delta)
        self.assertIn("+++counter", delta)
        self.assertIn("(+1/-1 lines", delta)

    def test_board_patch_matches_a_multiline_snippet_on_a_crlf_board(self) -> None:
        self.vault.board_set("doc", "one\r\ntwo\r\nthree\r\n")
        self.vault.board_patch("doc", old_text="one\ntwo", new_text="1\n2")
        board = json.loads((self.vault.boards_dir / "doc.json").read_text(encoding="utf-8"))
        self.assertEqual(board["current_content"], "1\r\n2\r\nthree\r\n")

    def test_minified_json_keeps_numbers_and_repeated_keys(self) -> None:
        rows = ",".join('{"price":19.90,"qty":1E5,"note":"caf\\u00e9"}' for _ in range(60))
        text = '{"dup":1,"dup":2,"empty":[],"rows":[' + rows + "]}"
        slot = self.vault.fold(text, label="prices.json").slot_id
        shown = self.vault.unfold(slot, start_line=1, end_line=12)
        self.assertIn('"price": 19.90', shown)
        self.assertIn('"qty": 1E5', shown)
        self.assertIn('"dup": 1', shown)
        self.assertIn('"dup": 2', shown)
        self.assertIn('"note": "café"', shown)
        self.assertEqual(self.vault.restore(slot), text)

    def test_two_line_minified_jsonl_expands_per_record_and_restores_byte_exact(self) -> None:
        rec1 = '{"tool":"search","answers":[' + ",".join(
            f'{{"id":{i},"status":"ok","price":19.90,"detail":"answer-{i}-payload"}}'
            for i in range(1, 16)
        ) + "]}"
        rec2 = '{"tool":"fetch","answers":[' + ",".join(
            f'{{"id":{i},"status":"{"err" if i == 23 else "ok"}","qty":1E5,"detail":"answer-{i}-payload"}}'
            for i in range(16, 30)
        ) + "]}"
        raw = rec1 + "\n" + rec2
        self.assertEqual(raw.count("\n"), 1)

        res = self.vault.fold(raw, label="tool_answers.jsonl")
        self.assertTrue(res.folded)
        self.assertGreater(res.line_count, 100)

        # search() and unfold() return short readable slices instead of giant lines.
        hit = self.vault.search(res.slot_id, '"status": "err"')
        self.assertIn('"status": "err"', hit)
        self.assertLess(len(hit), 1000)

        chunk = self.vault.unfold(res.slot_id, start_line=1, end_line=12)
        self.assertIn('"tool": "search"', chunk)
        self.assertIn('"price": 19.90', chunk)

        # restore() stays 100% byte-identical to the original 2-line minified blob.
        self.assertEqual(self.vault.restore(res.slot_id), raw)

    def test_concatenated_and_long_line_jsonl_expands_safely(self) -> None:
        from unbloat.parser import pretty_json_records_verbatim

        # Concatenated JSON objects on a single line.
        concat = "".join(
            f'{{"idx":{i},"val":19.90,"pad":"{"x" * 120}"}}' for i in range(25)
        )
        res = self.vault.fold(concat, label="stream.json")
        self.assertTrue(res.folded)
        self.assertGreater(res.line_count, 50)
        self.assertEqual(self.vault.restore(res.slot_id), concat)

        # Multi-line JSONL (>3 lines) with ultra-long minified lines (>= 1000 chars).
        long_lines = "\n".join(
            f'{{"record":{i},"items":[' + ",".join(f'{{"k":"v{j}","n":{j}}}' for j in range(60)) + "]}"
            for i in range(6)
        )
        res_long = self.vault.fold(long_lines, label="long.jsonl")
        self.assertTrue(res_long.folded)
        self.assertGreater(res_long.line_count, 200)
        self.assertEqual(self.vault.restore(res_long.slot_id), long_lines)

        # Mixed log starting with '{' must NOT be rewritten.
        mixed = '{"ok":1}\nPLAIN LOG LINE THAT IS NOT JSON\n'
        self.assertIsNone(pretty_json_records_verbatim(mixed))

    def test_lone_surrogate_survives_the_vault(self) -> None:
        text = "\n".join(f"row {i} payload cut here \ud83d" for i in range(120))
        slot = self.vault.fold(text, label="cut.log").slot_id
        self.assertEqual(self.vault.restore(slot), text)

    def test_handoff_capsule_lists_newest_slots_and_the_omitted_count(self) -> None:
        now = time.time()
        for i in range(34):
            res = self.vault.fold("\n".join(f"job {i} line {n} finished ok" for n in range(60)), label=f"run-{i}")
            os.utime(self.vault.slots_dir / f"{res.slot_id}.json", (now + i, now + i))
        capsule = self.vault.export_handoff_capsule()
        self.assertIn(": run-33 (", capsule)
        self.assertNotIn(": run-3 (", capsule)
        self.assertIn("(+4 older slots", capsule)


class TestRedactionFixes(TempVaultCase):
    def test_bearer_token_in_every_quoting_style(self) -> None:
        token = "abc/def+ghi" + "Z9" * 12 + "/tail+end=="
        for text in (
            f"Authorization: Bearer {token}",
            f'{{"Authorization": "Bearer {token}"}}',
            f"{{'authorization': 'Bearer {token}'}}",
            f'{{\\"Authorization\\": \\"Bearer {token}\\"}}',
        ):
            out, count = redact_secrets_text(text)
            self.assertEqual(count, 1, text)
            for part in ("abc/def", "Z9Z9", "tail+end"):
                self.assertNotIn(part, out)

    def test_labels_notes_and_goals_are_redacted_too(self) -> None:
        vault = UnbloatVault(root_dir=self.root / "red", min_fold_tokens=40, redact_secrets=True)
        res = vault.fold("\n".join(f"line {i} of output" for i in range(80)), label=f"cmd:deploy {FAKE_KEY}")
        self.assertNotIn(FAKE_KEY, res.rendered)
        self.assertNotIn(FAKE_KEY, vault.board_set("b", "text", note=f"used {FAKE_KEY}")["receipt"])
        self.assertNotIn(FAKE_KEY, vault.branch_start("x", goal=f"try {FAKE_KEY}"))
        for path in vault.root.rglob("*.json"):
            self.assertNotIn(FAKE_KEY, path.read_text(encoding="utf-8"), path.name)

    def test_run_redacts_partial_output_on_timeout(self) -> None:
        script = f"import time; print('{FAKE_KEY}', flush=True); time.sleep(30)"
        out = self.cli("run", "--redact", "--timeout", "2", "--", sys.executable, "-c", script).stdout.decode()
        self.assertIn("timed out", out)
        self.assertIn("[REDACTED:ANTHROPIC_KEY]", out)
        self.assertNotIn(FAKE_KEY, out)


class TestParserFixes(unittest.TestCase):
    def test_collection_error_is_not_reported_as_a_pass(self) -> None:
        report = "\n".join(
            [
                "============================= test session starts =============================",
                "collected 4 items / 1 error",
                "",
                "=========================== short test summary info ===========================",
                "ERROR tests/test_pay.py - ModuleNotFoundError: No module named 'stripe'",
                "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!",
                "============================== 1 error in 0.12s ===============================",
            ]
        )
        out = digest(report, "cmd:pytest")
        self.assertIn("[L5] ERROR tests/test_pay.py", out)
        self.assertNotIn("reports a pass", out)

        green = "tests/test_a.py ....\nERROR    root:app.py:12 expected in this test\n============ 4 passed in 0.10s ============"
        self.assertIn("reports a pass", digest(green, "cmd:pytest"))
        self.assertNotIn("reports a pass", digest("=== FAIL\n--- 3 skipped\n=== 0 passed ===", "cmd:pytest"))

    def test_lower_case_severity_gets_a_line_anchor(self) -> None:
        for bad in (
            'time=12:00 level=error msg="db down"',
            '{"level":"error","msg":"db down"}',
            "error[E0382]: borrow of moved value",
            "src/a.ts(3,4): error TS2304: Cannot find name",
            "2026-12-20T10:00:01Z error db down",
        ):
            log = [f"2026-12-20T10:00:{i:02d}Z level=info msg=ok" for i in range(50)]
            log[30] = bad
            self.assertRegex(digest("\n".join(log), "app.log"), r"Hotspots[^\n]*\n  \[L31\]", bad)
        log[30] = "worker reported an error while closing"
        self.assertIn("[L31] worker reported an error", digest("\n".join(log), "app.log"))

    def test_outlier_anchor_points_into_its_own_array(self) -> None:
        doc = {
            "users": [{"id": i, "active": True} for i in range(1, 40)],
            "orders": [{"id": i, "status": "failed" if i == 17 else "paid"} for i in range(1, 40)],
        }
        text = json.dumps(doc, indent=2)
        found = re.search(r"OUTLIER \[L(\d+)\] 17: status", digest(text, "dump.json"))
        assert found is not None
        lines = text.split("\n")
        at = int(found.group(1))
        self.assertEqual(lines[at - 1].strip(), '"id": 17,')
        self.assertIn("failed", lines[at])

    def test_definitions_in_rust_go_and_java(self) -> None:
        rust = "pub struct Repo {\n}\npub(crate) async fn load(id: u8) -> u8 {\n}\npub enum Kind {\n}"
        go = "type Repo struct {\n}\nfunc (r *Repo) Load(id int) error {\n}"
        java = "public class Pay {\n  private Map<String, List<Foo>> load(int id) throws IOException {\n    return find(id);\n  }\n  public Pay(int a) {\n  }\n}"
        for text, hint, wanted in (
            (rust, "a.rs", ["struct Repo", "fn load", "enum Kind"]),
            (go, "a.go", ["type Repo", "(r *Repo) Load"]),
            (java, "Pay.java", ["class Pay", "load(int id)", "public Pay(int a)"]),
        ):
            out = digest(text, hint)
            for name in wanted:
                self.assertRegex(out, r"\[L\d+-L\d+\] [^\n]*" + re.escape(name), hint)
            self.assertNotIn("return find", out)


class TestMcpServerFixes(TempVaultCase):
    def test_server_survives_batches_and_stray_values(self) -> None:
        frames = [
            INIT,
            [{"jsonrpc": "2.0", "id": 2, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}],
            42,
            None,
            [],
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "unbloat_fold", "arguments": {"content": "halo \ud83d"}}},
            {"jsonrpc": "2.0", "id": 99, "method": "ping"},
        ]
        proc = subprocess.run(
            [sys.executable, "-m", "unbloat.cli", "--dir", str(self.vault.root), "mcp"],
            input=b"".join(json.dumps(f).encode() + b"\n" for f in frames),
            capture_output=True,
            env=child_env(),
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        replies = [json.loads(ln) for ln in proc.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies[1]], [2])
        self.assertEqual([r["error"]["code"] for r in replies[2:5]], [-32600] * 3)
        self.assertEqual(replies[5]["result"]["content"][0]["text"], "halo \ud83d")
        self.assertEqual(replies[6]["id"], 99)

    @unittest.skipUnless(sys.platform == "win32", "Windows path spellings")
    def test_credential_guard_covers_other_windows_spellings(self) -> None:
        home = self.root.resolve() / "home"
        key = home / ".ssh" / "id_rsa"
        key.parent.mkdir(parents=True)
        key.write_text("dummy", encoding="utf-8")
        ordinary = home / "notes.txt"
        ordinary.write_text("ok", encoding="utf-8")
        plain = str(key)
        drive, rest = plain[0], plain[2:]
        with mock.patch("pathlib.Path.home", return_value=home):
            for roots in ("", str(home)):
                with mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": roots}):
                    for spelling in (
                        plain,
                        plain.upper(),
                        f"\\\\?\\{plain}",
                        f"\\\\.\\{plain}",
                        f"\\\\localhost\\{drive}${rest}",
                        f"\\\\127.0.0.1\\{drive}${rest}",
                        f"\\\\?\\UNC\\localhost\\{drive}${rest}",
                    ):
                        with self.assertRaises(PermissionError, msg=spelling):
                            _validate_mcp_file_path(spelling)
                    self.assertEqual(_validate_mcp_file_path(f"\\\\?\\{ordinary}"), ordinary)

    def test_credential_guard_compares_file_identity(self) -> None:
        home = self.root.resolve() / "home"
        key = home / ".ssh" / "id_rsa"
        key.parent.mkdir(parents=True)
        key.write_text("dummy", encoding="utf-8")
        other_case = home / ".SSH" / "id_rsa"
        if not other_case.exists():
            self.skipTest("case-sensitive file system")
        with mock.patch("pathlib.Path.home", return_value=home), mock.patch.dict(os.environ, {"UNBLOAT_ALLOWED_ROOTS": ""}):
            with self.assertRaises(PermissionError):
                _validate_mcp_file_path(str(other_case))


DOWNSTREAM = r"""
import json, sys
mode = sys.argv[1]
big = "\n".join("row %d value alpha beta" % i for i in range(300))
def out(text):
    sys.stdout.write(text + "\n"); sys.stdout.flush()
for line in sys.stdin:
    frame = json.loads(line)
    if mode == "die":
        sys.exit(3)
    if mode == "noise":
        out("8080"); out("null"); out('"text"')
    reqs = frame if isinstance(frame, list) else [frame]
    replies = []
    for req in reqs:
        if "id" not in req or "method" not in req:
            continue
        if mode == "sameid":
            out(json.dumps({"jsonrpc": "2.0", "id": req["id"], "method": "roots/list"}))
        text = "cut \ud83d" if mode == "surrogate" else big
        replies.append({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": text}]}})
    out(json.dumps(replies if isinstance(frame, list) else replies[0]))
"""


class TestMcpProxyFixes(TempVaultCase):
    def talk(self, mode: str, frames: list, expect: int) -> tuple[list, "subprocess.Popen[bytes]"]:
        """Send frames while keeping stdin open, and read until `expect` replies arrived."""
        server = self.root / "server.py"
        server.write_text(DOWNSTREAM, encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-m", "unbloat.cli", "--dir", str(self.vault.root), "proxy", "--", sys.executable, str(server), mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=child_env(),
        )
        assert proc.stdin is not None and proc.stdout is not None
        replies: list = []

        def read() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                got = json.loads(line)
                replies.extend(got if isinstance(got, list) else [got])

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            for frame in frames:
                proc.stdin.write(json.dumps(frame).encode() + b"\n")
                proc.stdin.flush()
            deadline = time.monotonic() + 30
            while len(replies) < expect and time.monotonic() < deadline:
                time.sleep(0.02)
            if mode == "die":
                proc.wait(timeout=30)  # must end although the client is still connected
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(5)
            proc.stdout.close()
        return replies, proc

    @staticmethod
    def call(req_id: int) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": "dump", "arguments": {}}}

    def test_noise_on_stdout_does_not_stop_the_bridge(self) -> None:
        replies, _ = self.talk("noise", [self.call(1), self.call(2)], 2)
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertTrue(all("[UNBLOAT:" in r["result"]["content"][0]["text"] for r in replies))

    def test_batches_are_folded_and_local_tools_answered(self) -> None:
        local = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "unbloat_stats"}}
        replies, _ = self.talk("plain", [[self.call(1), self.call(2), local]], 3)
        by_id = {r["id"]: r["result"]["content"][0]["text"] for r in replies}
        self.assertEqual(sorted(by_id), [1, 2, 3])
        self.assertIn("[UNBLOAT:", by_id[1])
        self.assertIn("[UNBLOAT:", by_id[2])
        self.assertIn("vault_dir", by_id[3])

    def test_lone_surrogate_in_a_result_is_relayed(self) -> None:
        replies, _ = self.talk("surrogate", [self.call(1), self.call(2)], 2)
        self.assertEqual([r["result"]["content"][0]["text"] for r in replies], ["cut \ud83d"] * 2)

    def test_server_request_with_the_same_id_keeps_the_call_pending(self) -> None:
        replies, _ = self.talk("sameid", [self.call(7)], 2)
        self.assertEqual(replies[0].get("method"), "roots/list")
        self.assertIn("[UNBLOAT:", replies[1]["result"]["content"][0]["text"])

    def test_dead_server_fails_open_requests_and_ends_the_proxy(self) -> None:
        replies, proc = self.talk("die", [self.call(5)], 1)
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], [(5, -32000)])
        self.assertEqual(proc.returncode, 3)

    def test_paginated_tools_list_adds_local_tools_once(self) -> None:
        proxy = MCPFoldingProxy(vault=self.vault)
        names: list[str] = []
        for req_id, params, tool in ((1, {}, "a"), (2, {"cursor": "p2"}, "b")):
            proxy.handle_client_message({"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": params})
            page = proxy.handle_server_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": tool}]}})
            names += [t["name"] for t in page["result"]["tools"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("unbloat_unfold", names)


class TestApiProxyFixes(TempVaultCase):
    def test_upstream_failure_on_a_reused_connection_returns_502(self) -> None:
        from unbloat.api_proxy import create_api_proxy_server

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/fail":
                    self.connection.close()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def handle_error(self) -> None:
                pass

        upstream = HTTPServer(("127.0.0.1", 0), Upstream)
        upstream.handle_error = lambda *_: None  # type: ignore[method-assign]
        proxy = create_api_proxy_server(port=0, upstream=f"http://127.0.0.1:{upstream.server_port}", vault=self.vault)
        for server in (upstream, proxy):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", proxy.server_address[1], timeout=20)
            statuses = []
            for path in ("/v1/ok", "/v1/fail"):
                conn.request("GET", path)
                resp = conn.getresponse()
                resp.read()
                statuses.append(resp.status)
            conn.close()
            self.assertEqual(statuses, [200, 502])
        finally:
            for server in (proxy, upstream):
                server.shutdown()
                server.server_close()


class TestCliFixes(TempVaultCase):
    def slot_from(self, output: bytes) -> str:
        found = re.search(rb"\[UNBLOAT:(s_[0-9a-f]+)", output)
        assert found is not None, output
        return found.group(1).decode()

    def test_stdin_run_and_board_keep_carriage_returns(self) -> None:
        raw = "\r\n".join(f"row {i} some payload text" for i in range(200)).encode()
        self.assertEqual(self.vault.restore(self.slot_from(self.cli("fold", stdin=raw).stdout)).encode(), raw)

        script = "import sys; sys.stdout.buffer.write(b'\\r'.join(b'%d%% done of the download' % i for i in range(200)))"
        out = self.cli("run", "--", sys.executable, "-c", script)
        self.assertEqual(self.vault.restore(self.slot_from(out.stdout)).count("\r"), 199)

        src = self.root / "draft.txt"
        src.write_bytes(b"a\r\nb\r\n")
        self.cli("board", "set", "draft", str(src))
        board = json.loads((self.vault.boards_dir / "draft.json").read_text(encoding="utf-8"))
        self.assertEqual(board["current_content"], "a\r\nb\r\n")

    def test_timeout_also_stops_what_a_shell_started(self) -> None:
        marker = self.root / "finished.txt"
        script = self.root / "slow.py"
        script.write_text(f"import time\nprint('begin', flush=True)\ntime.sleep(8)\nopen({str(marker)!r}, 'w').close()\n", encoding="utf-8")
        started = time.monotonic()
        out = self.cli("run", "--timeout", "2", "--", f'"{sys.executable}" "{script}" && echo end')
        elapsed = time.monotonic() - started
        self.assertEqual(out.returncode, 124)
        self.assertIn(b"begin", out.stdout)
        self.assertLess(elapsed, 7.5)
        time.sleep(max(0.0, 9 - elapsed))
        self.assertFalse(marker.exists(), "the grandchild kept running after the timeout")

    def test_os_errors_print_one_line(self) -> None:
        with mock.patch("unbloat.vault.UnbloatVault.fold_file", side_effect=PermissionError(13, "Permission denied")):
            err = io.StringIO()
            with mock.patch("sys.stderr", err), redirect_stdout(io.StringIO()):
                code = cli_main(["--dir", str(self.vault.root), "fold", "x.txt"])
        self.assertEqual(code, 2)
        self.assertIn("Permission denied", err.getvalue())


class TestHookFixes(unittest.TestCase):
    @staticmethod
    def wrap(command: str, **extra: object) -> str | None:
        out = handle_pre_tool_bash({"tool_name": "Bash", "tool_input": {"command": command, **extra}})
        return None if out is None else out["hookSpecificOutput"]["updatedInput"]["command"]

    def test_watchers_and_streams_are_left_alone(self) -> None:
        for command in ("tsc -w", "jest --watchAll", "npm test -- --watchAll", "docker logs -ft app", "kubectl logs -tf pod", "pytest --trace"):
            self.assertIsNone(self.wrap(command), command)
        for command in ("git diff -w", "jest -w 4", "npm test -- --watchAll=false", "docker logs --tail 50 app"):
            self.assertEqual(self.wrap(command), f"unbloat run -- {command}")

    def test_agent_timeout_and_background_are_respected(self) -> None:
        self.assertEqual(self.wrap("pytest -q", timeout=600000), "unbloat run --timeout 600 -- pytest -q")
        self.assertEqual(self.wrap("pytest -q", timeout=120000), "unbloat run -- pytest -q")
        self.assertIsNone(self.wrap("cargo build", run_in_background=True))


class TestAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "session.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def audit(self, rows: list[dict]) -> dict:
        from unbloat.audit import audit_transcripts

        self.path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return audit_transcripts([self.path], provider="anthropic-sonnet", threshold_tokens=100)

    def test_parallel_tool_calls_are_one_request(self) -> None:
        rows: list[dict] = [{"type": "user", "message": {"role": "user", "content": "go"}}]
        truth = 0
        for step in range(6):
            usage = {"input_tokens": 1000 * (step + 1)}
            truth += usage["input_tokens"]
            for n in range(4 if step < 5 else 0):
                block = {"type": "tool_use", "id": f"t{step}-{n}", "name": "Read", "input": {}}
                rows.append({"type": "assistant", "message": {"id": f"m{step}", "role": "assistant", "content": [block], "usage": usage}})
            for n in range(4 if step < 5 else 0):
                result = {"type": "tool_result", "tool_use_id": f"t{step}-{n}", "content": "short"}
                rows.append({"type": "user", "message": {"role": "user", "content": [result]}})
        rows.append({"type": "assistant", "message": {"id": "m5", "role": "assistant", "content": "done", "usage": {"input_tokens": 6000}}})
        report = self.audit(rows)
        self.assertEqual(report["total_turns"], 6)
        self.assertEqual(report["cumulative_replay_tokens"], truth)

    def test_codex_tool_loop_counts_every_request(self) -> None:
        def item(payload: dict, kind: str = "response_item") -> dict:
            return {"type": kind, "timestamp": "2026-12-20T10:00:00Z", "payload": payload}

        rows = [item({"type": "message", "role": "user", "content": "go"})]
        truth = 0
        for step in range(1, 11):
            rows.append(item({"type": "function_call", "name": "shell", "arguments": "{}", "call_id": f"c{step}"}))
            truth += 1000 * step
            event = item(
                {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1000 * step}, "total_token_usage": {"input_tokens": truth}}},
                "event_msg",
            )
            rows += [event, event]  # Codex repeats the event when only the rate limits changed
            if step < 10:
                rows.append(item({"type": "function_call_output", "call_id": f"c{step}", "output": "ok"}))
        report = self.audit(rows)
        self.assertEqual(report["total_turns"], 10)
        self.assertEqual(report["cumulative_replay_tokens"], truth)

    def test_tool_loop_without_usage_counts_each_round(self) -> None:
        rows = [{"role": "user", "content": "go"}]
        for step in range(5):
            rows += [{"role": "assistant", "content": f"step {step}"}, {"role": "tool", "content": "a"}, {"role": "tool", "content": "b"}]
        rows.append({"role": "assistant", "content": "done"})
        self.assertEqual(self.audit(rows)["total_turns"], 6)

    def test_mentioning_a_compaction_marker_is_not_a_compaction(self) -> None:
        big = "\n".join(f"line {i} of the tool output" for i in range(120))

        def rows(text: str) -> list[dict]:
            out: list[dict] = [{"role": "user", "content": "go"}, {"role": "tool", "content": big}]
            for _ in range(4):
                out += [{"role": "user", "content": "next"}, {"role": "tool", "content": text}]
            return out

        plain = self.audit(rows("grep: nothing"))["top_bloat_bombs"][0]["remaining_turns"]
        for text in ("subtype compact_boundary", "docs mention <CONTEXT_SUMMARY> tags"):
            self.assertEqual(self.audit(rows(text))["top_bloat_bombs"][0]["remaining_turns"], plain)


class TestTokenizerAndLauncherFixes(unittest.TestCase):
    def test_fallback_does_not_count_capitals_letter_by_letter(self) -> None:
        import unbloat.tokenizer as tk

        with mock.patch.object(tk, "_load_tiktoken", lambda *_: None):
            self.assertLessEqual(tk.count_tokens("ERROR FAILED TIMEOUT"), 4)
            self.assertLessEqual(tk.count_tokens("MAX_RETRY_COUNT"), 7)
            self.assertGreater(tk.count_tokens("half \ud83d"), 0)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    @unittest.skipUnless(sys.platform == "win32", "per-user Python folders are a Windows layout")
    def test_launcher_skips_a_python_that_does_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "Programs" / "Python" / "Python39" / "python.exe"
            broken.parent.mkdir(parents=True)
            broken.write_text("not a program", encoding="utf-8")
            env = {**os.environ, "LOCALAPPDATA": tmp, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
            proc = subprocess.run(
                [str(shutil.which("node")), str(ROOT / "bin" / "unbloat.mjs"), "--version"], capture_output=True, env=env, timeout=60
            )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        self.assertIn(b"unbloat ", proc.stdout)


if __name__ == "__main__":
    unittest.main()
