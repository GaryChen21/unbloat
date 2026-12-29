"""Isolated unit tests for `unbloat doctor` and `unbloat setup` (`src/unbloat/onboarding.py`).

Safety invariant: ALL tests operate strictly inside `tempfile.TemporaryDirectory()` via injected
`home_dir`, `cwd`, `env`, and `--config-path`. No file in the host user's home directory is ever read or touched.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from unbloat.cli import main
from unbloat.errors import UnbloatError
from unbloat.onboarding import (
    format_doctor_report,
    format_setup_report,
    resolve_client_config_path,
    run_doctor,
    run_setup,
)
from unbloat.vault import UnbloatVault


class TestOnboardingDoctorAndSetup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.fake_home = self.base / "home"
        self.fake_cwd = self.base / "workspace"
        self.fake_home.mkdir(parents=True)
        self.fake_cwd.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_doctor_is_strictly_readonly_and_detects_clients_and_config(self) -> None:
        # 1. Completely empty home + workspace: doctor must NOT create any directories or files
        rep_empty = run_doctor(
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
            platform_name="linux",
        )
        self.assertTrue(rep_empty["ok"])
        self.assertEqual(rep_empty["exit_code"], 0)
        self.assertEqual(list(self.fake_home.iterdir()), [])
        self.assertEqual(list(self.fake_cwd.iterdir()), [])

        # Verify every reported client config path lives inside fake_home
        for cl in rep_empty["clients"]:
            self.assertTrue(
                Path(cl["config_path"]).resolve().is_relative_to(self.fake_home),
                f"Leaked path outside fake_home: {cl['config_path']}",
            )

        # 2. Populate isolated client states + active vault + .unbloat.toml
        (self.fake_cwd / ".unbloat.toml").write_text('[unbloat]\npreset = "web3"\n', encoding="utf-8")
        vault = UnbloatVault(root_dir=self.fake_cwd / ".unbloat", min_fold_tokens=50)
        vault.fold("\n".join(f"2026-12-29T00:00:{i%60:02d}Z INFO item={i}" for i in range(80)), label="run.log")

        # Cursor: configured
        cursor_cfg = self.fake_home / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_text(
            json.dumps({"mcpServers": {"unbloat": {"command": "python", "args": ["-m", "unbloat.cli", "mcp"]}}}),
            encoding="utf-8",
        )

        # Claude Code: detected + hooks installed, but MCP not yet configured
        (self.fake_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        claude_settings = self.fake_home / ".claude" / "settings.json"
        claude_settings.parent.mkdir(parents=True)
        claude_settings.write_text(
            json.dumps({"hooks": {"PreToolUse": [{"command": "unbloat hook pre-tool"}]}}),
            encoding="utf-8",
        )

        # Codex: detected with quoted project table, MCP not configured
        codex_cfg = self.fake_home / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        codex_cfg.write_text('model = "gpt-5"\n\n[projects."/tmp/app"]\ntrust_level = "trusted"\n', encoding="utf-8")

        rep = run_doctor(
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
            platform_name="linux",
        )
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["exit_code"], 0)
        self.assertEqual(rep["vault"]["status"], "ok")
        self.assertTrue(rep["vault"]["ledger_exists"])
        self.assertEqual(rep["vault"]["schema_version"], 1)
        self.assertEqual(rep["vault"]["slot_count"], 1)
        self.assertGreater(rep["vault"]["net_tokens_saved"], 0)
        self.assertEqual(rep["project_config"]["status"], "ok")
        self.assertEqual(rep["project_config"]["preset"], "web3")

        by_client = {c["client"]: c for c in rep["clients"]}
        self.assertTrue(by_client["cursor"]["mcp_configured"])
        self.assertIsNone(by_client["cursor"]["setup_command"])

        self.assertTrue(by_client["claude-code"]["detected"])
        self.assertFalse(by_client["claude-code"]["mcp_configured"])
        self.assertTrue(by_client["claude-code"]["hooks_configured"])
        self.assertEqual(
            by_client["claude-code"]["setup_command"],
            "unbloat setup --client claude-code --apply",
        )

        self.assertTrue(by_client["codex"]["detected"])
        self.assertFalse(by_client["codex"]["mcp_configured"])

        rendered = format_doctor_report(rep)
        self.assertIn("[OK] cursor: MCP configured", rendered)
        self.assertIn("[WARN] claude-code:", rendered)
        self.assertIn("hooks installed", rendered)
        self.assertIn("[OK] Doctor finished with 0 hard failures.", rendered)

    def test_doctor_returns_exit_1_on_invalid_config_or_unwritable_vault(self) -> None:
        bad_cfg = self.fake_cwd / ".unbloat.toml"
        bad_cfg.write_text('preset = "nonexistent_preset"\n', encoding="utf-8")

        rep_bad_cfg = run_doctor(
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
            platform_name="linux",
        )
        self.assertFalse(rep_bad_cfg["ok"])
        self.assertEqual(rep_bad_cfg["exit_code"], 1)
        self.assertEqual(rep_bad_cfg["project_config"]["status"], "fail")
        self.assertIn("[FAIL] Project Config:", format_doctor_report(rep_bad_cfg))

        # CLI `unbloat doctor --json` with isolated home + broken --config returns exit 1 and valid JSON
        out_buf = io.StringIO()
        with mock.patch("pathlib.Path.home", return_value=self.fake_home):
            with redirect_stdout(out_buf):
                rc = main(
                    [
                        "--dir",
                        str(self.fake_cwd / ".v_ok"),
                        "--config",
                        str(bad_cfg),
                        "doctor",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 1)
        cli_json = json.loads(out_buf.getvalue())
        self.assertFalse(cli_json["ok"])
        self.assertEqual(cli_json["exit_code"], 1)

        # Vault path blocked by a regular file -> unwritable vault -> exit 1
        bad_cfg.unlink()
        blocked_vault = self.fake_cwd / "file_blocking_vault"
        blocked_vault.write_text("not a directory", encoding="utf-8")
        rep_bad_vault = run_doctor(
            vault_dir=blocked_vault,
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
        )
        self.assertFalse(rep_bad_vault["ok"])
        self.assertEqual(rep_bad_vault["exit_code"], 1)
        self.assertEqual(rep_bad_vault["vault"]["status"], "fail")

    def test_setup_dry_run_never_creates_or_modifies_files(self) -> None:
        res = run_setup(
            "cursor",
            apply=False,
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
        )
        self.assertFalse(res["applied"])
        self.assertTrue(res["changed"])
        target = Path(res["target_path"])
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists())
        self.assertIn("--apply", res["apply_command"])
        self.assertIn("DRY-RUN PREVIEW", format_setup_report(res))

    def test_setup_json_clients_preserve_servers_create_backup_are_idempotent_and_uninstall(self) -> None:
        fixed_clock = lambda: 1767000000.0  # deterministic backup timestamp
        custom_vault = self.fake_cwd / ".shared_vault"

        # Test standard mcpServers clients (`cursor`, `claude-code`, `antigravity`) + `opencode` (`mcp`)
        for client_name, top_key in (
            ("cursor", "mcpServers"),
            ("claude-code", "mcpServers"),
            ("antigravity", "mcpServers"),
            ("opencode", "mcp"),
        ):
            cfg_path, _ = resolve_client_config_path(client_name, home_dir=self.fake_home, env={})
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            initial_obj = {
                "customSetting": True,
                top_key: {
                    "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]},
                },
            }
            initial_text = json.dumps(initial_obj, indent=2) + "\n"
            cfg_path.write_text(initial_text, encoding="utf-8")

            # 1. First `--apply` merges `unbloat`, keeps `github` & `customSetting`, and creates `.bak`
            r1 = run_setup(
                client_name,
                apply=True,
                vault_dir=custom_vault,
                home_dir=self.fake_home,
                cwd=self.fake_cwd,
                env={},
                clock_fn=fixed_clock,
            )
            self.assertTrue(r1["applied"])
            self.assertTrue(r1["changed"])
            self.assertIsNotNone(r1["backup_path"])
            bak_path = Path(r1["backup_path"])
            self.assertTrue(bak_path.is_file())
            self.assertEqual(bak_path.read_text(encoding="utf-8"), initial_text)

            after_r1_text = cfg_path.read_text(encoding="utf-8")
            parsed_r1 = json.loads(after_r1_text)
            self.assertTrue(parsed_r1["customSetting"])
            self.assertIn("github", parsed_r1[top_key])
            self.assertIn("unbloat", parsed_r1[top_key])
            if client_name == "opencode":
                self.assertEqual(parsed_r1["mcp"]["unbloat"]["type"], "local")
                self.assertEqual(
                    parsed_r1["mcp"]["unbloat"]["command"],
                    ["python", "-m", "unbloat.cli", "mcp"],
                )
                self.assertEqual(
                    parsed_r1["mcp"]["unbloat"]["environment"]["UNBLOAT_DIR"],
                    str(custom_vault.resolve()),
                )
            else:
                self.assertEqual(parsed_r1["mcpServers"]["unbloat"]["command"], "python")
                self.assertEqual(
                    parsed_r1["mcpServers"]["unbloat"]["env"]["UNBLOAT_DIR"],
                    str(custom_vault.resolve()),
                )

            # 2. Second `--apply` is 100% idempotent (byte-for-byte identical, changed=False)
            r2 = run_setup(
                client_name,
                apply=True,
                vault_dir=custom_vault,
                home_dir=self.fake_home,
                cwd=self.fake_cwd,
                env={},
                clock_fn=fixed_clock,
            )
            self.assertTrue(r2["applied"])
            self.assertFalse(r2["changed"])
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), after_r1_text)

            # 3. `--uninstall --apply` removes ONLY `unbloat`, keeping `github` & `customSetting`
            r_un = run_setup(
                client_name,
                apply=True,
                uninstall=True,
                home_dir=self.fake_home,
                cwd=self.fake_cwd,
                env={},
                clock_fn=lambda: 1767000005.0,
            )
            self.assertTrue(r_un["applied"])
            self.assertTrue(r_un["changed"])
            parsed_un = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("unbloat", parsed_un[top_key])
            self.assertIn("github", parsed_un[top_key])
            self.assertTrue(parsed_un["customSetting"])

    def test_setup_codex_toml_preserves_sections_and_comments_idempotent_and_uninstall(self) -> None:
        codex_path, _ = resolve_client_config_path("codex", home_dir=self.fake_home, env={})
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        original_toml = (
            "# User Codex settings\n"
            'model = "gpt-5"\n'
            'approval_policy = "on-request"\n\n'
            "# Keep existing MCP server\n"
            "[mcp_servers.github]\n"
            'command = "npx"\n'
            'args = ["-y", "@modelcontextprotocol/server-github"]\n\n'
            '[projects."/Users/demo/repo"]\n'
            'trust_level = "trusted"\n'
        )
        codex_path.write_text(original_toml, encoding="utf-8")

        # Install run 1
        r1 = run_setup(
            "codex",
            apply=True,
            command_mode="unbloat",
            vault_dir=self.fake_cwd / ".codex_v",
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
            clock_fn=lambda: 1767000100.0,
        )
        self.assertTrue(r1["changed"])
        self.assertTrue(Path(r1["backup_path"]).is_file())
        after_r1 = codex_path.read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.unbloat]", after_r1)
        self.assertIn('command = "unbloat"', after_r1)
        self.assertIn("[mcp_servers.github]", after_r1)
        self.assertIn('[projects."/Users/demo/repo"]', after_r1)
        self.assertIn("# User Codex settings", after_r1)

        # Doctor recognizes newly installed Codex TOML entry
        doc = run_doctor(home_dir=self.fake_home, cwd=self.fake_cwd, env={})
        codex_doc = next(c for c in doc["clients"] if c["client"] == "codex")
        self.assertTrue(codex_doc["mcp_configured"])

        # Install run 2 (idempotent!)
        r2 = run_setup(
            "codex",
            apply=True,
            command_mode="unbloat",
            vault_dir=self.fake_cwd / ".codex_v",
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
        )
        self.assertFalse(r2["changed"])
        self.assertEqual(codex_path.read_text(encoding="utf-8"), after_r1)
        self.assertEqual(after_r1.count("[mcp_servers.unbloat]"), 1)

        # Uninstall removes only `[mcp_servers.unbloat]`
        r_un = run_setup(
            "codex",
            apply=True,
            uninstall=True,
            home_dir=self.fake_home,
            cwd=self.fake_cwd,
            env={},
            clock_fn=lambda: 1767000200.0,
        )
        self.assertTrue(r_un["changed"])
        after_un = codex_path.read_text(encoding="utf-8")
        self.assertNotIn("mcp_servers.unbloat", after_un)
        self.assertIn("[mcp_servers.github]", after_un)
        self.assertIn('[projects."/Users/demo/repo"]', after_un)
        self.assertIn("# User Codex settings", after_un)

    def test_setup_refuses_corrupt_json_without_overwriting_and_supports_generic_and_platforms(self) -> None:
        corrupt_file = self.fake_cwd / "corrupt_mcp.json"
        raw_corrupt = '{"mcpServers": { broken json '
        corrupt_file.write_text(raw_corrupt, encoding="utf-8")

        with self.assertRaises(UnbloatError):
            run_setup(
                "cursor",
                apply=True,
                config_path=corrupt_file,
                home_dir=self.fake_home,
                cwd=self.fake_cwd,
                env={},
            )
        # File must be 100% untouched and no backup written over it
        self.assertEqual(corrupt_file.read_text(encoding="utf-8"), raw_corrupt)

        # Platform-specific claude-desktop paths stay strictly inside fake_home
        p_mac, _ = resolve_client_config_path("claude-desktop", home_dir=self.fake_home, platform_name="darwin")
        self.assertTrue(str(p_mac).endswith(str(Path("Library/Application Support/Claude/claude_desktop_config.json"))))
        p_win, _ = resolve_client_config_path("claude-desktop", home_dir=self.fake_home, platform_name="win32")
        self.assertTrue(str(p_win).endswith(str(Path("AppData/Roaming/Claude/claude_desktop_config.json"))))
        p_lin, _ = resolve_client_config_path("claude-desktop", home_dir=self.fake_home, platform_name="linux")
        self.assertTrue(str(p_lin).endswith(str(Path(".config/Claude/claude_desktop_config.json"))))

        # CLI `unbloat setup --client generic --command unbloat` prints clean JSON snippet
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = main(["setup", "--client", "generic", "--command", "unbloat"])
        self.assertEqual(rc, 0)
        generic_obj = json.loads(out_buf.getvalue())
        self.assertEqual(
            generic_obj,
            {"mcpServers": {"unbloat": {"command": "unbloat", "args": ["mcp"]}}},
        )


if __name__ == "__main__":
    unittest.main()
