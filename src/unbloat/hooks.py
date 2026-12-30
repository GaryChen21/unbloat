"""Zero-touch agent hooks (`unbloat hook`).

Provides Claude Code-compatible `PreToolUse` (auto-wrap bulky read-only/test/build
Bash commands with `unbloat run --`) and `PostToolUse` (auto-fold bulky MCP tool
outputs via `updatedMCPToolOutput`) handlers, plus ready-to-paste config snippets.
"""

from __future__ import annotations

import json
import math
import re
import shlex
from typing import Any

from .errors import UnbloatError
from .tokenizer import count_tokens
from .vault import MAX_FOLD_BYTES, UnbloatVault

DEFAULT_HOOK_THRESHOLD_TOKENS = 400
MAX_HOOK_STDIN_BYTES = 16 * 1024 * 1024
_MAX_HOOK_TIMEOUT_SECONDS = 86_400
_SAFE_RUNNER_RE = re.compile(r"^[A-Za-z0-9_./:\\ -]+$")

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

# Anything the shell would interpret must stop the wrap: `unbloat run -- <cmd>` puts the
# runner in front of the pipeline, so `git diff > fix.patch` would redirect the DIGEST
# into fix.patch, and `git log | wc -l` would count digest lines instead of commits.
# Wrapping is an optimisation; when in doubt, leave the user's command untouched.
_UNSAFE_WRAP_RE = re.compile(r"[\x00-\x1f\x7f]|<<|>>|[|><&;`]|\$\(|\$\{")


def _is_safe_runner(runner: Any) -> bool:
    if not isinstance(runner, str):
        return False
    s = runner.strip()
    if not s or len(s) > 256:
        return False
    if _UNSAFE_WRAP_RE.search(s) or not _SAFE_RUNNER_RE.match(s):
        return False
    return True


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


_STREAMING_OR_INTERACTIVE_FLAGS = frozenset({
    "-f", "--follow", "--watch", "--watchall", "--watch-all", "--looponfail", "--pdb", "--trace",
})
# `unbloat run` stops a command after this many seconds unless told otherwise.
_RUN_DEFAULT_TIMEOUT_SECONDS = 300


def _is_streaming_or_interactive(tokens: list[str]) -> bool:
    """True when the command waits for changes or input instead of ending by itself."""
    program = tokens[0] if tokens else ""
    for tok in tokens[1:]:
        flag, _, value = tok.partition("=")
        if flag in _STREAMING_OR_INTERACTIVE_FLAGS and value not in ("false", "0"):
            return True
        # `-w` means watch for tsc, vitest, ruff and most npm scripts, but ignore-whitespace for
        # git and max-workers for jest.
        if tok == "-w" and program not in ("git", "jest"):
            return True
        # Combined short flags: `docker logs -ft app`.
        if program in ("docker", "kubectl") and re.fullmatch(r"-[a-z]*f[a-z]*", tok):
            return True
    return False


def _host_timeout_seconds(tool_input: dict[str, Any]) -> int:
    """The agent's own limit for this call in seconds (hosts send milliseconds), or 0."""
    for key in ("timeout", "timeout_ms"):
        value = tool_input.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        ):
            return min(_MAX_HOOK_TIMEOUT_SECONDS, math.ceil(value / 1000))
    return 0


