"""Zero-dependency environment diagnostics (`unbloat doctor`) and MCP client installer (`unbloat setup`)."""

from __future__ import annotations

import json
import os
import platform as _py_platform
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import __version__
from .config import InvalidConfigError, _is_inside, _resolve_real_path, build_config_from_dict, parse_toml
from .errors import UnbloatError
from .tokenizer import tokenizer_backend
from .vault import (
     _PROJECT_MARKERS,
    _is_system_or_install_dir,
    dumps_utf8_safe,
    resolve_vault_dir,
)

try:
    import tomllib as _tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    _tomllib = None  # type: ignore[assignment]


SUPPORTED_SETUP_CLIENTS = (
    "claude-code",
    "cursor",
    "windsurf",
    "codex",
    "antigravity",
    "opencode",
    "claude-desktop",
    "generic",
)

DOCTOR_CLIENTS = (
    "claude-code",
    "cursor",
    "windsurf",
    "codex",
    "antigravity",
    "opencode",
    "claude-desktop",
)

_TOML_MANAGED_MARKER = "# Managed by unbloat setup"
MAX_CLIENT_CONFIG_BYTES = 4 * 1024 * 1024  # 4 MiB ceiling on client config / ledger reads


def _read_bounded_utf8(path: Path, max_bytes: int = MAX_CLIENT_CONFIG_BYTES) -> str:
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise UnbloatError(f"Config path '{path}' is not a regular file.")
    if st.st_size > max_bytes:
        raise UnbloatError(f"Config file '{path}' ({st.st_size} bytes) exceeds {max_bytes} byte safety ceiling.")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise UnbloatError(f"Config file '{path}' exceeds {max_bytes} byte safety ceiling.")
    return raw.decode("utf-8").replace("\r\n", "\n")


def _validate_setup_target_security(target: Path, eff_home: Path) -> None:
    """Block symlink clobbering, credential-directory writes, and OS/program install roots."""
    if target.is_symlink():
        raise UnbloatError(
            f"Refusing to modify symlinked config '{target}'; pass --config-path pointing to the real target file."
        )
    for anc in target.parents:
        if anc.is_symlink():
            break
    real_target = _resolve_real_path(target)
    real_parent = _resolve_real_path(target.parent)
    if _is_system_or_install_dir(real_parent):
        raise UnbloatError(f"Refusing to write client config inside system/install directory '{target.parent}'.")
    for home_root in {eff_home, Path.home()}:
        try:
            real_home = _resolve_real_path(home_root)
            for name in (".ssh", ".aws", ".gnupg"):
                sens = _resolve_real_path(real_home / name)
                if _is_inside(real_target, sens) or _is_inside(real_parent, sens):
                    raise UnbloatError(
                        f"Refusing to access or write client config inside sensitive directory '~/{name}'."
                    )
        except UnbloatError:
            raise
        except OSError:
            continue


# ---------------------------------------------------------------------------
# Environment & Client Path Resolution (100% injectable for isolated tests)
# ---------------------------------------------------------------------------


