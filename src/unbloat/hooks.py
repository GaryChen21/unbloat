"""Zero-touch agent hooks (`unbloat hook`).

Provides Claude Code-compatible `PreToolUse` (auto-wrap bulky read-only/test/build
Bash commands with `unbloat run --`) and `PostToolUse` (auto-fold bulky MCP tool
outputs via `updatedMCPToolOutput`) handlers, plus ready-to-paste config snippets.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .tokenizer import count_tokens
from .vault import UnbloatVault

DEFAULT_HOOK_THRESHOLD_TOKENS = 400

# Commands whose stdout/stderr is routinely bulky and non-interactive.
BULKY_COMMAND_PREFIXES = (
    "pytest",
    "python -m pytest",
    "python -m unittest",
    "npm test",
    "npm run test",
    "npm run build",
    "npm run lint",
    "pnpm test",
    "pnpm run build",
    "yarn test",
    "yarn build",
    "cargo test",
    "cargo build",
    "cargo clippy",
    "go test",
    "jest",
    "vitest",
    "tsc",
    "eslint",
    "ruff",
    "mypy",
    "flake8",
    "git diff",
    "git log",
    "docker logs",
    "kubectl logs",
    "pip list",
    "mvn test",
    "gradle test",
)

_UNSAFE_WRAP_RE = re.compile(r"[\r\n]|<<|>>|^\s*cd\b")


def _extract_response_text(resp: Any) -> str:
    if isinstance(resp, str):
        return resp
    if isinstance(resp, list):
        parts: list[str] = []
        for item in resp:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if isinstance(resp, dict):
        if "content" in resp:
            return _extract_response_text(resp["content"])
        if "text" in resp and isinstance(resp["text"], str):
            return resp["text"]
        pieces = []
        for key in ("stdout", "stderr", "output"):
            val = resp.get(key)
            if isinstance(val, str) and val:
                pieces.append(val)
        if pieces:
            return "\n".join(pieces)
        try:
            return json.dumps(resp, ensure_ascii=False, indent=2)
        except Exception:
            return ""
    return ""


def _is_unbloat_tool(tool_name: str) -> bool:
    low = tool_name.lower()
    return (
        low.startswith("unbloat_")
        or low.startswith("mcp__unbloat__")
        or low.endswith("unbloat_unfold")
        or low.endswith("unbloat_search")
    )


def handle_pre_tool_bash(
    payload: dict[str, Any],
    runner: str = "unbloat",
) -> dict[str, Any] | None:
    """Optionally wrap bulky non-interactive Bash commands with `unbloat run --`.

    Returns a Claude Code `PreToolUse` JSON dict, or `None` to leave untouched.
    """
    tool_name = str(payload.get("tool_name", ""))
    if tool_name not in ("Bash", "bash", "run_command", "shell"):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cmd = str(tool_input.get("command") or "").strip()
    if not cmd or _UNSAFE_WRAP_RE.search(cmd):
        return None
    if cmd.startswith(f"{runner} ") or "unbloat run" in cmd or "unbloat fold" in cmd or "unbloat_run.py" in cmd:
        return None

    low = cmd.lower()
    if not any(low == p or low.startswith(p + " ") for p in BULKY_COMMAND_PREFIXES):
        return None

    updated = dict(tool_input)
    updated["command"] = f"{runner} run -- {cmd}"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": updated,
        }
    }


def handle_post_tool(
    payload: dict[str, Any],
    vault: UnbloatVault,
    threshold_tokens: int = DEFAULT_HOOK_THRESHOLD_TOKENS,
) -> dict[str, Any] | None:
    """Fold bulky `PostToolUse` tool responses losslessly into the vault.

    For MCP tools (`mcp__*`), emits `updatedMCPToolOutput` to replace the bulky
    payload before it enters context. For built-in tools where hosts do not allow
    output replacement, stores the slot and emits a concise `additionalContext` tip.
    Returns `None` when the payload should pass through untouched.
    """
    tool_name = str(payload.get("tool_name", ""))
    if not tool_name or _is_unbloat_tool(tool_name):
        return None

    text = _extract_response_text(payload.get("tool_response"))
    if not text or text.lstrip().startswith("[UNBLOAT:"):
        return None

    if count_tokens(text) < max(60, int(threshold_tokens)):
        return None

    res = vault.fold(content=text, label=f"hook:{tool_name}")
    if not res.folded:
        return None

    if tool_name.startswith("mcp__"):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedMCPToolOutput": res.rendered,
            }
        }

    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                f"[Unbloat] Archived full `{tool_name}` output in slot `{res.slot_id}` "
                f"({res.raw_tokens} -> {res.emitted_tokens} tok digest). "
                f"Next time, fold at ingress via `unbloat run -- <cmd>` or `unbloat_fold(path=...)`."
            ),
        }
    }


def render_hook_snippet(client: str = "claude-code", runner: str = "unbloat") -> str:
    """Return a ready-to-paste JSON configuration snippet for the requested client."""
    if client == "claude-code":
        cfg = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"{runner} hook pre-tool",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "mcp__.*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"{runner} hook post-tool --threshold {DEFAULT_HOOK_THRESHOLD_TOKENS}",
                            }
                        ],
                    }
                ],
            }
        }
        return json.dumps(cfg, indent=2)

    if client == "mcp-proxy":
        cfg = {
            "mcpServers": {
                "github": {
                    "command": runner,
                    "args": [
                        "proxy",
                        "--label",
                        "github",
                        "--threshold",
                        str(DEFAULT_HOOK_THRESHOLD_TOKENS),
                        "--",
                        "npx",
                        "-y",
                        "@modelcontextprotocol/server-github",
                    ],
                }
            }
        }
        return json.dumps(cfg, indent=2)

    raise ValueError(f"Unsupported client '{client}'. Choose 'claude-code' or 'mcp-proxy'.")
