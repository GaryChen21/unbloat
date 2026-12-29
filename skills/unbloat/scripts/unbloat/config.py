"""Zero-dependency `.unbloat.toml` configuration discovery, TOML parsing, and domain presets."""

from __future__ import annotations

import os
import re
import stat
import sys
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

MAX_CONFIG_BYTES = 64 * 1024  # 64 KiB hard cap before reading .unbloat.toml into memory
MIN_FOLD_TOKENS_RANGE = (50, 50_000)
BUDGET_TOKENS_RANGE = (100, 50_000)
MAX_VAULT_BYTES_RANGE = (0, 1024 * 1024 * 1024)  # 0..1 GiB

_LOCAL_HOST_NAMES = {"localhost", "127.0.0.1", "::1", "0--1.ipv6-literal.net", "."}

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
            code = int(hex_part, 16)
            if 0xD800 <= code <= 0xDFFF:
                raise InvalidConfigError(f"{source}:{lineno}: unicode surrogate not allowed in \\u escape")
            out.append(chr(code))
            i += 5
        elif esc == "U":
            hex_part = raw[i + 1 : i + 9]
            if len(hex_part) != 8 or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
                raise InvalidConfigError(f"{source}:{lineno}: invalid \\U escape in string")
            code = int(hex_part, 16)
            if code > 0x10FFFF or (0xD800 <= code <= 0xDFFF):
                raise InvalidConfigError(f"{source}:{lineno}: invalid unicode scalar in \\U escape")
            out.append(chr(code))
            i += 9
        else:
            raise InvalidConfigError(f"{source}:{lineno}: unsupported escape '\\{esc}' in basic string")
    return "".join(out)


def _strip_inline_comment(line: str, source: str, lineno: int) -> str:
    if line.endswith("\r"):
        line = line[:-1]
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        code = ord(ch)
        if (code < 0x20 and ch != "\t") or code == 0x7F:
            raise InvalidConfigError(f"{source}:{lineno}: invalid control character U+{code:04X}")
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
    # Tokenize comma-separated elements inside `[...]` respecting quotes and tracking line numbers.
    idx = 0
    n = len(body)
    cur_line = lineno
    while idx < n and body[idx].isspace():
        if body[idx] == "\n":
            cur_line += 1
        idx += 1
    if idx >= n or body[idx] != "[":
        raise InvalidConfigError(f"{source}:{cur_line}: malformed array")

    end_idx = n - 1
    while end_idx > idx and body[end_idx].isspace():
        end_idx -= 1
    if end_idx <= idx and (end_idx != idx or body[end_idx] != "]"):
        if body[end_idx] != "]":
            raise InvalidConfigError(f"{source}:{cur_line}: malformed array")

    if body[end_idx] != "]":
        trailing_line = lineno + body.count("\n")
        raise InvalidConfigError(f"{source}:{trailing_line}: unexpected trailing tokens after array")

    content = body[idx + 1 : end_idx]
    if not content.strip():
        return []

    items: list[Any] = []
    cur: list[str] = []
    elem_line: int | None = None
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in content:
        if ch == "\n":
            cur_line += 1
        if in_quote == '"':
            if elem_line is None:
                elem_line = cur_line
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = None
        elif in_quote == "'":
            if elem_line is None:
                elem_line = cur_line
            cur.append(ch)
            if ch == "'":
                in_quote = None
        else:
            if ch in ('"', "'"):
                if elem_line is None:
                    elem_line = cur_line
                in_quote = ch
                cur.append(ch)
            elif ch == "[":
                if elem_line is None:
                    elem_line = cur_line
                depth += 1
                cur.append(ch)
            elif ch == "]":
                depth -= 1
                if depth < 0:
                    raise InvalidConfigError(f"{source}:{cur_line}: unmatched ']' in array")
                cur.append(ch)
            elif ch == "," and depth == 0:
                piece = "".join(cur).strip()
                if not piece:
                    raise InvalidConfigError(f"{source}:{cur_line}: empty element in array")
                use_line = elem_line if elem_line is not None else cur_line
                items.append(
                    _parse_array("".join(cur), source, use_line)
                    if piece.startswith("[")
                    else _parse_scalar(piece, source, use_line)
                )
                cur = []
                elem_line = None
            else:
                if not ch.isspace() and elem_line is None:
                    elem_line = cur_line
                cur.append(ch)
    if in_quote is not None or depth != 0:
        raise InvalidConfigError(f"{source}:{cur_line}: unclosed quote or bracket in array")
    tail = "".join(cur).strip()
    if tail:
        use_line = elem_line if elem_line is not None else cur_line
        items.append(
            _parse_array("".join(cur), source, use_line)
            if tail.startswith("[")
            else _parse_scalar(tail, source, use_line)
        )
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
            last_sub_lineno = lineno
            while balance > 0:
                if idx >= n:
                    raise InvalidConfigError(f"{source}:{lineno}: unclosed multi-line array for {key!r}")
                sub_lineno = idx + 1
                last_sub_lineno = sub_lineno
                sub_clean = _strip_inline_comment(raw_lines[idx], source, sub_lineno).strip()
                idx += 1
                parts.append(sub_clean)
                if sub_clean:
                    balance += _bracket_balance(sub_clean)
            if balance < 0:
                raise InvalidConfigError(f"{source}:{last_sub_lineno}: extra closing ']' in array for {key!r}")
            current[key] = _parse_array("\n".join(parts), source, lineno)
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

    def _opt_int(name: str, min_val: int, max_val: int) -> int | None:
        val = merged_raw.get(name)
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, int) or not (min_val <= val <= max_val):
            raise InvalidConfigError(
                f"{src}: '{name}' must be an integer between {min_val} and {max_val}"
            )
        return val

    min_fold = _opt_int("min_fold_tokens", *MIN_FOLD_TOKENS_RANGE)
    budget = _opt_int("budget_tokens", *BUDGET_TOKENS_RANGE)
    max_vault = _opt_int("max_vault_bytes", *MAX_VAULT_BYTES_RANGE)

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