def _effective_context(
    *,
    home_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> tuple[Path, Path, Mapping[str, str], str, bool]:
    isolated_home = home_dir is not None
    eff_home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    eff_cwd = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if env is not None:
        eff_env: Mapping[str, str] = dict(env)
    elif isolated_home:
        # Never leak host APPDATA/UNBLOAT_CONFIG/UNBLOAT_DIR into isolated home_dir tests.
        eff_env = {}
    else:
        eff_env = os.environ
    eff_plat = platform_name if platform_name is not None else sys.platform
    return eff_home, eff_cwd, eff_env, eff_plat, isolated_home


def resolve_client_config_path(
    client: str,
    *,
    home_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> tuple[Path, Path]:
    """Return `(config_file_path, client_presence_dir)` for a known AI coding client."""
    eff_home, _, eff_env, eff_plat, _ = _effective_context(
        home_dir=home_dir,
        env=env,
        platform_name=platform_name,
    )
    if client == "claude-code":
        return eff_home / ".claude.json", eff_home / ".claude"
    if client == "cursor":
        base = eff_home / ".cursor"
        return base / "mcp.json", base
    if client == "windsurf":
        base = eff_home / ".codeium" / "windsurf"
        return base / "mcp_config.json", base
    if client == "codex":
        base = eff_home / ".codex"
        return base / "config.toml", base
    if client == "antigravity":
        base = eff_home / ".gemini" / "antigravity"
        return base / "mcp_config.json", base
    if client == "opencode":
        base = eff_home / ".config" / "opencode"
        return base / "opencode.json", base
    if client == "claude-desktop":
        if eff_plat == "darwin":
            base = eff_home / "Library" / "Application Support" / "Claude"
        elif eff_plat == "win32":
            appdata_raw = eff_env.get("APPDATA", "").strip()
            appdata = Path(appdata_raw) if appdata_raw else (eff_home / "AppData" / "Roaming")
            base = appdata / "Claude"
        else:
            xdg_raw = eff_env.get("XDG_CONFIG_HOME", "").strip()
            xdg = Path(xdg_raw) if xdg_raw else (eff_home / ".config")
            base = xdg / "Claude"
        return base / "claude_desktop_config.json", base
    raise UnbloatError(
        f"Unknown client {client!r} (choose from: {', '.join(SUPPORTED_SETUP_CLIENTS)})"
    )


def _resolve_vault_dir_isolated(
    vault_dir: str | Path | None,
    *,
    eff_home: Path,
    eff_cwd: Path,
    eff_env: Mapping[str, str],
    eff_plat: str,
    use_host_defaults: bool,
) -> Path:
    if vault_dir is not None and str(vault_dir).strip():
        p = Path(vault_dir).expanduser()
        return (p if p.is_absolute() else (eff_cwd / p)).resolve()
    env_dir = eff_env.get("UNBLOAT_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser()
        return (p if p.is_absolute() else (eff_cwd / p)).resolve()
    if use_host_defaults:
        return resolve_vault_dir(None)

    if not _is_system_or_install_dir(eff_cwd) and os.access(eff_cwd, os.W_OK):
        existing = eff_cwd / ".unbloat"
        if (not existing.exists()) or (existing.is_dir() and os.access(existing, os.W_OK)):
            return existing.resolve()

    if eff_plat == "win32":
        local_raw = eff_env.get("LOCALAPPDATA", "").strip()
        local_app = Path(local_raw) if local_raw else (eff_home / "AppData" / "Local")
        return (local_app / "unbloat").resolve()
    if eff_plat == "darwin":
        return (eff_home / "Library" / "Caches" / "unbloat").resolve()
    xdg_raw = eff_env.get("XDG_CACHE_HOME", "").strip()
    cache_base = Path(xdg_raw) if xdg_raw else (eff_home / ".cache")
    return (cache_base / "unbloat").resolve()


def _check_vault_writable_readonly(v_dir: Path) -> tuple[bool, str | None]:
    """Check whether `v_dir` is usable/writable WITHOUT creating or modifying anything on disk."""
    if v_dir.exists():
        if not v_dir.is_dir():
            return False, f"Vault path '{v_dir}' exists but is not a directory."
        try:
            st = v_dir.stat()
        except OSError as exc:
            return False, f"Cannot stat vault directory '{v_dir}': {exc}"
        if not os.access(v_dir, os.W_OK) or (st.st_mode & stat.S_IWRITE) == 0:
            return False, f"Vault directory '{v_dir}' is not writable."
        ledger_p = v_dir / "ledger.json"
        if ledger_p.exists():
            if not ledger_p.is_file():
                return False, f"Ledger path '{ledger_p}' is not a regular file."
            try:
                lst = ledger_p.stat()
            except OSError as exc:
                return False, f"Cannot stat ledger '{ledger_p}': {exc}"
            if not os.access(ledger_p, os.W_OK) or (lst.st_mode & stat.S_IWRITE) == 0:
                return False, f"Vault ledger '{ledger_p}' is read-only."
        return True, None

    cur = v_dir.parent
    while True:
        if cur.exists():
            if not cur.is_dir():
                return False, f"Ancestor '{cur}' of vault path '{v_dir}' is not a directory."
            try:
                cst = cur.stat()
            except OSError as exc:
                return False, f"Cannot stat parent directory '{cur}': {exc}"
            if not os.access(cur, os.W_OK) or (cst.st_mode & stat.S_IWRITE) == 0:
                return False, f"Parent directory '{cur}' for vault '{v_dir}' is not writable."
            return True, None
        parent = cur.parent
        if parent == cur:
            return False, f"No existing writable ancestor found for vault '{v_dir}'."
        cur = parent


# ---------------------------------------------------------------------------
# TOML Section Helpers for Codex (`~/.codex/config.toml`)
# ---------------------------------------------------------------------------


def _strip_toml_comment_lenient(line: str) -> str:
    s = line[:-1] if line.endswith("\r") else line
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(s):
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
                return s[:idx]
    return s


def _bracket_delta_lenient(line: str) -> int:
    s = _strip_toml_comment_lenient(line)
    in_quote: str | None = None
    escaped = False
    delta = 0
    for ch in s:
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
                delta += 1
            elif ch == "]":
                delta -= 1
    return delta


def _parse_toml_table_header(line: str) -> str | None:
    """Return normalized table path (e.g. `'mcp_servers.unbloat'`) if `line` is a `[table]` header."""
    cleaned = _strip_toml_comment_lenient(line).strip()
    if not cleaned.startswith("[") or not cleaned.endswith("]"):
        return None
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        return "[[" + cleaned[2:-2].strip() + "]]"
    inner = cleaned[1:-1].strip()
    if not inner:
        return None
    # Normalize unquoted segment whitespace (`[ mcp_servers . unbloat ]` -> `mcp_servers.unbloat`)
    parts: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    escaped = False
    for ch in inner:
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
            elif ch == ".":
                parts.append("".join(cur).strip().strip('"').strip("'"))
                cur = []
            else:
                cur.append(ch)
    if in_quote is not None:
        return None
    parts.append("".join(cur).strip().strip('"').strip("'"))
    if any(not p for p in parts):
        return None
    return ".".join(parts)


def _is_unbloat_codex_header(header_name: str | None) -> bool:
    return header_name == "mcp_servers.unbloat" or (
        header_name is not None and header_name.startswith("mcp_servers.unbloat.")
    )


def _codex_toml_has_unbloat(text: str) -> tuple[bool, str | None]:
    """Read-only check whether `[mcp_servers.unbloat]` exists in a Codex `config.toml`."""
    cleaned = text[1:] if text.startswith("\ufeff") else text
    if _tomllib is not None:
        try:
            parsed = _tomllib.loads(cleaned)
        except Exception as exc:
            return False, f"Invalid TOML: {exc}"
        mcp_tbl = parsed.get("mcp_servers")
        return isinstance(mcp_tbl, dict) and isinstance(mcp_tbl.get("unbloat"), dict), None

    arr_depth = 0
    for raw_ln in cleaned.splitlines():
        if arr_depth == 0:
            hdr = _parse_toml_table_header(raw_ln)
            if _is_unbloat_codex_header(hdr):
                return True, None
        arr_depth = max(0, arr_depth + _bracket_delta_lenient(raw_ln))
    return False, None


def _escape_toml_basic_str(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _render_codex_unbloat_section(cmd_bin: str, cmd_args: list[str], env_map: dict[str, str] | None) -> str:
    args_toml = ", ".join(f'"{_escape_toml_basic_str(a)}"' for a in cmd_args)
    lines = [
        _TOML_MANAGED_MARKER,
        "[mcp_servers.unbloat]",
        f'command = "{_escape_toml_basic_str(cmd_bin)}"',
        f"args = [{args_toml}]",
    ]
    if env_map:
        env_pairs = ", ".join(
            f'{k} = "{_escape_toml_basic_str(v)}"' for k, v in sorted(env_map.items())
        )
        lines.append(f"env = {{ {env_pairs} }}")
    return "\n".join(lines)


def _validate_toml_structure_fallback(text: str) -> None:
    """Lightweight structural sanity check on Python 3.10 where `tomllib` is absent."""
    arr_depth = 0
    in_triple: str | None = None
    for lineno, raw_ln in enumerate(text.splitlines(), start=1):
        if in_triple is not None:
            if in_triple in raw_ln:
                in_triple = None
            continue
        for delim in ('"""', "'''"):
            if raw_ln.count(delim) % 2 == 1:
                in_triple = delim
                break
        if in_triple is not None:
            continue
        # Verify balanced single-line quotes outside comments
        in_q: str | None = None
        esc = False
        comment_at = len(raw_ln)
        for idx, ch in enumerate(raw_ln):
            if in_q == '"':
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_q = None
            elif in_q == "'":
                if ch == "'":
                    in_q = None
            else:
                if ch in ('"', "'"):
                    in_q = ch
                elif ch == "#":
                    comment_at = idx
                    break
        if in_q is not None:
            raise UnbloatError(f"Refusing to modify malformed TOML config (unterminated quote at line {lineno}).")
        stripped = raw_ln[:comment_at].strip()
        if not stripped:
            continue
        if arr_depth == 0:
            if stripped.startswith("["):
                if _parse_toml_table_header(raw_ln) is None:
                    raise UnbloatError(
                        f"Refusing to modify malformed TOML config (invalid table header at line {lineno})."
                    )
            elif "=" not in stripped:
                raise UnbloatError(
                    f"Refusing to modify malformed TOML config (expected key = value at line {lineno})."
                )
        arr_depth += _bracket_delta_lenient(raw_ln)
        if arr_depth < 0:
            raise UnbloatError(f"Refusing to modify malformed TOML config (unmatched ']' at line {lineno}).")
    if in_triple is not None or arr_depth != 0:
        raise UnbloatError("Refusing to modify malformed TOML config (unclosed multi-line block).")


def _merge_or_remove_codex_toml(existing_text: str, new_block: str | None) -> str:
    """Surgically insert, replace, or remove `[mcp_servers.unbloat]` (and subtables) in TOML."""
    cleaned = existing_text[1:] if existing_text.startswith("\ufeff") else existing_text
    if cleaned.strip():
        if _tomllib is not None:
            try:
                _tomllib.loads(cleaned)
            except Exception as exc:
                raise UnbloatError(f"Refusing to modify malformed TOML config: {exc}") from exc
        else:
            _validate_toml_structure_fallback(cleaned)

    raw_lines = cleaned.splitlines()
    # Identify line spans `[start, end)` belonging to `[mcp_servers.unbloat]` or `[mcp_servers.unbloat.*]`
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(raw_lines)
    arr_depth = 0
    while i < n:
        ln = raw_lines[i]
        hdr = _parse_toml_table_header(ln) if arr_depth == 0 else None
        if _is_unbloat_codex_header(hdr):
            span_start = i
            if span_start > 0 and raw_lines[span_start - 1].strip() == _TOML_MANAGED_MARKER:
                span_start -= 1
            j = i + 1
            sub_depth = 0
            while j < n:
                sub_ln = raw_lines[j]
                sub_hdr = _parse_toml_table_header(sub_ln) if sub_depth == 0 else None
                if sub_hdr is not None and not _is_unbloat_codex_header(sub_hdr):
                    break
                # Stop before a marker comment belonging to a non-unbloat header
                if (
                    sub_depth == 0
                    and sub_ln.strip() == _TOML_MANAGED_MARKER
                    and j + 1 < n
                    and not _is_unbloat_codex_header(_parse_toml_table_header(raw_lines[j + 1]))
                ):
                    break
                sub_depth = max(0, sub_depth + _bracket_delta_lenient(sub_ln))
                j += 1
            # Trim trailing blank lines inside the removed span so spacing stays canonical
            while j > span_start and not raw_lines[j - 1].strip():
                j -= 1
            spans.append((span_start, j))
            i = j
            arr_depth = 0
            continue
        arr_depth = max(0, arr_depth + _bracket_delta_lenient(ln))
        i += 1

    if not spans:
        if new_block is None:
            return existing_text
        base = cleaned.rstrip()
        if not base:
            return new_block + "\n"
        return base + "\n\n" + new_block + "\n"

    kept_lines: list[str] = []
    cursor = 0
    inserted = False
    for idx_span, (s_idx, e_idx) in enumerate(spans):
        kept_lines.extend(raw_lines[cursor:s_idx])
        if new_block is not None and not inserted:
            if kept_lines and kept_lines[-1].strip():
                kept_lines.append("")
            kept_lines.extend(new_block.splitlines())
            if e_idx < n and raw_lines[e_idx].strip():
                kept_lines.append("")
            inserted = True
        cursor = e_idx
    kept_lines.extend(raw_lines[cursor:])

    # Collapse 3+ consecutive blank lines left after removal into at most 1 blank line
    normalized: list[str] = []
    blank_run = 0
    for ln in kept_lines:
        if not ln.strip():
            blank_run += 1
            if blank_run <= 1:
                normalized.append("")
        else:
            blank_run = 0
            normalized.append(ln)
    while normalized and not normalized[0].strip():
        normalized.pop(0)
    while normalized and not normalized[-1].strip():
        normalized.pop()
    if not normalized:
        return ""
    return "\n".join(normalized) + "\n"


# ---------------------------------------------------------------------------
# Atomic Write + Backup Helper
# ---------------------------------------------------------------------------


def _atomic_write_with_backup(target_path: Path, new_content: str, *, clock_fn=time.time) -> Path | None:
    """Create `<file>.unbloat.bak.<timestamp>` if `target_path` exists and changed, then replace atomically."""
    if target_path.is_symlink():
        raise UnbloatError(f"Refusing to overwrite symlink '{target_path}'.")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    new_bytes = new_content.encode("utf-8")
    backup_path: Path | None = None

    if target_path.exists():
        st = target_path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise UnbloatError(f"Target config path '{target_path}' exists and is not a regular file.")
        existing_bytes = target_path.read_bytes()
        if existing_bytes == new_bytes:
            return None
        ts_tag = time.strftime("%Y%m%d%H%M%S", time.gmtime(clock_fn()))
        backup_path = target_path.with_name(f"{target_path.name}.unbloat.bak.{ts_tag}")
        suffix = 1
        while backup_path.exists():
            backup_path = target_path.with_name(f"{target_path.name}.unbloat.bak.{ts_tag}.{suffix}")
            suffix += 1
        shutil.copy2(target_path, backup_path)

    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(tmp_path, target_path)
                last_err = None
                break
            except PermissionError as exc:  # pragma: no cover - transient Windows AV/indexer lock
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return backup_path


# ---------------------------------------------------------------------------
# `unbloat doctor` (100% READ-ONLY)
# ---------------------------------------------------------------------------


def _inspect_claude_hooks_readonly(eff_home: Path) -> bool:
    settings_path = eff_home / ".claude" / "settings.json"
    if not settings_path.is_file():
        return False
    try:
        raw = _read_bounded_utf8(settings_path)
        data = json.loads(raw)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    serialized = json.dumps(hooks)
    return "unbloat" in serialized.lower()


def _inspect_client_readonly(
    client: str,
    *,
    eff_home: Path,
    eff_env: Mapping[str, str],
    eff_plat: str,
) -> dict[str, Any]:
    cfg_path, presence_dir = resolve_client_config_path(
        client,
        home_dir=eff_home,
        env=eff_env,
        platform_name=eff_plat,
    )
    file_exists = cfg_path.is_file()
    detected = file_exists or presence_dir.is_dir()
    mcp_configured = False
    parse_error: str | None = None

    if file_exists:
        try:
            text = _read_bounded_utf8(cfg_path)
            if client == "codex":
                mcp_configured, parse_error = _codex_toml_has_unbloat(text)
            else:
                if text.strip():
                    parsed = json.loads(text)
                    if not isinstance(parsed, dict):
                        parse_error = "Top-level JSON value is not an object"
                    else:
                        top_key = "mcp" if client == "opencode" else "mcpServers"
                        servers = parsed.get(top_key)
                        mcp_configured = isinstance(servers, dict) and isinstance(
                            servers.get("unbloat"), dict
                        )
        except json.JSONDecodeError as exc:
            parse_error = f"Invalid JSON: {exc.msg} (line {exc.lineno})"
        except (OSError, UnicodeDecodeError, UnbloatError) as exc:
            parse_error = f"Unreadable config: {exc}"

    entry: dict[str, Any] = {
        "client": client,
        "config_path": str(cfg_path),
        "detected": detected,
        "config_exists": file_exists,
        "mcp_configured": mcp_configured,
        "parse_error": parse_error,
        "setup_command": None if mcp_configured else f"unbloat setup --client {client} --apply",
    }
    if client == "claude-code":
        entry["hooks_configured"] = _inspect_claude_hooks_readonly(eff_home)
    return entry


def _inspect_project_config_readonly(
    *,
    eff_cwd: Path,
    eff_env: Mapping[str, str],
    config_path: str | Path | None,
) -> dict[str, Any]:
    """Discover and validate `.unbloat.toml` using injected `cwd`/`env` without mutating `os.environ`."""
    from .config import MAX_CONFIG_BYTES, _find_git_boundary, _validate_config_security

    eff_explicit = config_path
    if eff_explicit is None or not str(eff_explicit).strip():
        env_cfg = eff_env.get("UNBLOAT_CONFIG", "").strip()
        if env_cfg:
            eff_explicit = env_cfg

    found: Path | None = None
    try:
        if eff_explicit is not None and str(eff_explicit).strip():
            cand = Path(str(eff_explicit)).expanduser()
            if not cand.is_absolute():
                cand = eff_cwd / cand
            if not cand.is_file():
                raise InvalidConfigError(f"Config file not found: {eff_explicit}")
            _validate_config_security(cand, boundary_root=None)
            found = cand.resolve()
        else:
            cur = eff_cwd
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
                        found = cand
                        break
                if found is not None or (cur / ".git").exists():
                    break
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent

        if found is None:
            return {
                "status": "info",
                "path": None,
                "preset": None,
                "redact_secrets": None,
                "preserve_fields_count": 0,
                "preserve_patterns_count": 0,
                "error": None,
            }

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
            raise InvalidConfigError(f"{found}: config file exceeds {MAX_CONFIG_BYTES} byte limit")
        text = raw_bytes.decode("utf-8")
        parsed = parse_toml(text, source=str(found))
        cfg = build_config_from_dict(parsed, source_path=found)
        return {
            "status": "ok",
            "path": str(found),
            "preset": cfg.preset or "default",
            "redact_secrets": cfg.redact_secrets,
            "min_fold_tokens": cfg.min_fold_tokens,
            "budget_tokens": cfg.budget_tokens,
            "max_vault_bytes": cfg.max_vault_bytes,
            "preserve_fields_count": len(cfg.preserve_fields),
            "preserve_patterns_count": len(cfg.preserve_patterns),
            "error": None,
        }
    except (InvalidConfigError, UnicodeDecodeError, OSError) as exc:
        return {
            "status": "fail",
            "path": str(found) if found is not None else (str(eff_explicit) if eff_explicit else None),
            "preset": None,
            "redact_secrets": None,
            "preserve_fields_count": 0,
            "preserve_patterns_count": 0,
            "error": str(exc),
        }


def run_doctor(
    *,
    vault_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    home_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Run 100% read-only diagnostics on runtime, vault, project `.unbloat.toml`, and MCP clients."""
    eff_home, eff_cwd, eff_env, eff_plat, isolated_home = _effective_context(
        home_dir=home_dir,
        cwd=cwd,
        env=env,
        platform_name=platform_name,
    )
    use_host_defaults = (not isolated_home) and (cwd is None) and (env is None) and (platform_name is None)

    # 1. Runtime
    tok_backend = tokenizer_backend()
    is_exact_tok = tok_backend.startswith("tiktoken")
    runtime_info = {
        "status": "ok",
        "unbloat_version": __version__,
        "python_version": _py_platform.python_version(),
        "platform": eff_plat,
        "tokenizer_backend": tok_backend,
        "tokenizer_note": (
            None
            if is_exact_tok
            else 'using stdlib heuristic tokenizer; install `pip install "unbloat[exact]"` for exact o200k_base counts'
        ),
    }

    # 2. Vault (strictly read-only)
    v_dir = _resolve_vault_dir_isolated(
        vault_dir,
        eff_home=eff_home,
        eff_cwd=eff_cwd,
        eff_env=eff_env,
        eff_plat=eff_plat,
        use_host_defaults=use_host_defaults,
    )
    writable, writable_err = _check_vault_writable_readonly(v_dir)
    v_exists = v_dir.is_dir()
    ledger_path = v_dir / "ledger.json"
    ledger_exists = ledger_path.is_file()
    schema_version: int | None = None
    slot_count = 0
    disk_bytes = 0
    net_tokens_saved = 0
    ledger_error: str | None = None

    if v_exists:
        slots_dir = v_dir / "slots"
        if slots_dir.is_dir():
            try:
                slot_count = sum(1 for p in slots_dir.glob("s_*.json") if p.is_file())
            except OSError:
                slot_count = 0
        try:
            for sub in v_dir.rglob("*"):
                if sub.is_file():
                    try:
                        disk_bytes += sub.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass

    if ledger_exists:
        try:
            ledger_data = json.loads(_read_bounded_utf8(ledger_path))
            if isinstance(ledger_data, dict):
                sv = ledger_data.get("schema_version")
                schema_version = int(sv) if isinstance(sv, int) and not isinstance(sv, bool) else None
                raw_in = int(ledger_data.get("raw_tokens_ingested", 0))
                emitted = int(ledger_data.get("folded_tokens_emitted", 0))
                unfold_spent = int(ledger_data.get("unfold_tokens_spent", 0))
                search_spent = int(ledger_data.get("search_tokens_spent", 0))
                board_avoided = int(ledger_data.get("board_tokens_avoided", 0))
                board_spent = int(ledger_data.get("board_tokens_spent", 0))
                branch_quarantined = int(ledger_data.get("branch_tokens_quarantined", 0))
                fold_net_saved = raw_in - (emitted + unfold_spent + search_spent)
                net_tokens_saved = fold_net_saved + board_avoided - board_spent + branch_quarantined
            else:
                ledger_error = "ledger.json root is not a JSON object"
        except Exception as exc:
            ledger_error = f"Unable to parse ledger.json: {exc}"

    vault_status = "fail" if not writable else ("warn" if ledger_error else "ok")
    vault_info = {
        "status": vault_status,
        "path": str(v_dir),
        "exists": v_exists,
        "writable": writable,
        "ledger_exists": ledger_exists,
        "schema_version": schema_version,
        "slot_count": slot_count,
        "disk_bytes": disk_bytes,
        "net_tokens_saved": net_tokens_saved,
        "error": writable_err or ledger_error,
    }

    # 3. Project Config (`.unbloat.toml`)
    config_info = _inspect_project_config_readonly(
        eff_cwd=eff_cwd,
        eff_env=eff_env,
        config_path=config_path,
    )

    # 4. Detected AI Coding Clients (read-only)
    clients_info = [
        _inspect_client_readonly(
            client,
            eff_home=eff_home,
            eff_env=eff_env,
            eff_plat=eff_plat,
        )
        for client in DOCTOR_CLIENTS
    ]

    hard_failure = (not writable) or (config_info["status"] == "fail")
    return {
        "ok": not hard_failure,
        "exit_code": 1 if hard_failure else 0,
        "runtime": runtime_info,
        "vault": vault_info,
        "project_config": config_info,
        "clients": clients_info,
    }


def _fmt_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.2f} MiB"


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format `run_doctor()` output into a clean, human-scannable terminal report."""
    rt = report["runtime"]
    vt = report["vault"]
    cfg = report["project_config"]
    clients: list[dict[str, Any]] = report["clients"]

    lines = [f"Unbloat Doctor (v{rt['unbloat_version']})"]
    lines.append(
        f"  [OK] Runtime: Python {rt['python_version']} ({rt['platform']}) | tokenizer={rt['tokenizer_backend']}"
    )
    if rt.get("tokenizer_note"):
        lines.append(f"  [INFO] Tokenizer: {rt['tokenizer_note']}")

    if vt["status"] == "fail":
        lines.append(f"  [FAIL] Vault: {vt['path']} ({vt['error']})")
    elif vt["status"] == "warn":
        lines.append(f"  [WARN] Vault: {vt['path']} ({vt['error']})")
    else:
        if vt["ledger_exists"]:
            sv_label = f"v{vt['schema_version']}" if vt["schema_version"] is not None else "legacy-0.9.x"
            lines.append(
                f"  [OK] Vault: {vt['path']} (writable, ledger={sv_label}, "
                f"{vt['slot_count']} slot(s), {_fmt_bytes(vt['disk_bytes'])}, "
                f"net saved={vt['net_tokens_saved']:,} tok)"
            )
        else:
            state_note = "writable, empty" if vt["exists"] else "writable, will initialize on first fold"
            lines.append(f"  [OK] Vault: {vt['path']} ({state_note})")

    if cfg["status"] == "fail":
        lines.append(f"  [FAIL] Project Config: {cfg['error']}")
    elif cfg["path"] is None:
        lines.append("  [INFO] Project Config: none (run `unbloat init` to create .unbloat.toml)")
    else:
        lines.append(
            f"  [OK] Project Config: {cfg['path']} "
            f"(preset={cfg['preset']}, redact_secrets={cfg['redact_secrets']}, "
            f"preserve_fields={cfg['preserve_fields_count']}, "
            f"preserve_patterns={cfg['preserve_patterns_count']})"
        )

    lines.append("")
    lines.append("AI Coding Clients:")
    detected_any = False
    for cl in clients:
        name = cl["client"]
        cpath = cl["config_path"]
        if cl["parse_error"]:
            detected_any = True
            lines.append(f"  [WARN] {name}: {cpath} ({cl['parse_error']})")
            continue
        if cl["mcp_configured"]:
            detected_any = True
            hook_note = ""
            if name == "claude-code":
                hook_note = ", hooks=installed" if cl.get("hooks_configured") else ", hooks=not-set"
            lines.append(f"  [OK] {name}: MCP configured ({cpath}{hook_note})")
        elif cl["detected"]:
            detected_any = True
            hook_note = ""
            if name == "claude-code" and cl.get("hooks_configured"):
                hook_note = " (hooks installed)"
            lines.append(
                f"  [WARN] {name}: detected at {cpath}{hook_note}, MCP not configured "
                f"-> run `{cl['setup_command']}`"
            )
        else:
            lines.append(f"  [INFO] {name}: not detected ({cpath})")

    if not detected_any:
        lines.append("  [INFO] Tip: preview any client config with `unbloat setup --client generic`")

    verdict = "[OK] Doctor finished with 0 hard failures." if report["ok"] else "[FAIL] Doctor found hard failure(s)."
    lines.append("")
    lines.append(verdict)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# `unbloat setup` (Safe dry-run by default; backup + atomic merge on `--apply`)
# ---------------------------------------------------------------------------


def _build_command_spec(command_mode: str) -> tuple[str, list[str]]:
    if command_mode == "python":
        return "python", ["-m", "unbloat.cli", "mcp"]
    if command_mode == "unbloat":
        return "unbloat", ["mcp"]
    raise UnbloatError(f"Unsupported --command {command_mode!r} (choose 'python' or 'unbloat').")


def _build_json_server_entry(
    client: str,
    cmd_bin: str,
    cmd_args: list[str],
    env_map: dict[str, str] | None,
) -> tuple[str, dict[str, Any]]:
    """Return `(top_level_key, server_entry_dict)` for a JSON-configured MCP client."""
    if client == "opencode":
        entry: dict[str, Any] = {
            "type": "local",
            "command": [cmd_bin, *cmd_args],
        }
        if env_map:
            entry["environment"] = dict(env_map)
        return "mcp", entry

    std_entry: dict[str, Any] = {
        "command": cmd_bin,
        "args": list(cmd_args),
    }
    if env_map:
        std_entry["env"] = dict(env_map)
    return "mcpServers", std_entry


def run_setup(
    client: str,
    *,
    apply: bool = False,
    uninstall: bool = False,
    command_mode: str = "python",
    config_path: str | Path | None = None,
    vault_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    clock_fn=time.time,
) -> dict[str, Any]:
    """Preview (default dry-run) or apply (`apply=True`) MCP setup/uninstall for `client`."""
    client_key = client.strip().lower()
    if client_key not in SUPPORTED_SETUP_CLIENTS:
        raise UnbloatError(
            f"Unsupported client {client!r} (choose from: {', '.join(SUPPORTED_SETUP_CLIENTS)})"
        )
    cmd_bin, cmd_args = _build_command_spec(command_mode)
    eff_home, eff_cwd, eff_env, eff_plat, _ = _effective_context(
        home_dir=home_dir,
        cwd=cwd,
        env=env,
        platform_name=platform_name,
    )

    env_map: dict[str, str] | None = None
    if vault_dir is not None and str(vault_dir).strip():
        vd_path = Path(vault_dir).expanduser()
        resolved_vd = (vd_path if vd_path.is_absolute() else (eff_cwd / vd_path)).resolve()
        env_map = {"UNBLOAT_DIR": str(resolved_vd)}

    if client_key == "generic" and (config_path is None or not str(config_path).strip()):
        _, entry = _build_json_server_entry("generic", cmd_bin, cmd_args, env_map)
        snippet_obj = {"mcpServers": {}} if uninstall else {"mcpServers": {"unbloat": entry}}
        snippet = dumps_utf8_safe(snippet_obj, indent=2)
        return {
            "client": "generic",
            "action": "uninstall" if uninstall else "install",
            "applied": False,
            "changed": False,
            "target_path": None,
            "backup_path": None,
            "snippet": snippet,
            "apply_command": None,
        }

    if config_path is not None and str(config_path).strip():
        cp = Path(config_path).expanduser()
        target = Path(os.path.abspath(cp if cp.is_absolute() else (eff_cwd / cp)))
    else:
        target, _ = resolve_client_config_path(
            client_key,
            home_dir=eff_home,
            env=eff_env,
            platform_name=eff_plat,
        )

    _validate_setup_target_security(target, eff_home)

    action = "uninstall" if uninstall else "install"
    apply_cmd_parts = ["unbloat", "setup", "--client", client_key]
    if command_mode != "python":
        apply_cmd_parts.extend(["--command", command_mode])
    if config_path is not None and str(config_path).strip():
        apply_cmd_parts.extend(["--config-path", str(target)])
    if vault_dir is not None and str(vault_dir).strip() and env_map:
        apply_cmd_parts.extend(["--dir", env_map["UNBLOAT_DIR"]])
    if uninstall:
        apply_cmd_parts.append("--uninstall")
    apply_cmd_parts.append("--apply")
    apply_cmd_str = " ".join(apply_cmd_parts)

    # ---- Codex TOML branch ----
    if client_key == "codex":
        snippet = (
            "# Remove [mcp_servers.unbloat]"
            if uninstall
            else _render_codex_unbloat_section(cmd_bin, cmd_args, env_map)
        )
        existing_text = ""
        file_existed = target.exists()
        if file_existed:
            existing_text = _read_bounded_utf8(target)

        new_text = _merge_or_remove_codex_toml(existing_text, None if uninstall else snippet)
        will_change = (new_text != existing_text) if file_existed else (not uninstall)

        backup_path: Path | None = None
        applied = False
        if apply:
            applied = True
            if uninstall and not file_existed:
                will_change = False
            elif will_change or (not file_existed and not uninstall):
                backup_path = _atomic_write_with_backup(target, new_text, clock_fn=clock_fn)

        return {
            "client": client_key,
            "action": action,
            "applied": applied,
            "changed": will_change,
            "target_path": str(target),
            "backup_path": str(backup_path) if backup_path is not None else None,
            "snippet": snippet,
            "apply_command": None if apply else apply_cmd_str,
        }

    # ---- JSON Clients (`claude-code`, `cursor`, `windsurf`, `antigravity`, `opencode`, `claude-desktop`, `generic`) ----
    top_key, server_entry = _build_json_server_entry(client_key, cmd_bin, cmd_args, env_map)
    snippet_preview = (
        f'// Remove "{top_key}.unbloat"'
        if uninstall
        else dumps_utf8_safe({top_key: {"unbloat": server_entry}}, indent=2)
    )

    file_existed = target.exists()
    root_obj: dict[str, Any] = {}
    existing_raw = ""
    if file_existed:
        existing_raw = _read_bounded_utf8(target)
        if existing_raw.strip():
            try:
                loaded = json.loads(existing_raw)
            except json.JSONDecodeError as exc:
                raise UnbloatError(
                    f"Refusing to modify malformed JSON in '{target}': {exc.msg} (line {exc.lineno}, col {exc.colno})"
                ) from exc
            if not isinstance(loaded, dict):
                raise UnbloatError(
                    f"Refusing to modify '{target}': expected a JSON object at top level, got {type(loaded).__name__}."
                )
            root_obj = loaded

    existing_container = root_obj.get(top_key)
    if existing_container is not None and not isinstance(existing_container, dict):
        raise UnbloatError(
            f"Refusing to modify '{target}': expected '{top_key}' to be a JSON object."
        )

    updated_obj = dict(root_obj)
    if uninstall:
        if isinstance(existing_container, dict) and "unbloat" in existing_container:
            new_container = {k: v for k, v in existing_container.items() if k != "unbloat"}
            updated_obj[top_key] = new_container
            new_serialized = dumps_utf8_safe(updated_obj, indent=2) + "\n"
            will_change = new_serialized != existing_raw
        else:
            new_serialized = existing_raw
            will_change = False
    else:
        new_container = dict(existing_container) if isinstance(existing_container, dict) else {}
        new_container["unbloat"] = server_entry
        updated_obj[top_key] = new_container
        new_serialized = dumps_utf8_safe(updated_obj, indent=2) + "\n"
        will_change = (not file_existed) or (new_serialized != existing_raw)

    backup_path = None
    applied = False
    if apply:
        applied = True
        if will_change:
            backup_path = _atomic_write_with_backup(target, new_serialized, clock_fn=clock_fn)

    return {
        "client": client_key,
        "action": action,
        "applied": applied,
        "changed": will_change,
        "target_path": str(target),
        "backup_path": str(backup_path) if backup_path is not None else None,
        "snippet": snippet_preview,
        "apply_command": None if apply else apply_cmd_str,
    }


def format_setup_report(result: dict[str, Any]) -> str:
    """Format `run_setup()` output for terminal display."""
    if result["client"] == "generic" and result["target_path"] is None:
        return result["snippet"]

    mode_tag = "APPLIED" if result["applied"] else "DRY-RUN PREVIEW"
    lines = [
        f"Unbloat Setup [{mode_tag}] ({result['client']} - {result['action']})",
        f"  Target: {result['target_path']}",
    ]
    if result["backup_path"]:
        lines.append(f"  Backup: {result['backup_path']}")

    if result["applied"]:
        if result["changed"]:
            verb = "Removed" if result["action"] == "uninstall" else "Configured"
            lines.append(f"  Status: [OK] {verb} 'unbloat' MCP entry in {result['target_path']}")
        else:
            lines.append(f"  Status: [OK] Already up to date ({result['target_path']} unchanged)")
    else:
        change_note = "will modify target" if result["changed"] else "target already matches desired state"
        lines.append(f"  Status: [INFO] No files modified ({change_note})")
        lines.append("")
        lines.append("Snippet:")
        lines.append(result["snippet"])
        if result["apply_command"]:
            lines.append("")
            lines.append(f"To apply this change, run:\n  {result['apply_command']}")
    return "\n".join(lines)
