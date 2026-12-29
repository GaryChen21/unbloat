"""Zero-dependency `.unbloat.toml` configuration discovery, TOML parsing, and domain presets."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import InvalidConfigError

try:
    import tomllib as _tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - exercised explicitly via parse_toml_fallback
    _tomllib = None  # type: ignore[assignment]


BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "default": {
        "redact_secrets": None,
        "preserve_fields": [],
        "preserve_patterns": [],
    },
    "web3": {
        "redact_secrets": None,
        "preserve_fields": [
            "txHash",
            "transactionHash",
            "hash",
            "blockNumber",
            "blockHash",
            "contractAddress",
            "from",
            "to",
            "revertReason",
            "error",
        ],
        "preserve_patterns": [
            r"0x[0-9a-fA-F]{64}",
            r"0x[0-9a-fA-F]{40}",
        ],
    },
    "k8s": {
        "redact_secrets": None,
        "preserve_fields": [
            "pod",
            "namespace",
            "container",
            "reason",
            "exitCode",
            "nodeName",
            "trace_id",
            "request_id",
        ],
        "preserve_patterns": [
            r"CrashLoopBackOff|OOMKilled|ImagePullBackOff|ErrImagePull",
        ],
    },
    "security": {
        "redact_secrets": True,
        "preserve_fields": [
            "cve",
            "severity",
            "rule_id",
            "file",
            "line",
        ],
        "preserve_patterns": [
            r"CVE-\d{4}-\d{4,7}",
        ],
    },
}

PRESET_ALIASES: dict[str, str] = {
    "default": "default",
    "web3": "web3",
    "onchain": "web3",
    "k8s": "k8s",
    "security": "security",
}

_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "preset",
        "redact_secrets",
        "min_fold_tokens",
        "budget_tokens",
        "max_vault_bytes",
        "preserve_fields",
        "preserve_patterns",
    }
)

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9](?:_?\d)*)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d(?:_?\d)*\.\d(?:_?\d)*(?:[eE][+-]?\d+)?|\d(?:_?\d)*[eE][+-]?\d+)$")
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class UnbloatConfig:
    """Validated project configuration loaded from `.unbloat.toml` or constructed in code."""

    preset: str | None = None
    redact_secrets: bool | None = None
    min_fold_tokens: int | None = None
    budget_tokens: int | None = None
    max_vault_bytes: int | None = None
    preserve_fields: tuple[str, ...] = field(default_factory=tuple)
    preserve_patterns: tuple[str, ...] = field(default_factory=tuple)
    source_path: Path | None = None


def _dedup_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = item.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# Zero-dependency TOML subset parser (Python 3.10 fallback, directly testable)
# ---------------------------------------------------------------------------


def _unescape_basic_string(raw: str, source: str, lineno: int) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    escapes = {
        '"': '"',
        "\\": "\\",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise InvalidConfigError(f"{source}:{lineno}: trailing backslash in string")
        esc = raw[i]
        if esc in escapes:
            out.append(escapes[esc])
            i += 1
        elif esc == "u":
            hex_part = raw[i + 1 : i + 5]
            if len(hex_part) != 4 or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
                raise InvalidConfigError(f"{source}:{lineno}: invalid \\u escape in string")
            out.append(chr(int(hex_part, 16)))
            i += 5
        elif esc == "U":
            hex_part = raw[i + 1 : i + 9]
            if len(hex_part) != 8 or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
                raise InvalidConfigError(f"{source}:{lineno}: invalid \\U escape in string")
            out.append(chr(int(hex_part, 16)))
            i += 9
        else:
            raise InvalidConfigError(f"{source}:{lineno}: unsupported escape '\\{esc}' in basic string")
    return "".join(out)


def _strip_inline_comment(line: str, source: str, lineno: int) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = None
        elif in_quote == "'":
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return line[:idx]
    if in_quote is not None:
        raise InvalidConfigError(f"{source}:{lineno}: unterminated string literal")
    return line


def _parse_scalar(token: str, source: str, lineno: int) -> Any:
    tok = token.strip()
    if not tok:
        raise InvalidConfigError(f"{source}:{lineno}: expected a value")
    if tok.startswith('"'):
        if len(tok) < 2 or not tok.endswith('"'):
            raise InvalidConfigError(f"{source}:{lineno}: malformed double-quoted string")
        # Ensure closing quote wasn't escaped and no unescaped inner quotes exist
        inner = tok[1:-1]
        i = 0
        while i < len(inner):
            if inner[i] == "\\":
                i += 2
                continue
            if inner[i] == '"':
                raise InvalidConfigError(f"{source}:{lineno}: unexpected characters after string literal")
            i += 1
        if i > len(inner):
            raise InvalidConfigError(f"{source}:{lineno}: unterminated escape before closing quote")
        return _unescape_basic_string(inner, source, lineno)
    if tok.startswith("'"):
        if len(tok) < 2 or not tok.endswith("'") or "'" in tok[1:-1]:
            raise InvalidConfigError(f"{source}:{lineno}: malformed single-quoted literal string")
        return tok[1:-1]
    if tok == "true":
        return True
    if tok == "false":
        return False
    if _INT_RE.match(tok):
        return int(tok.replace("_", ""))
    if _FLOAT_RE.match(tok):
        return float(tok.replace("_", ""))
    raise InvalidConfigError(f"{source}:{lineno}: unsupported TOML value {tok!r}")


def _parse_array(body: str, source: str, lineno: int) -> list[Any]:
    # Tokenize comma-separated elements inside `[...]` respecting quotes
    inner = body.strip()
    if not inner.startswith("[") or not inner.endswith("]"):
        raise InvalidConfigError(f"{source}:{lineno}: malformed array")
    content = inner[1:-1].strip()
    if not content:
        return []
    items: list[Any] = []
    cur: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in content:
        if in_quote == '"':
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = None
        elif in_quote == "'":
            cur.append(ch)
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
                cur.append(ch)
            elif ch == "[":
                depth += 1
                cur.append(ch)
            elif ch == "]":
                depth -= 1
                if depth < 0:
                    raise InvalidConfigError(f"{source}:{lineno}: unmatched ']' in array")
                cur.append(ch)
            elif ch == "," and depth == 0:
                piece = "".join(cur).strip()
                if not piece:
                    raise InvalidConfigError(f"{source}:{lineno}: empty element in array")
                items.append(_parse_array(piece, source, lineno) if piece.startswith("[") else _parse_scalar(piece, source, lineno))
                cur = []
            else:
                cur.append(ch)
    if in_quote is not None or depth != 0:
        raise InvalidConfigError(f"{source}:{lineno}: unclosed quote or bracket in array")
    tail = "".join(cur).strip()
    if tail:
        items.append(_parse_array(tail, source, lineno) if tail.startswith("[") else _parse_scalar(tail, source, lineno))
    return items


def _bracket_balance(text: str) -> int:
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in text:
        if in_quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = None
        elif in_quote == "'":
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
    return depth


def parse_toml_fallback(text: str, source: str = "<config>") -> dict[str, Any]:
    """Parse the `.unbloat.toml` TOML subset using pure Python 3.10 stdlib."""
    if text.startswith("\ufeff"):
        text = text[1:]
    root: dict[str, Any] = {}
    current = root
    raw_lines = text.splitlines()
    idx = 0
    n = len(raw_lines)

    while idx < n:
        lineno = idx + 1
        cleaned = _strip_inline_comment(raw_lines[idx], source, lineno).strip()
        idx += 1
        if not cleaned:
            continue

        if cleaned.startswith("["):
            if cleaned.startswith("[[") or not cleaned.endswith("]"):
                raise InvalidConfigError(f"{source}:{lineno}: unsupported table header {cleaned!r}")
            sec_path = [p.strip() for p in cleaned[1:-1].split(".")]
            if not sec_path or any(not _KEY_RE.match(p) for p in sec_path):
                raise InvalidConfigError(f"{source}:{lineno}: invalid section name {cleaned!r}")
            target = root
            for part in sec_path:
                existing = target.get(part)
                if existing is None:
                    new_tbl: dict[str, Any] = {}
                    target[part] = new_tbl
                    target = new_tbl
                elif isinstance(existing, dict):
                    target = existing
                else:
                    raise InvalidConfigError(f"{source}:{lineno}: key {part!r} conflicts with section")
            current = target
            continue

        if "=" not in cleaned:
            raise InvalidConfigError(f"{source}:{lineno}: expected 'key = value'")
        key_raw, val_raw = cleaned.split("=", 1)
        key = key_raw.strip()
        if not _KEY_RE.match(key):
            raise InvalidConfigError(f"{source}:{lineno}: invalid key {key!r}")
        if key in current:
            raise InvalidConfigError(f"{source}:{lineno}: duplicate key {key!r}")

        val_txt = val_raw.strip()
        if val_txt.startswith("["):
            parts = [val_txt]
            balance = _bracket_balance(val_txt)
            while balance > 0:
                if idx >= n:
                    raise InvalidConfigError(f"{source}:{lineno}: unclosed multi-line array for {key!r}")
                sub_lineno = idx + 1
                sub_clean = _strip_inline_comment(raw_lines[idx], source, sub_lineno).strip()
                idx += 1
                if sub_clean:
                    parts.append(sub_clean)
                    balance += _bracket_balance(sub_clean)
            if balance < 0:
                raise InvalidConfigError(f"{source}:{lineno}: extra closing ']' in array for {key!r}")
            current[key] = _parse_array(" ".join(parts), source, lineno)
        else:
            current[key] = _parse_scalar(val_txt, source, lineno)

    return root


def parse_toml(text: str, source: str = "<config>") -> dict[str, Any]:
    """Parse TOML via `tomllib` on Python 3.11+, falling back to `parse_toml_fallback` on 3.10."""
    if _tomllib is not None:
        cleaned = text[1:] if text.startswith("\ufeff") else text
        try:
            data = _tomllib.loads(cleaned)
        except Exception as exc:
            raise InvalidConfigError(f"{source}: {exc}") from exc
        if not isinstance(data, dict):
            raise InvalidConfigError(f"{source}: expected a TOML table")
        return data
    return parse_toml_fallback(text, source=source)


# ---------------------------------------------------------------------------
# Validation, Preset Merging, Discovery & Starter Template
# ---------------------------------------------------------------------------


def build_config_from_dict(data: dict[str, Any], source_path: Path | None = None) -> UnbloatConfig:
    """Validate a parsed TOML dict, resolve built-in presets, and enforce ReDoS/input caps."""
    from .vault import UnbloatVault

    src = str(source_path) if source_path is not None else "<config>"
    merged_raw: dict[str, Any] = {}
    for k, v in data.items():
        if k == "unbloat":
            if not isinstance(v, dict):
                raise InvalidConfigError(f"{src}: [unbloat] must be a table")
            continue
        if k not in _ALLOWED_CONFIG_KEYS:
            raise InvalidConfigError(
                f"{src}: unknown config key {k!r} (allowed: {', '.join(sorted(_ALLOWED_CONFIG_KEYS))})"
            )
        merged_raw[k] = v

    sub_tbl = data.get("unbloat")
    if isinstance(sub_tbl, dict):
        for k, v in sub_tbl.items():
            if k not in _ALLOWED_CONFIG_KEYS:
                raise InvalidConfigError(
                    f"{src}: unknown [unbloat] key {k!r} (allowed: {', '.join(sorted(_ALLOWED_CONFIG_KEYS))})"
                )
            merged_raw[k] = v

    preset_raw = merged_raw.get("preset")
    preset_canon: str | None = None
    preset_def: dict[str, Any] = {}
    if preset_raw is not None:
        if not isinstance(preset_raw, str) or not preset_raw.strip():
            raise InvalidConfigError(f"{src}: 'preset' must be a non-empty string")
        key = preset_raw.strip().lower()
        if key not in PRESET_ALIASES:
            raise InvalidConfigError(
                f"{src}: unknown preset {preset_raw!r} (choose from: default, web3, onchain, k8s, security)"
            )
        preset_canon = PRESET_ALIASES[key]
        preset_def = BUILTIN_PRESETS[preset_canon]

    redact = merged_raw.get("redact_secrets")
    if redact is not None and not isinstance(redact, bool):
        raise InvalidConfigError(f"{src}: 'redact_secrets' must be a boolean")
    if redact is None and preset_def.get("redact_secrets") is not None:
        redact = bool(preset_def["redact_secrets"])

    def _opt_int(name: str, min_val: int) -> int | None:
        val = merged_raw.get(name)
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
            raise InvalidConfigError(f"{src}: '{name}' must be an integer >= {min_val}")
        return val

    min_fold = _opt_int("min_fold_tokens", 1)
    budget = _opt_int("budget_tokens", 1)
    max_vault = _opt_int("max_vault_bytes", 0)

    def _str_list(name: str) -> list[str]:
        val = merged_raw.get(name)
        if val is None:
            return []
        if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
            raise InvalidConfigError(f"{src}: '{name}' must be an array of strings")
        return list(val)

    user_fields = _str_list("preserve_fields")
    user_patterns = _str_list("preserve_patterns")

    combined_fields = _dedup_strings([*preset_def.get("preserve_fields", []), *user_fields])
    combined_patterns = _dedup_strings([*preset_def.get("preserve_patterns", []), *user_patterns])

    try:
        if combined_fields:
            combined_fields = UnbloatVault._validate_preserve_fields(combined_fields)
        if combined_patterns:
            UnbloatVault._validate_preserve_patterns(combined_patterns)
    except Exception as exc:
        raise InvalidConfigError(f"{src}: {exc}") from exc

    return UnbloatConfig(
        preset=preset_canon,
        redact_secrets=redact,
        min_fold_tokens=min_fold,
        budget_tokens=budget,
        max_vault_bytes=max_vault,
        preserve_fields=tuple(combined_fields),
        preserve_patterns=tuple(combined_patterns),
        source_path=source_path,
    )


def discover_config_path(
    start_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> Path | None:
    """Locate `.unbloat.toml` / `unbloat.toml` via explicit arg, `UNBLOAT_CONFIG`, or upward walk."""
    from .vault import _is_system_or_install_dir

    if config_path is not None and str(config_path).strip():
        explicit = Path(config_path).expanduser()
        if not explicit.is_file():
            raise InvalidConfigError(f"Config file not found: {config_path}")
        return explicit.resolve()

    env_cfg = os.environ.get("UNBLOAT_CONFIG", "").strip()
    if env_cfg:
        env_path = Path(env_cfg).expanduser()
        if not env_path.is_file():
            raise InvalidConfigError(f"UNBLOAT_CONFIG file not found: {env_cfg}")
        return env_path.resolve()

    try:
        cur = Path(start_dir).expanduser().resolve() if start_dir is not None else Path.cwd().resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent

    for _ in range(25):
        if _is_system_or_install_dir(cur):
            break
        for candidate_name in (".unbloat.toml", "unbloat.toml"):
            cand = cur / candidate_name
            if cand.is_file():
                return cand
        if (cur / ".git").exists():
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def load_config(
    start_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> UnbloatConfig | None:
    """Discover and load `.unbloat.toml`, returning `None` if no config file is active."""
    found = discover_config_path(start_dir=start_dir, config_path=config_path)
    if found is None:
        return None
    try:
        raw_bytes = found.read_bytes()
        if len(raw_bytes) > 256 * 1024:
            raise InvalidConfigError(f"{found}: config file exceeds 256 KiB ceiling")
        text = raw_bytes.decode("utf-8")
    except InvalidConfigError:
        raise
    except UnicodeDecodeError as exc:
        raise InvalidConfigError(f"{found}: config file is not valid UTF-8 ({exc})") from exc
    except OSError as exc:
        raise InvalidConfigError(f"{found}: unable to read config file ({exc})") from exc

    parsed = parse_toml(text, source=str(found))
    return build_config_from_dict(parsed, source_path=found)


def render_starter_config(preset: str = "default") -> str:
    """Render a concise, commented `.unbloat.toml` starter file for `unbloat init`."""
    key = preset.strip().lower()
    if key not in PRESET_ALIASES:
        raise InvalidConfigError(
            f"Unknown preset {preset!r} (choose from: default, web3, onchain, k8s, security)"
        )
    canon = PRESET_ALIASES[key]
    pdef = BUILTIN_PRESETS[canon]
    redact_line = "redact_secrets = true" if pdef.get("redact_secrets") else "# redact_secrets = false"

    lines = [
        "# Unbloat project configuration (.unbloat.toml)",
        "# Docs: https://github.com/GaryChen21/unbloat",
        "",
        "[unbloat]",
        f'preset = "{canon}"  # built-in: "default" | "web3" ("onchain") | "k8s" | "security"',
        redact_line,
        "# min_fold_tokens = 140",
        "# budget_tokens = 800",
        "# max_vault_bytes = 52428800",
        "",
        "# Extra field names (JSON/JSONL keys or log key=value) kept verbatim with [L...] anchors:",
        "preserve_fields = [",
        '#   "request_id",',
        "]",
        "",
        "# Extra regex patterns (use single-quoted TOML literal strings) kept verbatim with [L...]:",
        "preserve_patterns = [",
        "#   'req_[0-9a-zA-Z]{16,}',",
        "]",
        "",
    ]
    return "\n".join(lines)