def _canonical_windows_path(path: Path) -> Path:
    text = str(path)
    if text.startswith(("\\\\?\\", "\\\\.\\")):
        rest = text[4:]
        if rest[:4].upper() == "UNC\\":
            text = "\\\\" + rest[4:]
        elif rest[1:3] == ":\\":
            text = rest
    share = re.match(r"^\\\\([^\\]+)\\([A-Za-z])\$(?:\\|$)(.*)", text, re.DOTALL)
    if share and share.group(1).lower() in _LOCAL_HOST_NAMES | {os.environ.get("COMPUTERNAME", "").lower()}:
        text = f"{share.group(2)}:\\{share.group(3)}"
    return Path(text)


def _resolve_real_path(path: Path) -> Path:
    if sys.platform != "win32":
        return Path(os.path.realpath(path))
    return _canonical_windows_path(
        Path(os.path.realpath(_canonical_windows_path(Path(os.path.realpath(path)))))
    )


def _is_inside(target: Path, directory: Path) -> bool:
    if target == directory or target.is_relative_to(directory):
        return True
    try:
        wanted = os.stat(directory)
    except OSError:
        return False
    if not wanted.st_ino:
        return False
    for candidate in (target, *target.parents):
        try:
            st = os.stat(candidate)
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) == (wanted.st_dev, wanted.st_ino):
            return True
    return False


def _validate_config_security(candidate: Path, boundary_root: Path | None = None) -> Path:
    """Reject config symlinks escaping the project/repo boundary or entering sensitive credential dirs."""
    real_target = _resolve_real_path(candidate)
    try:
        home = _resolve_real_path(Path.home())
        for name in (".ssh", ".aws", ".gnupg"):
            sensitive = _resolve_real_path(home / name)
            if _is_inside(real_target, sensitive):
                raise InvalidConfigError(
                    f"{candidate}: refusing to read config from sensitive directory '~/{name}'"
                )
    except InvalidConfigError:
        raise
    except OSError:
        pass

    if boundary_root is not None:
        real_boundary = _resolve_real_path(boundary_root)
        if not _is_inside(real_target, real_boundary):
            raise InvalidConfigError(
                f"{candidate}: refusing symlinked config pointing outside project boundary '{boundary_root}'"
            )
    return real_target


def _find_git_boundary(start: Path) -> Path | None:
    from .vault import _is_system_or_install_dir

    cur = start
    for _ in range(25):
        if _is_system_or_install_dir(cur):
            break
        if (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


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
        _validate_config_security(explicit, boundary_root=None)
        return explicit.resolve()

    env_cfg = os.environ.get("UNBLOAT_CONFIG", "").strip()
    if env_cfg:
        env_path = Path(env_cfg).expanduser()
        if not env_path.is_file():
            raise InvalidConfigError(f"UNBLOAT_CONFIG file not found: {env_cfg}")
        _validate_config_security(env_path, boundary_root=None)
        return env_path.resolve()

    try:
        cur = (
            Path(os.path.abspath(Path(start_dir).expanduser()))
            if start_dir is not None
            else Path(os.path.abspath(Path.cwd()))
        )
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent

    git_root = _find_git_boundary(cur)

    for _ in range(25):
        if _is_system_or_install_dir(cur):
            break
        for candidate_name in (".unbloat.toml", "unbloat.toml"):
            cand = cur / candidate_name
            if cand.is_symlink() and not cand.is_file():
                raise InvalidConfigError(f"{cand}: broken symlink for project config")
            if cand.is_file():
                boundary = git_root if git_root is not None else cur
                _validate_config_security(cand, boundary_root=boundary)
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
        st = found.stat()
        if not stat.S_ISREG(st.st_mode):
            raise InvalidConfigError(f"{found}: config path is not a regular file")
        if st.st_size > MAX_CONFIG_BYTES:
            raise InvalidConfigError(
                f"{found}: config file size ({st.st_size} bytes) exceeds {MAX_CONFIG_BYTES} byte limit"
            )
        with found.open("rb") as fh:
            raw_bytes = fh.read(MAX_CONFIG_BYTES + 1)
        if len(raw_bytes) > MAX_CONFIG_BYTES:
            raise InvalidConfigError(
                f"{found}: config file exceeds {MAX_CONFIG_BYTES} byte limit"
            )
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