def handle_pre_tool_bash(
    payload: dict[str, Any],
    runner: str = "unbloat",
) -> dict[str, Any] | None:
    """Optionally wrap bulky non-interactive Bash commands with `unbloat run --`.

    Returns a Claude Code `PreToolUse` JSON dict, or `None` to leave untouched.
    """
    if not isinstance(payload, dict) or not _is_safe_runner(runner):
        return None
    runner = runner.strip()
    raw_tool_name = payload.get("tool_name")
    if not isinstance(raw_tool_name, str) or raw_tool_name not in ("Bash", "bash", "run_command", "shell"):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    raw_cmd = tool_input.get("command")
    if not isinstance(raw_cmd, str):
        return None
    cmd = raw_cmd.strip()
    if not cmd or len(cmd) > 16_384 or cmd.startswith("(") or _UNSAFE_WRAP_RE.search(cmd):
        return None
    if cmd.startswith(f"{runner} ") or "unbloat run" in cmd or "unbloat fold" in cmd or "unbloat_run.py" in cmd:
        return None

    low = cmd.lower()
    if not any(low == p or low.startswith(p + " ") for p in BULKY_COMMAND_PREFIXES):
        return None

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    lower_tokens = [t.lower() for t in tokens]
    if _is_streaming_or_interactive(lower_tokens):
        return None
    if tool_input.get("run_in_background") is True:
        # The agent polls a background command while it runs; a wrapped one prints only at the end.
        return None
    if lower_tokens and lower_tokens[0] == "vitest":
        rest = set(lower_tokens[1:])
        if "run" not in rest and "--run" not in rest:
            return None

    updated = dict(tool_input)
    limit = _host_timeout_seconds(tool_input)
    # Never stop a command earlier than the agent asked for.
    timeout_flag = f"--timeout {limit} " if limit > _RUN_DEFAULT_TIMEOUT_SECONDS else ""
    updated["command"] = f"{runner} run {timeout_flag}-- {cmd}"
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
    if not isinstance(payload, dict):
        return None
    raw_tool_name = payload.get("tool_name")
    if not isinstance(raw_tool_name, str):
        return None
    tool_name = raw_tool_name.strip()
    if not tool_name or _is_unbloat_tool(tool_name):
        return None

    try:
        if isinstance(threshold_tokens, bool):
            eff_threshold = DEFAULT_HOOK_THRESHOLD_TOKENS
        else:
            eff_threshold = max(60, int(threshold_tokens))
    except (TypeError, ValueError, OverflowError):
        eff_threshold = DEFAULT_HOOK_THRESHOLD_TOKENS

    text = _extract_response_text(payload.get("tool_response"))
    if not text or len(text.encode("utf-8", errors="replace")) > MAX_FOLD_BYTES:
        return None
    # Already folded — either a bare digest, or the `[exit=N]` header `unbloat run` prints
    # in front of it. Re-folding produced `[exit=0]\n[UNBLOAT:...]` digests-of-digests.
    head = text.lstrip()[:200]
    if head.startswith("[UNBLOAT:") or re.match(r"^\[exit=-?\d+\]\s*\[UNBLOAT:", head) or "\n[UNBLOAT:" in head:
        return None

    try:
        vault.mark_api_activity()
        if count_tokens(text) < eff_threshold:
            return None
        res = vault.fold(content=text, label=f"hook:{tool_name[:120]}")
    except Exception:
        # Above the 8 MiB fold ceiling (or a vault error) the hook must pass the payload
        # through untouched; the old path exited 1 with a traceback and emitted no JSON.
        return None
    if not res.folded:
        return None

    if tool_name.startswith("mcp__"):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedMCPToolOutput": res.rendered,
            }
        }

    # Built-in tools (Bash/Read/...) cannot have their output replaced by a hook, so the
    # original text is still in the transcript: claiming a token saving here would be a lie.
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                f"[Unbloat] Archived `{tool_name}` output in slot `{res.slot_id}` "
                f"({res.raw_tokens} tok; digest would be {res.emitted_tokens} tok). "
                f"Nothing was replaced for this tool - to actually save tokens next time, "
                f"fold at ingress with `unbloat run -- <cmd>` or `unbloat_fold(path=...)`."
            ),
        }
    }


def render_hook_snippet(client: str = "claude-code", runner: str = "unbloat") -> str:
    """Return a ready-to-paste JSON configuration snippet for the requested client."""
    if not _is_safe_runner(runner):
        raise UnbloatError("Unsafe `--runner` value; shell metacharacters and control characters are not allowed.")
    runner = runner.strip()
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
