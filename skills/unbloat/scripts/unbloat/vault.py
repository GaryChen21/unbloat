"""Lossless Content-Addressed Unbloat Vault, Single-Version Whiteboard, and Clean-Room Branching."""

from __future__ import annotations

import bisect
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import re._parser as _re_parser  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - Python 3.10 fallback
    import sre_parse as _re_parser  # type: ignore[no-redef]

from .config import UnbloatConfig, load_config
from .errors import (
    BoardNotFoundError,
    BranchNotFoundError,
    ContentTooLargeError,
    InvalidPatternError,
    SlotNotFoundError,
    UnbloatError,
)
from .parser import build_structural_digest, pretty_json_verbatim
from .tokenizer import count_tokens, tokenizer_backend

VAULT_SCHEMA_VERSION = 1

# Guard rails. These exist because a "lossless" tool that silently corrupts or
# silently grows without bound is worse than no tool at all.
MAX_FOLD_BYTES = 8 * 1024 * 1024      # single payload ceiling (8 MiB)
MAX_UNFOLD_LINES = 500                # one unfold reply ceiling (page with start/end)
MAX_UNFOLD_LINE_CHARS = 4000          # cap single ultra-long line unless char_start/char_end is passed
MAX_SEARCH_LINE_CHARS = 360           # window around match on ultra-long single lines
MAX_REGEX_LINE_CHARS = 65536          # fall back to literal search on lines > 64 KiB
MAX_PRESERVE_UNBOUNDED_LINE_CHARS = 8192  # fast quadratic-safe cap for unbounded preserve_patterns (e.g. a.*b)
MAX_SEARCH_SECONDS = 2.0              # ReDoS / pathological-regex wall clock
MAX_INPROCESS_REGEX_STEPS = 2 * 10**8    # worst-case steps one line may cost before the scan is isolated
MAX_DIFF_CELLS = 4_000_000            # largest `len(a) * len(b)` handed to difflib in one call
MAX_DIFF_PAIRS = 400_000              # largest number of equal line pairs handed to difflib in one call
HANDOFF_MAX_SLOTS = 30                # vault index entries listed in a handoff capsule
DEFAULT_MAX_VAULT_BYTES = 50 * 1024 * 1024  # auto-prune threshold (50 MiB; 0 disables)
DEFAULT_FOCUS_MAX_LINES = 40          # bounded inline snippet for single-shot focus folding

_PROJECT_MARKERS = (".git", ".unbloat", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")


def _path_is_system_or_install(resolved: Path) -> bool:
    if resolved == Path(resolved.anchor):
        return True
    norm = str(resolved).replace("\\", "/")
    low = norm.lower().rstrip("/")
    # Windows system/program/IDE install locations (e.g. AppData\Local\Programs\Antigravity)
    if (
        "/appdata/local/programs" in low
        or "/program files/" in low
        or low.endswith("/program files")
        or "/program files (x86)/" in low
        or low.endswith("/program files (x86)")
        or "/windows/system32" in low
        or "/windows/syswow64" in low
    ):
        return True
    # POSIX system/app install roots
    for posix_root in ("/applications", "/usr", "/system"):
        if low == posix_root or low.startswith(posix_root + "/"):
            return True
    return False


def _is_system_or_install_dir(path: Path) -> bool:
    """Return True if `path` (or its symlink/junction target) is a root or OS/program/IDE dir."""
    try:
        logical = Path(os.path.abspath(path))
        real = Path(os.path.realpath(path))
    except OSError:
        return True
    return _path_is_system_or_install(logical) or _path_is_system_or_install(real)


def _default_user_vault_dir() -> Path:
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return (Path(local_app) / "unbloat").resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Caches" / "unbloat").resolve()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return (base / "unbloat").resolve()


def resolve_vault_dir(
    root_dir: str | Path | None = None,
    *,
    prefer_user_dir: bool = False,
) -> Path:
    """Resolve the vault directory with safe fallback away from read-only/system/IDE dirs.

    Priority:
      1) Explicit `root_dir` (`--dir`)
      2) `UNBLOAT_DIR` environment variable
      3) `Path.cwd() / ".unbloat"` ONLY if `cwd` is writable, not inside a system/program/IDE
         install directory, and (when `prefer_user_dir=True`) contains a project marker.
      4) OS user cache/app-data directory fallback.
    """
    if root_dir is not None and str(root_dir).strip():
        return Path(root_dir).expanduser().resolve()
    env_dir = os.environ.get("UNBLOAT_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser().resolve()

    try:
        cwd = Path.cwd().resolve()
    except OSError:
        return _default_user_vault_dir()

    if not _is_system_or_install_dir(cwd) and os.access(cwd, os.W_OK):
        existing = cwd / ".unbloat"
        existing_ok = (not existing.exists()) or os.access(existing, os.W_OK)
        if existing_ok:
            if not prefer_user_dir or any((cwd / marker).exists() for marker in _PROJECT_MARKERS):
                return existing.resolve()

    return _default_user_vault_dir()


_REPEAT_OPS = {
    getattr(_re_parser, name)
    for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")  # the last one is 3.11+
    if hasattr(_re_parser, name)
}


def _has_nested_quantifier(pattern: str) -> bool:
    """Inspect regex AST via `re._parser`/`sre_parse` for nested repeats or repeated branches.

    Catches classic exponential-backtracking shapes like `(a+)+`, `((a+))+$`, `(a|aa)+$`,
    and `(.|\\s)*$` without relying on brittle regex-over-regex heuristics.
    """
    try:
        parsed = _re_parser.parse(pattern)
    except re.error:
        return False

    repeat_ops = _REPEAT_OPS
    atomic_op = getattr(_re_parser, "ATOMIC_GROUP", None)

    def _walk(subpat: Any, in_repeat: bool) -> bool:
        for op, av in subpat:
            if op in repeat_ops:
                _min_c, max_c, inner = av
                if in_repeat:
                    return True
                is_multi = max_c == _re_parser.MAXREPEAT or max_c > 1
                if _walk(inner, in_repeat or is_multi):
                    return True
            elif op == _re_parser.BRANCH:
                if in_repeat:
                    return True
                for branch in av[1]:
                    if _walk(branch, in_repeat):
                        return True
            elif op == _re_parser.SUBPATTERN:
                if _walk(av[3], in_repeat):
                    return True
            elif op in (_re_parser.ASSERT, _re_parser.ASSERT_NOT):
                if _walk(av[1], in_repeat):
                    return True
            elif atomic_op is not None and op == atomic_op:
                if _walk(av, in_repeat):
                    return True
        return False

    return _walk(parsed, False)


def _has_unbounded_repeat(pattern: str) -> bool:
    """Return True if `pattern` contains an open-ended repeat (`MAXREPEAT`, e.g. `.*`, `.+`, `\\w+`, `a{1,}`)."""
    try:
        parsed = _re_parser.parse(pattern)
    except re.error:
        return False

    def _walk(node: Any) -> bool:
        if isinstance(node, _re_parser.SubPattern):
            for op, av in node:
                if op in _REPEAT_OPS:
                    _low, high, inner = av
                    if high == _re_parser.MAXREPEAT or _walk(inner):
                        return True
                elif _walk(av):
                    return True
            return False
        if isinstance(node, (list, tuple)):
            return any(_walk(item) for item in node)
        return False

    return _walk(parsed)


def _backtracking_degree(pattern: str) -> int:
    """Count the open-ended repeats that can backtrack against each other.

    With nested quantifiers already rejected, matching a line of n characters costs at most
    about n ** (degree + 1) steps: one factor per open-ended repeat, one for the start offset.
    """
    try:
        parsed = _re_parser.parse(pattern)
    except re.error:
        return 0

    def _walk(node: Any) -> int:
        if isinstance(node, _re_parser.SubPattern):
            total = 0
            for op, av in node:
                if op in _REPEAT_OPS:
                    low, high, inner = av
                    total += (1 if high == _re_parser.MAXREPEAT or high - low > 16 else 0) + _walk(inner)
                else:
                    total += _walk(av)
            return total
        if isinstance(node, (list, tuple)):
            return sum(_walk(item) for item in node)
        return 0

    return _walk(parsed)


# Runs in a separate interpreter: `re` cannot be interrupted from Python, so killing the process
# is the only way to stop a match that has started. Hits are flushed one by one, which keeps the
# results found before the deadline.
_SEARCH_WORKER = """
import json, re, sys
job = json.loads(sys.stdin.buffer.read())
pattern = re.compile(job["pattern"], re.IGNORECASE)
for index, text in job["lines"]:
    found = pattern.search(text)
    if found:
        sys.stdout.write("%d %d\\n" % (index, found.start()))
        sys.stdout.flush()
sys.stdout.write("done\\n")
"""


def _search_in_worker(pattern: str, lines: list[tuple[int, str]], timeout: float) -> tuple[dict[int, int], bool] | None:
    """Run `pattern` over `(index, text)` pairs in a killable process.

    Returns `({index: match_start}, timed_out)`, or `None` when no worker could be started.
    """
    if not sys.executable or getattr(sys, "frozen", False):
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _SEARCH_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        return None
    payload = json.dumps({"pattern": pattern, "lines": lines}).encode("ascii")
    timed_out = False
    try:
        out, _ = proc.communicate(payload, timeout=max(0.05, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        out, _ = proc.communicate()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    rows = out.decode("ascii", errors="replace").splitlines()
    if not timed_out and (not rows or rows[-1] != "done"):
        return None
    hits: dict[int, int] = {}
    for row in rows:
        parts = row.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            hits[int(parts[0])] = int(parts[1])
    return hits, timed_out


def _lis_anchors(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Longest run of `(i, j)` pairs (sorted by i) whose j values also increase."""
    tails: list[int] = []
    tail_pos: list[int] = []
    prev = [-1] * len(pairs)
    for pos, (_, j) in enumerate(pairs):
        k = bisect.bisect_left(tails, j)
        if k:
            prev[pos] = tail_pos[k - 1]
        if k == len(tails):
            tails.append(j)
            tail_pos.append(pos)
        else:
            tails[k] = j
            tail_pos[k] = pos
    out: list[tuple[int, int]] = []
    pos = tail_pos[-1] if tail_pos else -1
    while pos >= 0:
        out.append(pairs[pos])
        pos = prev[pos]
    return out[::-1]


def _unique_pairs(a: list[str], b: list[str], span: tuple[int, int, int, int], run: int) -> list[tuple[int, int]]:
    """Positions `(i, j)` where the same `run` lines start and occur exactly once on each side."""
    alo, ahi, blo, bhi = span

    def positions(lines: list[str], lo: int, hi: int) -> dict[Any, int]:
        seen: dict[Any, int] = {}
        for pos in range(lo, hi - run + 1):
            key = lines[pos] if run == 1 else tuple(lines[pos : pos + run])
            seen[key] = -1 if key in seen else pos
        return seen

    right = positions(b, blo, bhi)
    pairs = [(i, right.get(key, -1)) for key, i in positions(a, alo, ahi).items() if i >= 0]
    return sorted(pair for pair in pairs if pair[1] >= 0)


def _diff_blocks(a: list[str], b: list[str]) -> list[tuple[int, int, int]]:
    """Matching `(i, j, size)` blocks of two line lists, in bounded time.

    `difflib` compares small inputs exactly as before. On large ones it is quadratic (30 s for a
    40,000-line log), so those are split at lines that are unique on both sides (patience diff)
    and only the gaps between anchors go to difflib. Repetitive logs have few unique lines, so
    runs of 4 and 16 lines are tried as anchors too. A gap that is still too large and has no
    anchor counts as changed; that can overstate a change but never hides one.
    """
    blocks: list[tuple[int, int, int]] = []
    stack = [(0, len(a), 0, len(b), 0)]
    while stack:
        alo, ahi, blo, bhi, depth = stack.pop()
        if alo >= ahi or blo >= bhi:
            continue
        cells = (ahi - alo) * (bhi - blo)
        if cells <= (MAX_DIFF_CELLS if depth == 0 else MAX_DIFF_CELLS // 16):
            left = Counter(a[alo:ahi])
            right = Counter(b[blo:bhi])
            if sum(n * right[ln] for ln, n in left.items() if ln in right) <= MAX_DIFF_PAIRS:
                sm = difflib.SequenceMatcher(None, a[alo:ahi], b[blo:bhi], autojunk=False)
                blocks.extend((alo + i, blo + j, n) for i, j, n in sm.get_matching_blocks() if n)
                continue
        head = 0
        while alo + head < ahi and blo + head < bhi and a[alo + head] == b[blo + head]:
            head += 1
        if head:
            blocks.append((alo, blo, head))
            alo, blo = alo + head, blo + head
        tail = 0
        while ahi - tail > alo and bhi - tail > blo and a[ahi - tail - 1] == b[bhi - tail - 1]:
            tail += 1
        if tail:
            ahi, bhi = ahi - tail, bhi - tail
            blocks.append((ahi, bhi, tail))
        if alo >= ahi or blo >= bhi or depth >= 12:
            continue
        anchors: list[tuple[int, int]] = []
        for run in (1, 4, 16):
            anchors = _lis_anchors(_unique_pairs(a, b, (alo, ahi, blo, bhi), run))
            if anchors:
                break
        if not anchors:
            continue
        pi, pj = alo, blo
        for i, j in anchors:
            blocks.append((i, j, 1))
            stack.append((pi, i, pj, j, depth + 1))
            pi, pj = i + 1, j + 1
        stack.append((pi, ahi, pj, bhi, depth + 1))
    blocks.sort()
    return blocks


def _diff_opcodes(a: list[str], b: list[str]) -> Iterator[tuple[str, int, int, int, int]]:
    """Yield difflib-style opcodes from `_diff_blocks`."""
    i = j = 0
    run: tuple[int, int, int] | None = None
    for bi, bj, size in [*_diff_blocks(a, b), (len(a), len(b), 0)]:
        if run is not None and size and run[0] + run[2] == bi and run[1] + run[2] == bj:
            run = (run[0], run[1], run[2] + size)
            continue
        if run is not None:
            yield "equal", run[0], run[0] + run[2], run[1], run[1] + run[2]
            i, j = run[0] + run[2], run[1] + run[2]
        if i < bi or j < bj:
            yield ("replace" if i < bi and j < bj else "delete" if i < bi else "insert"), i, bi, j, bj
            i, j = bi, bj
        run = (bi, bj, size) if size else None


_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PEM_KEY", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("ANTHROPIC_KEY", re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("OPENAI_KEY", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}\b")),
    (
        "GITHUB_TOKEN",
        re.compile(
            r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
            r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}\b"
        ),
    ),
    ("PYPI_TOKEN", re.compile(r"(?<![A-Za-z0-9])pypi-[A-Za-z0-9_\-]{20,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("SLACK_TOKEN", re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9\-]{16,}\b")),
    # The key and value may be quoted (JSON, Python dict, or JSON escaped inside a string), and
    # a token uses the full RFC 6750 alphabet: stopping at `/`, `+` or `=` left its tail behind.
    ("BEARER_TOKEN", re.compile(
        r"""(?i)(Authorization(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?Bearer\s+)(?:[A-Za-z0-9._~+/\-]|\\/){20,}=*"""
    )),
]


def redact_secrets_text(text: str) -> tuple[str, int]:
    """Mask common high-confidence API keys / private keys before persisting to disk.

    Returns `(redacted_text, replacement_count)`.
    """
    total = 0
    out = text
    for kind, pat in _SECRET_PATTERNS:
        if kind == "BEARER_TOKEN":
            out, n = pat.subn(r"\1[REDACTED:BEARER_TOKEN]", out)
        else:
            out, n = pat.subn(f"[REDACTED:{kind}]", out)
        total += n
    return out, total


def dumps_utf8_safe(obj: Any, indent: int | None = None) -> str:
    """`json.dumps` that keeps readable UTF-8 but can always be encoded.

    A lone surrogate (half an emoji cut by some other tool) is legal inside a JSON string and
    illegal in UTF-8. Escaping the document in that case keeps the exact text and avoids a
    UnicodeEncodeError on the way to disk or to an MCP client.
    """
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(obj, indent=indent)
    return text


def _slugify(name: str, default: str) -> str:
    """Turn a board/branch name into a filename without merging different names.

    Letters of every script are kept: replacing them with `-` mapped each Chinese, Arabic or
    Cyrillic name to the same `default`/`exp` file, so one board overwrote another. When a
    symbol that carries meaning (an emoji, say) still has to be dropped, a short hash of the
    original name keeps the result unique.
    """
    norm = unicodedata.normalize("NFC", str(name).strip())
    if not norm:
        return default
    kept: list[str] = []
    lossy = False
    for ch in norm:
        category = unicodedata.category(ch)
        if ch.isalnum() or ch in "_-" or category[0] == "M":
            kept.append(ch)
        else:
            kept.append(" ")
            lossy = lossy or (ord(ch) > 127 and category[0] not in "PZ")
    slug = re.sub(r" +", "-", "".join(kept)).strip("-").lower()
    too_long = len(slug.encode("utf-8")) > 180
    if slug and not lossy and not too_long:
        return slug
    digest = hashlib.sha256(norm.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
    if too_long:
        slug = slug.encode("utf-8")[:160].decode("utf-8", errors="ignore").rstrip("-")
    return f"{slug or default}-{digest}"


def _hunk_range(start: int, stop: int) -> str:
    """Format a 0-based line range the way unified diff headers do."""
    length = stop - start
    return str(start + 1) if length == 1 else f"{start + 1 if length else start},{length}"


def _unified_body(old: str, new: str) -> tuple[list[str], int, int]:
    """Return `(diff_lines, added, removed)` of a unified diff without its file header.

    Built here instead of filtering `---`/`+++` lines out of `difflib.unified_diff`: deleting the
    SQL comment `-- x` is rendered as `--- x`, so the filter dropped real changes.
    """
    a, b = old.splitlines(), new.splitlines()
    matcher = difflib.SequenceMatcher(None, [], [])
    matcher.opcodes = list(_diff_opcodes(a, b))
    body: list[str] = []
    added = removed = 0
    for group in matcher.get_grouped_opcodes(1):
        (_, i1, _, j1, _), (_, _, i2, _, j2) = group[0], group[-1]
        body.append(f"@@ -{_hunk_range(i1, i2)} +{_hunk_range(j1, j2)} @@")
        for tag, lo, hi, new_lo, new_hi in group:
            if tag == "equal":
                body.extend(f" {ln}" for ln in a[lo:hi])
                continue
            body.extend(f"-{ln}" for ln in a[lo:hi])
            body.extend(f"+{ln}" for ln in b[new_lo:new_hi])
            removed += hi - lo
            added += new_hi - new_lo
    return body, added, removed


BOARD_SNAPSHOT_KEEP = 3               # retain last N prior board generations for delta views
SLOT_ID_RE = re.compile(r"^s_[0-9a-f]{8,64}$")


@dataclass(kw_only=True)
class FoldResult:
    slot_id: str
    folded: bool
    content_type: str
    line_count: int
    raw_tokens: int
    emitted_tokens: int
    saved_tokens: int
    deduplicated: bool
    rendered: str
    auto_pruned: int = 0


class UnbloatVault:
    """Persistent local store backing Unbloat's 4 lossless context primitives."""

    def __init__(
        self,
        root_dir: str | Path | None = None,
        min_fold_tokens: int | None = None,
        max_vault_bytes: int | None = None,
        redact_secrets: bool | None = None,
        *,
        config: UnbloatConfig | None = None,
        auto_config: bool = False,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        cfg = config if config is not None else (load_config() if auto_config else None)
        self.config: UnbloatConfig | None = cfg
        self.root = resolve_vault_dir(root_dir)
        self.slots_dir = self.root / "slots"
        self.boards_dir = self.root / "boards"
        self.branches_dir = self.root / "branches"
        self.ledger_path = self.root / "ledger.json"
        if min_fold_tokens is not None:
            self.min_fold_tokens = int(min_fold_tokens)
        elif cfg is not None and cfg.min_fold_tokens is not None:
            self.min_fold_tokens = cfg.min_fold_tokens
        else:
            self.min_fold_tokens = 140
        self.default_budget_tokens: int | None = cfg.budget_tokens if cfg is not None else None
        self.default_preserve_fields: tuple[str, ...] = cfg.preserve_fields if cfg is not None else ()
        self.default_preserve_patterns: tuple[str, ...] = cfg.preserve_patterns if cfg is not None else ()
        if redact_secrets is not None:
            self.redact_secrets = bool(redact_secrets)
        else:
            env_redact = os.environ.get("UNBLOAT_REDACT_SECRETS", "").strip().lower()
            if env_redact in ("1", "true", "yes"):
                self.redact_secrets = True
            elif env_redact in ("0", "false", "no"):
                self.redact_secrets = False
            elif cfg is not None and cfg.redact_secrets is not None:
                self.redact_secrets = bool(cfg.redact_secrets)
            else:
                self.redact_secrets = False
        if max_vault_bytes is not None:
            self.max_vault_bytes = max(0, int(max_vault_bytes))
        else:
            env_cap = os.environ.get("UNBLOAT_MAX_VAULT_BYTES")
            if env_cap is not None:
                try:
                    self.max_vault_bytes = max(0, int(env_cap))
                except ValueError:
                    self.max_vault_bytes = DEFAULT_MAX_VAULT_BYTES
            elif cfg is not None and cfg.max_vault_bytes is not None:
                self.max_vault_bytes = max(0, int(cfg.max_vault_bytes))
            else:
                self.max_vault_bytes = DEFAULT_MAX_VAULT_BYTES
        self._lock_state = threading.local()
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        self.slots_dir.mkdir(parents=True, exist_ok=True)
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        self.branches_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            try:
                gitignore.write_text(
                    "# Unbloat vault: payloads may contain secrets or customer data.\n"
                    "*\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
        if not self.ledger_path.exists():
            with self._write_lock():
                if not self.ledger_path.exists():
                    self._save_ledger(self._default_ledger())

    # ------------------------------------------------------------------
    # Crash- and concurrency-safety primitives
    # ------------------------------------------------------------------

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        """Write via temp file + os.replace so a crash never leaves half a JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".part")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(6):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.02)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _atomic_write_json(self, path: Path, obj: Any, indent: int | None = None) -> None:
        self._atomic_write(path, dumps_utf8_safe(obj, indent=indent))

    @contextmanager
    def _write_lock(self, timeout: float = 10.0) -> Iterator[None]:
        """Cross-process lock so parallel MCP/tool calls cannot lose ledger updates.

        Re-entrant per thread. Without this, any public method that held the lock and then
        called another one (`board_set` -> `_ledger_update`, `board_patch` -> `board_set`)
        waited on its own lock file and died with a 10s TimeoutError.
        """
        depth = getattr(self._lock_state, "depth", 0)
        if depth:
            self._lock_state.depth = depth + 1
            try:
                yield
            finally:
                self._lock_state.depth = depth
            return

        lock_path = self.root / ".lock"
        deadline = time.monotonic() + timeout
        fh = None
        owner: tuple[int, int] | None = None
        while True:
            try:
                fh = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                st = os.fstat(fh)
                owner = (st.st_dev, st.st_ino)
                break
            except (FileExistsError, PermissionError):
                # Windows raises PermissionError while a concurrent unlink is delete-pending.
                # Also reclaim a lock abandoned by a crashed process. Reclaim renames the stale
                # lock aside (atomic) instead of unlinking the path: unlinking let a second
                # process delete the live holder's lock after a reclaim, putting three
                # processes in the critical section at once.
                try:
                    if time.time() - lock_path.stat().st_mtime > 30:
                        stale = self.root / f".lock.stale.{os.getpid()}.{time.time_ns()}"
                        os.replace(lock_path, stale)
                        stale.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Unbloat vault lock timeout at {lock_path}")
                time.sleep(0.02)
        self._lock_state.depth = 1
        try:
            yield
        finally:
            self._lock_state.depth = 0
            if fh is not None:
                os.close(fh)
            try:
                cur = lock_path.stat()
                # Only release the lock file this acquisition created. If a stale-reclaim
                # renamed it away and someone else owns the path now, leave theirs alone.
                if owner is None or (cur.st_dev, cur.st_ino) == owner:
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    @contextmanager
    def _ledger_update(self) -> Iterator[dict[str, Any]]:
        """Read-modify-write the ledger atomically under the vault lock."""
        with self._write_lock():
            ledger = self._load_ledger()
            yield ledger
            self._save_ledger(ledger)

    def _default_ledger(self) -> dict[str, Any]:
        now = self._clock()
        return {
            "schema_version": VAULT_SCHEMA_VERSION,
            "created_at": now,
            "last_turn_at": now,
            "last_api_call_at": 0.0,
            "tokenizer": tokenizer_backend(),
            "folds_count": 0,
            "cached_ref_folds": 0,
            "unfolds_count": 0,
            "searches_count": 0,
            "raw_tokens_ingested": 0,
            "folded_tokens_emitted": 0,
            "delta_folds_count": 0,
            "unfold_tokens_spent": 0,
            "search_tokens_spent": 0,
            "board_updates": 0,
            "board_tokens_avoided": 0,
            "board_tokens_spent": 0,
            "branches_resolved": 0,
            "branch_tokens_quarantined": 0,
            "branch_tokens_spent": 0,
        }

    def _load_ledger(self) -> dict[str, Any]:
        if not self.ledger_path.exists():
            return self._default_ledger()
        try:
            data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except Exception:
            return self._default_ledger()
        if not isinstance(data, dict):
            return self._default_ledger()
        # An older or partially written ledger must not crash every later command with
        # KeyError: fill missing counters from the defaults and keep what is on disk.
        merged = self._default_ledger()
        merged.update(data)
        return merged

    def _save_ledger(self, ledger: dict[str, Any]) -> None:
        ledger["schema_version"] = int(ledger.get("schema_version") or VAULT_SCHEMA_VERSION)
        ledger["tokenizer"] = tokenizer_backend()
        self._atomic_write(self.ledger_path, json.dumps(ledger, indent=2))

    def touch_turn(self, timestamp: float | None = None) -> None:
        """Internal: update `last_turn_at` (`timestamp` parameter is deprecated; prefer `clock=`)."""
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = timestamp if timestamp is not None else self._clock()

    # -------------------------------------------------------------------------
    # Fold 1: Ingress Lossless Accordion Folding (`fold`, `unfold`, `search`)
    # -------------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Fold 1.5: Delta digests (re-read a file that barely changed)
    # ------------------------------------------------------------------

    @property
    def _label_index_path(self) -> Path:
        return self.root / "labels.json"

    def _load_label_index(self) -> dict[str, Any]:
        try:
            return json.loads(self._label_index_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _remember_label(self, label: str, slot_id: str) -> None:
        if not label or label.startswith("branch:"):
            return
        with self._ledger_update() as ledger:  # reuse the lock; index write is cheap
            index = self._load_label_index()
            index[label] = {"slot_id": slot_id, "updated_at": ledger.get("last_turn_at", self._clock())}
            self._atomic_write(self._label_index_path, json.dumps(index))

    def _previous_slot_for_label(self, label: str) -> dict[str, Any] | None:
        entry = self._load_label_index().get(label)
        if not entry:
            return None
        path = self.slots_dir / f"{entry.get('slot_id', '')}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    @staticmethod
    def _delta_outline(prev_lines: list[str], new_lines: list[str], prev_slot: str, max_items: int = 12) -> tuple[str, int, int]:
        """Return (outline_block, changed_line_count, unchanged_line_count).

        A re-read of a 900-line file where 4 lines moved should not pay for a 900-line
        outline: content addressing already knows the old body, so the digest only has to
        describe what changed and point at the spans that did not.
        """
        changed = 0
        unchanged = 0
        n_spans = 0
        spans: list[str] = []
        for tag, i1, i2, j1, j2 in _diff_opcodes(prev_lines, new_lines):
            if tag == "equal":
                unchanged += i2 - i1
                continue
            n_spans += 1
            added = j2 - j1      # lines present in the NEW text
            removed = i2 - i1    # lines that existed only in the PREVIOUS text
            changed += added + removed
            if len(spans) < max_items and (added or removed):
                if added and j1 < len(new_lines):
                    sample = new_lines[j1].strip()[:88]
                    span_start, span_end = j1 + 1, max(j1 + 1, j2)
                else:  # pure deletion: nothing on the new side, point at the gap
                    sample = f"- {prev_lines[i1].strip()[:86]}" if i1 < len(prev_lines) else ""
                    span_start = min(max(1, j1), max(1, len(new_lines)))
                    span_end = span_start
                spans.append(
                    f"  [L{span_start}-L{span_end}] {tag} +{added}/-{removed} lines | {sample}"
                )
        if not spans:
            return "", 0, unchanged
        head = (
            f"Changed vs `{prev_slot}` ({changed} line edits, {unchanged} unchanged):"
        )
        if n_spans > len(spans):
            spans.append(f"  ... (+{n_spans - len(spans)} more changed spans not listed)")
        return "\n".join([head, *spans]), changed, unchanged

    @staticmethod
    def _split_lines_exact(content: str) -> tuple[list[str], bool]:
        """Split `content` strictly on '\\n' so Unicode separators (U+2028/U+0085),
        CRLF ('\\r\\n'), and trailing newlines survive byte-for-byte on `restore()`."""
        has_trailing_newline = content.endswith("\n")
        core = content[:-1] if has_trailing_newline else content
        if core == "" and not has_trailing_newline:
            return [], False
        return core.split("\n"), has_trailing_newline

    @staticmethod
    def _display_line(line: str) -> str:
        """Strip a single trailing '\\r' when displaying CRLF lines in unfold/search."""
        return line[:-1] if line.endswith("\r") else line

    @staticmethod
    def _capped_line(line: str) -> str:
        """Display a stored line, capped like `unfold` does.

        `unfold_ranges` used to display raw lines, so a batch request could dump a
        10 MB single-line JSON blob while `unfold` capped it at MAX_UNFOLD_LINE_CHARS.
        """
        shown = UnbloatVault._display_line(line)
        if len(shown) > MAX_UNFOLD_LINE_CHARS:
            return f"{shown[:MAX_UNFOLD_LINE_CHARS]}... [{len(shown)} chars; use unfold with char range]"
        return shown

    @staticmethod
    def _read_bounded_file(file_path: str | Path, max_bytes: int = MAX_FOLD_BYTES) -> tuple[str, Path]:
        """Read a UTF-8 text file after checking existence and byte ceiling on disk."""
        fp = Path(file_path).expanduser()
        if not fp.exists():
            raise FileNotFoundError(f"File not found: {file_path}")
        if not fp.is_file():
            raise IsADirectoryError(f"Expected a file path, got: {file_path}")
        size = fp.stat().st_size
        if size > max_bytes:
            raise ContentTooLargeError(
                f"File '{fp.name}' is {size / 1048576:.1f} MiB, above the {max_bytes // 1048576} MiB fold "
                "ceiling. Split it (e.g. `unbloat run -- head -n 50000 file.log`) or raise MAX_FOLD_BYTES."
            )
        return fp.read_bytes().decode("utf-8", errors="replace"), fp

    @staticmethod
    def _scan_lines(lines: list[str], query: str, pattern: re.Pattern[str]) -> tuple[dict[int, int], bool]:
        """Find the first match on every line within MAX_SEARCH_SECONDS.

        Returns `({line_index: match_start}, timed_out)`. Checking the clock between lines cannot
        interrupt a match in progress, and `.*a.*b` on one 16 KB line runs for minutes. When the
        worst case of any line is that expensive, the scan moves to a process that can be killed.
        """
        started = time.monotonic()
        query_lower = query.lower()
        keep_cr = "\r" in query or "\\r" in query
        exponent = _backtracking_degree(pattern.pattern) + 1
        hits: dict[int, int] = {}
        regex_lines: list[tuple[int, str]] = []
        for i, ln in enumerate(lines):
            # Drop the '\r' of a CRLF line so `ERROR$` matches it.
            shown = ln if keep_cr else UnbloatVault._display_line(ln)
            if len(shown) > MAX_REGEX_LINE_CHARS:
                pos = shown.lower().find(query_lower)
                if pos >= 0:
                    hits[i] = pos
            else:
                regex_lines.append((i, shown))

        longest = max((len(ln) for _, ln in regex_lines), default=0)
        if exponent > 1 and longest**exponent > MAX_INPROCESS_REGEX_STEPS:
            budget = MAX_SEARCH_SECONDS - (time.monotonic() - started)
            outcome = _search_in_worker(pattern.pattern, regex_lines, budget)
            if outcome is not None:
                hits.update(outcome[0])
                return hits, outcome[1]
            # No interpreter to isolate the match in: search the costly lines literally.
            pos_by_line = {i: ln.lower().find(query_lower) for i, ln in regex_lines if len(ln) ** exponent > MAX_INPROCESS_REGEX_STEPS}
            hits.update({i: pos for i, pos in pos_by_line.items() if pos >= 0})
            regex_lines = [(i, ln) for i, ln in regex_lines if i not in pos_by_line]

        for i, ln in regex_lines:
            found = pattern.search(ln)
            if found:
                hits[i] = found.start()
            if time.monotonic() - started > MAX_SEARCH_SECONDS:
                return hits, True
        return hits, False

    @staticmethod
    def _match_windows(
        lines: list[str],
        query: str,
        context_lines: int = 2,
        max_matches: int = 12,
        max_lines: int | None = None,
    ) -> tuple[list[int], list[str], bool, bool]:
        """Return (hit_indices, rendered_blocks, timed_out, lines_capped) with a ReDoS wall-clock guard."""
        n_lines = len(lines)
        if len(query) > 500:
            raise InvalidPatternError("Search query longer than 500 characters; narrow the pattern.")
        if _has_nested_quantifier(query):
            raise InvalidPatternError(
                "Search query nests a quantifier or alternation inside a repeated group "
                "(for example `(a+)+` or `(a|aa)+`), which can backtrack for minutes in Python's "
                "regex engine. Drop the outer quantifier, or search for a literal substring."
            )
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)

        # line index -> offset of the first match. Rendering reuses it instead of matching again,
        # so a context line that was never scanned cannot stall the reply after the deadline.
        hits, timed_out = UnbloatVault._scan_lines(lines, query, pattern)
        hit_indices = sorted(hits)

        if not hit_indices:
            return hit_indices, [], timed_out, False

        shown = hit_indices[:max_matches]
        windows: list[tuple[int, int]] = []
        for idx in shown:
            ws = max(0, idx - context_lines)
            we = min(n_lines - 1, idx + context_lines)
            if windows and ws <= windows[-1][1] + 1:
                windows[-1] = (windows[-1][0], max(windows[-1][1], we))
            else:
                windows.append((ws, we))

        blocks: list[str] = []
        emitted = 0
        lines_capped = False
        for ws, we in windows:
            if max_lines is not None and emitted >= max_lines:
                lines_capped = True
                break
            chunk: list[str] = []
            for k in range(ws, we + 1):
                if max_lines is not None and emitted >= max_lines:
                    lines_capped = True
                    break
                ln_raw = UnbloatVault._display_line(lines[k])
                match_pos = hits.get(k)
                if len(ln_raw) > MAX_SEARCH_LINE_CHARS:
                    if match_pos is not None:
                        c0 = max(0, match_pos - MAX_SEARCH_LINE_CHARS // 2)
                        c1 = min(len(ln_raw), c0 + MAX_SEARCH_LINE_CHARS)
                        prefix = "..." if c0 > 0 else ""
                        suffix = "..." if c1 < len(ln_raw) else ""
                        ln_show = f"{prefix}{ln_raw[c0:c1]}{suffix} [chars {c0}-{c1} of {len(ln_raw)}]"
                    else:
                        ln_show = f"{ln_raw[:MAX_SEARCH_LINE_CHARS]}... [{len(ln_raw)} chars]"
                else:
                    ln_show = ln_raw
                chunk.append(f"{' ' if match_pos is None else '>'}L{k + 1}: {ln_show}")
                emitted += 1
            if chunk:
                blocks.append("\n".join(chunk))

        return hit_indices, blocks, timed_out, lines_capped

    @staticmethod
    def _validate_preserve_fields(fields: list[str]) -> list[str]:
        if len(fields) > 32:
            raise InvalidPatternError(f"Too many preserve_fields ({len(fields)} > 32).")
        cleaned: list[str] = []
        for raw_f in fields:
            if not isinstance(raw_f, str) or not raw_f.strip():
                continue
            name = raw_f.strip()
            if len(name) > 128:
                raise InvalidPatternError("Preserve field name longer than 128 characters.")
            cleaned.append(name)
        return cleaned

    @staticmethod
    def _validate_preserve_patterns(patterns: list[str]) -> list[tuple[str, re.Pattern[str]]]:
        if len(patterns) > 32:
            raise InvalidPatternError(f"Too many preserve_patterns ({len(patterns)} > 32).")
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for raw_pat in patterns:
            if not isinstance(raw_pat, str) or not raw_pat.strip():
                continue
            pat = raw_pat.strip()
            if len(pat) > 500:
                raise InvalidPatternError("Preserve pattern longer than 500 characters; narrow the pattern.")
            if _has_nested_quantifier(pat):
                raise InvalidPatternError(
                    "Preserve pattern nests a quantifier or alternation inside a repeated group "
                    "(for example `(a+)+` or `(a|aa)+`), which can backtrack for minutes in Python's "
                    "regex engine. Rewrite it without nested repeats."
                )
            try:
                rx = re.compile(pat)
            except re.error as exc:
                raise InvalidPatternError(f"Invalid preserve pattern {pat!r}: {exc}") from exc
            compiled.append((pat, rx))
        return compiled

    @staticmethod
    def _extract_preserved_patterns(
        lines: list[str],
        compiled: list[tuple[str, re.Pattern[str]]],
        max_items: int = 32,
        max_value_chars: int = 512,
    ) -> list[str]:
        """Extract verbatim matched values (with `[L...]` anchors) under the search time budget."""
        if not compiled or max_items <= 0 or max_value_chars <= 0:
            return []
        deadline = time.monotonic() + MAX_SEARCH_SECONDS
        seen: set[str] = set()
        hits: list[tuple[int, str]] = []
        capped = False
        timed_out = False

        for pat, rx in compiled:
            degree = _backtracking_degree(pat)
            has_unbounded = _has_unbounded_repeat(pat)
            if not has_unbounded and degree == 0:
                line_cap = MAX_REGEX_LINE_CHARS
            elif degree <= 1:
                line_cap = MAX_PRESERVE_UNBOUNDED_LINE_CHARS
            else:
                exponent = degree + 1
                line_cap = min(
                    MAX_PRESERVE_UNBOUNDED_LINE_CHARS,
                    max(256, int((MAX_INPROCESS_REGEX_STEPS // 5) ** (1.0 / exponent))),
                )
            for idx, ln in enumerate(lines, start=1):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                # Fixed/bounded patterns (e.g. `0x[0-9a-fA-F]{64}`) scan up to 64 KiB per line,
                # while unbounded repeats (`a.*b`) cap to MAX_PRESERVE_UNBOUNDED_LINE_CHARS (or
                # tighter for multi-repeat patterns) so CPython 3.10 never hits 2B-step O(n^2) scans.
                scan_ln = ln[:line_cap]
                for m in rx.finditer(scan_ln):
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    val = m.group(0)
                    if not val:
                        continue
                    if len(val) > max_value_chars:
                        val = val[:max_value_chars] + f"...({len(m.group(0))} chars)"
                    if val in seen:
                        continue
                    if len(hits) >= max_items:
                        capped = True
                        break
                    seen.add(val)
                    hits.append((idx, val))
                if capped:
                    break
            if capped or timed_out:
                break

        if not hits:
            return []
        out = ["Preserved Values:"]
        for anchor, val in hits:
            out.append(f"  [L{anchor}] {val}")
        if capped:
            out.append(f"  ... (capped at {max_items} preserved values)")
        elif timed_out:
            out.append("  ... (partial: preserve pattern time budget reached)")
        return out

    def fold_file(
        self,
        path: str | Path,
        *,
        label: str | None = None,
        max_outline_items: int = 26,
        timestamp: float | None = None,
        budget_tokens: int | None = None,
        focus: str | None = None,
        focus_context: int = 3,
        focus_max_lines: int = DEFAULT_FOCUS_MAX_LINES,
        redact_secrets: bool | None = None,
        preserve_fields: list[str] | None = None,
        preserve_patterns: list[str] | None = None,
    ) -> FoldResult:
        """Read a file directly from disk and fold it so raw bytes never enter tool-call arguments."""
        content, fp = self._read_bounded_file(path)
        return self.fold(
            content=content,
            label=label or fp.name,
            max_outline_items=max_outline_items,
            timestamp=timestamp,
            budget_tokens=budget_tokens,
            focus=focus,
            focus_context=focus_context,
            focus_max_lines=focus_max_lines,
            redact_secrets=redact_secrets,
            preserve_fields=preserve_fields,
            preserve_patterns=preserve_patterns,
        )

    def fold(
        self,
        content: str,
        *,
        label: str = "payload",
        max_outline_items: int = 26,
        timestamp: float | None = None,
        budget_tokens: int | None = None,
        focus: str | None = None,
        focus_context: int = 3,
        focus_max_lines: int = DEFAULT_FOCUS_MAX_LINES,
        redact_secrets: bool | None = None,
        allow_cached_ref: bool = True,
        preserve_fields: list[str] | None = None,
        preserve_patterns: list[str] | None = None,
    ) -> FoldResult:
        """Fold `content` into a lossless vault slot and return a line-indexed structural map.

        Note: `timestamp` is deprecated in 0.9.20; inject `clock=` into `UnbloatVault` instead.
        """
        now = timestamp if timestamp is not None else self._clock()
        merged_fields: list[str] = list(dict.fromkeys([*self.default_preserve_fields, *(preserve_fields or [])]))
        merged_patterns: list[str] = list(dict.fromkeys([*self.default_preserve_patterns, *(preserve_patterns or [])]))
        valid_fields = self._validate_preserve_fields(merged_fields) if merged_fields else None
        compiled_preserve = self._validate_preserve_patterns(merged_patterns) if merged_patterns else []
        budget_tokens = budget_tokens if budget_tokens is not None else self.default_budget_tokens
        if not content:
            return FoldResult(
                slot_id="inline",
                folded=False,
                content_type="inline",
                line_count=0,
                raw_tokens=0,
                emitted_tokens=0,
                saved_tokens=0,
                deduplicated=False,
                rendered=content,
            )
        n_bytes = len(content.encode("utf-8", errors="replace"))
        if n_bytes > MAX_FOLD_BYTES:
            raise ContentTooLargeError(
                f"Payload is {n_bytes / 1048576:.1f} MiB, above the {MAX_FOLD_BYTES // 1048576} MiB fold "
                "ceiling. Split it (e.g. `unbloat run -- head -n 50000 file.log`) or raise MAX_FOLD_BYTES."
            )
        do_redact = self.redact_secrets if redact_secrets is None else bool(redact_secrets)
        redacted_count = 0
        if do_redact:
            content, redacted_count = redact_secrets_text(content)
            # `unbloat run` uses the command line as the label, and labels are written to disk
            # and echoed in every digest.
            label, _ = redact_secrets_text(label)

        raw_tokens = count_tokens(content)
        raw_lines, has_trailing_newline = self._split_lines_exact(content)
        raw_n_lines = len(raw_lines)

        # Small payloads pass through untouched; NEVER skip bulky <=12-line payloads
        # (such as minified JSON or single-line API/MCP responses).
        short_line_token_cap = max(self.min_fold_tokens * 2, 240)
        if raw_tokens <= self.min_fold_tokens or (raw_n_lines <= 12 and raw_tokens <= short_line_token_cap):
            with self._ledger_update() as ledger:
                ledger["last_turn_at"] = now
            return FoldResult(
                slot_id="inline",
                folded=False,
                content_type="inline",
                line_count=raw_n_lines,
                raw_tokens=raw_tokens,
                emitted_tokens=raw_tokens,
                saved_tokens=0,
                deduplicated=False,
                rendered=content,
            )

        # Minified JSON (<=3 lines): pretty-print for structural digest/unfold/search while
        # keeping exact `raw_content` on disk so `restore()` stays 100% byte-identical.
        minified_pretty = False
        digest_text = content
        lines = raw_lines
        n_lines = raw_n_lines
        if raw_n_lines <= 3 and content.lstrip().startswith(("{", "[")):
            try:
                pretty_lines = pretty_json_verbatim(content).split("\n")
                if len(pretty_lines) > raw_n_lines:
                    minified_pretty = True
                    digest_text = "\n".join(pretty_lines)
                    lines = pretty_lines
                    n_lines = len(lines)
            except Exception:
                pass

        sha = hashlib.sha256(content.encode("utf-8", errors="surrogatepass")).hexdigest()
        slot_id = f"s_{sha[:12]}"
        slot_path = self.slots_dir / f"{slot_id}.json"
        dedup = slot_path.exists()

        digest = build_structural_digest(
            digest_text,
            source_hint=label,
            max_outline_items=max_outline_items,
            preserve_fields=valid_fields,
        )
        # Always run pattern preservation on the post-redaction `digest_text` lines so
        # `--redact` + `--preserve-pattern` can never leak a secret.
        redacted_digest_lines = digest_text.splitlines()
        preserved_pattern_lines = (
            self._extract_preserved_patterns(redacted_digest_lines, compiled_preserve)
            if compiled_preserve
            else []
        )

        if dedup and allow_cached_ref and not valid_fields and not compiled_preserve:
            header = (
                f"[UNBLOAT:{slot_id} (cached-ref) | label={label} | type={digest.content_type} "
                f"| {n_lines} lines | {raw_tokens} raw tok]"
            )
            body = (
                f"{header}\n"
                f"Cached in `{slot_id}` — `unbloat unfold {slot_id} <start>-<end>` "
                f"| `unbloat search {slot_id} \"<q>\"`"
            )
        else:
            # Candidate 1: full structural outline (optionally shrunk to a token budget).
            def _full_body(items: int, p_items: int = 32, p_chars: int = 512) -> str:
                use_default = items >= max_outline_items and p_items == 32 and p_chars == 512
                d = (
                    digest
                    if use_default
                    else build_structural_digest(
                        digest_text,
                        source_hint=label,
                        max_outline_items=items,
                        preserve_fields=valid_fields if p_items > 0 else None,
                        preserve_max_items=p_items,
                        preserve_max_value_chars=p_chars,
                    )
                )
                p_lines = (
                    preserved_pattern_lines
                    if use_default
                    else (
                        self._extract_preserved_patterns(
                            redacted_digest_lines,
                            compiled_preserve,
                            max_items=p_items,
                            max_value_chars=p_chars,
                        )
                        if (compiled_preserve and p_items > 0)
                        else []
                    )
                )
                summary = [*d.summary_lines, *p_lines] if p_lines else d.summary_lines
                return (
                    f"[UNBLOAT:{slot_id} | label={label} | type={digest.content_type} | {n_lines} lines]\n"
                    + "\n".join(summary)
                    + f"\nRecall: `unbloat unfold {slot_id} <start>-<end>` "
                    + f"| `unbloat search {slot_id} \"<q>\"`"
                )

            candidates: list[str] = [_full_body(max_outline_items)]
            if budget_tokens and count_tokens(candidates[0]) > budget_tokens:
                fitted = False
                if valid_fields or compiled_preserve:
                    for p_items, p_chars in ((16, 256), (8, 128), (4, 96), (0, 0)):
                        cand = _full_body(max_outline_items, p_items=p_items, p_chars=p_chars)
                        candidates[0] = cand
                        if count_tokens(cand) <= budget_tokens:
                            fitted = True
                            break
                if not fitted:
                    p_i = 0 if (valid_fields or compiled_preserve) else 32
                    p_c = 0 if (valid_fields or compiled_preserve) else 512
                    ladder = [i for i in (13, 7, 3, 1, 0) if i < max_outline_items]
                    for items in ladder:
                        cand = _full_body(items, p_items=p_i, p_chars=p_c)
                        if count_tokens(cand) <= budget_tokens:
                            candidates[0] = cand
                            break
                    else:
                        candidates[0] = _full_body(0, p_items=p_i, p_chars=p_c)
                if count_tokens(candidates[0]) > budget_tokens:
                    # The header + recall footer is the irreducible floor; say so instead of lying.
                    candidates[0] = candidates[0].replace(
                        f"| {n_lines} lines]",
                        f"| {n_lines} lines | budget {budget_tokens} exceeded: floor is "
                        f"{count_tokens(candidates[0])} tok]",
                        1,
                    )

            # Candidate 2: delta digest — the payload is mostly a re-read of a known slot.
            prev_slot = self._previous_slot_for_label(label)
            if prev_slot and prev_slot.get("lines") and prev_slot.get("slot_id") != slot_id:
                delta_block, changed, unchanged = self._delta_outline(
                    prev_slot["lines"], lines, prev_slot["slot_id"]
                )
                if delta_block and unchanged >= 0.5 * max(1, n_lines) and changed:
                    candidates.append(
                        f"[UNBLOAT:{slot_id} | label={label} | type={digest.content_type} | {n_lines} lines]\n"
                        f"{delta_block}\n"
                        f"Unchanged lines are already indexed in `{prev_slot['slot_id']}`; new/changed lines "
                        f"live in `{slot_id}`. Unfold either slot with `unbloat unfold <slot> <start>-<end>`."
                    )

            body = min(candidates, key=count_tokens)
            if budget_tokens:
                budgeted = [c for c in candidates if count_tokens(c) <= budget_tokens]
                body = budgeted[0] if budgeted else min(candidates, key=count_tokens)

        emitted_tokens = count_tokens(body)
        # Safety check: if structural map is somehow not smaller than raw, return raw inline
        # WITHOUT persisting a slot that would only ever be a duplicate.
        if emitted_tokens >= raw_tokens:
            with self._ledger_update() as ledger:
                ledger["last_turn_at"] = now
            return FoldResult(
                slot_id="inline",
                folded=False,
                content_type=digest.content_type,
                line_count=n_lines,
                raw_tokens=raw_tokens,
                emitted_tokens=raw_tokens,
                saved_tokens=0,
                deduplicated=False,
                rendered=content,
            )

        saved = raw_tokens - emitted_tokens
        pct = (saved / raw_tokens) * 100.0 if raw_tokens else 0.0
        final_rendered = body.replace(
            f"| {n_lines} lines]",
            f"| {n_lines} lines | {raw_tokens} -> {emitted_tokens} tok (-{pct:.1f}%)]",
            1,
        )

        # Optional single-shot focus slice: inline top matching verbatim lines right inside
        # the fold reply to avoid a second unfold round-trip when the target is already known.
        if focus and focus.strip():
            hits, blocks, timed_out, capped = self._match_windows(
                lines,
                focus.strip(),
                context_lines=max(0, focus_context),
                max_matches=8,
                max_lines=max(1, min(focus_max_lines, MAX_UNFOLD_LINES)),
            )
            if hits and blocks:
                suffix = " (capped)" if capped else ""
                if timed_out:
                    suffix += " (partial: timeout)"
                focus_block = (
                    f"\n[UNBLOAT:FOCUS {slot_id} | query={focus.strip()!r} | {len(hits)} matches{suffix}]\n"
                    + "\n---\n".join(blocks)
                )
            else:
                focus_block = f"\n[UNBLOAT:FOCUS {slot_id} | query={focus.strip()!r} | 0 matches]"
            candidate_with_focus = final_rendered + focus_block
            if count_tokens(candidate_with_focus) < raw_tokens:
                final_rendered = candidate_with_focus

        emitted_tokens = count_tokens(final_rendered)
        saved = max(0, raw_tokens - emitted_tokens)
        # The header was rendered before the optional focus slice was appended, so it
        # reported a token count the user never received. Re-stamp it with the real one.
        if focus and focus.strip():
            pct_final = (saved / raw_tokens) * 100.0 if raw_tokens else 0.0
            final_rendered = re.sub(
                r"\| \d+ lines \| \d+ -> \d+ tok \(-[\d.]+%\)\]",
                f"| {n_lines} lines | {raw_tokens} -> {emitted_tokens} tok (-{pct_final:.1f}%)]",
                final_rendered,
                count=1,
            )

        with self._write_lock():
            if not dedup or not slot_path.exists():
                record: dict[str, Any] = {
                    "schema_version": VAULT_SCHEMA_VERSION,
                    "slot_id": slot_id,
                    "label": label,
                    "sha256": sha,
                    "content_type": digest.content_type,
                    "created_at": now,
                    "line_count": n_lines,
                    "raw_tokens": raw_tokens,
                    "has_trailing_newline": has_trailing_newline,
                    "lines": lines,
                }
                if minified_pretty:
                    record["minified_pretty"] = True
                    record["raw_content"] = content
                if redacted_count:
                    record["redacted_secrets"] = redacted_count
                self._atomic_write_json(slot_path, record)
            else:
                try:
                    os.utime(slot_path, None)
                except OSError:
                    pass

        auto_pruned = 0
        if not dedup and self.max_vault_bytes > 0:
            total_bytes = sum(
                p.stat().st_size for p in self.slots_dir.glob("s_*.json") if p.exists()
            )
            if total_bytes > self.max_vault_bytes:
                pr = self.prune(max_bytes=self.max_vault_bytes, exclude_slot_ids={slot_id})
                auto_pruned = int(pr["slots_removed"])

        is_cached_ref = bool(dedup and allow_cached_ref)
        self._remember_label(label, slot_id)
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = now
            ledger["folds_count"] += 1
            if is_cached_ref:
                ledger["cached_ref_folds"] = int(ledger.get("cached_ref_folds", 0)) + 1
            else:
                ledger["raw_tokens_ingested"] += raw_tokens
            ledger["folded_tokens_emitted"] += emitted_tokens
            if auto_pruned:
                ledger["auto_pruned_slots"] = int(ledger.get("auto_pruned_slots", 0)) + auto_pruned
            if body.startswith(f"[UNBLOAT:{slot_id} |") and "Changed vs" in body:
                ledger["delta_folds_count"] = int(ledger.get("delta_folds_count", 0)) + 1

        return FoldResult(
            slot_id=slot_id,
            folded=True,
            content_type=digest.content_type,
            line_count=n_lines,
            raw_tokens=raw_tokens,
            emitted_tokens=emitted_tokens,
            saved_tokens=saved,
            deduplicated=dedup,
            rendered=final_rendered,
            auto_pruned=auto_pruned,
        )

    def unfold(
        self,
        slot_id: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        timestamp: float | None = None,
        max_lines: int = MAX_UNFOLD_LINES,
        char_start: int | None = None,
        char_end: int | None = None,
    ) -> str:
        """Retrieve exact 1-based verbatim lines (or character slice on long lines) from a slot."""
        if isinstance(max_lines, bool) or int(max_lines) < 1:
            raise UnbloatError("`max_lines` must be an integer >= 1.")
        max_lines = int(max_lines)
        slot = self._read_slot(slot_id)
        lines: list[str] = slot["lines"]
        n_lines = len(lines)

        s = max(1, start_line)
        e = min(n_lines, end_line if end_line is not None else min(n_lines, s + 79))
        if s > e:
            s = max(1, min(s, n_lines))
            e = s
        truncated = False
        if max_lines and e - s + 1 > max_lines:
            e = s + max_lines - 1
            truncated = True

        char_notes: list[str] = []
        sliced: list[str] = []
        for idx in range(s, e + 1):
            ln = self._display_line(lines[idx - 1])
            if char_start is not None or char_end is not None:
                cs = max(0, int(char_start or 0))
                ce = min(len(ln), int(char_end)) if char_end is not None else min(len(ln), cs + MAX_UNFOLD_LINE_CHARS)
                if ce < cs:
                    ce = cs
                sliced.append(f"L{idx}[{cs}:{ce}/{len(ln)}]: {ln[cs:ce]}")
            elif len(ln) > MAX_UNFOLD_LINE_CHARS:
                sliced.append(f"L{idx}[0:{MAX_UNFOLD_LINE_CHARS}/{len(ln)}]: {ln[:MAX_UNFOLD_LINE_CHARS]}")
                char_notes.append(
                    f"[L{idx} has {len(ln)} chars; page with char_start={MAX_UNFOLD_LINE_CHARS} char_end={min(len(ln), MAX_UNFOLD_LINE_CHARS * 2)}]"
                )
            else:
                sliced.append(f"L{idx}: {ln}")

        footer = (
            f"\n[truncated at {max_lines} lines: continue with `unbloat unfold {slot_id} {e + 1}-{min(n_lines, e + max_lines)}`]"
            if truncated
            else ""
        )
        if char_notes:
            footer += "\n" + "\n".join(char_notes[:4])
        out = (
            f"[UNBLOAT:UNFOLD {slot_id} ({slot['label']}) | L{s}-L{e} of {n_lines}]\n"
            + "\n".join(sliced)
            + footer
        )

        spent = count_tokens(out)
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = timestamp if timestamp is not None else self._clock()
            ledger["unfolds_count"] += 1
            ledger["unfold_tokens_spent"] += spent
        return out

    def unfold_ranges(
        self,
        slot_id: str,
        ranges: list[tuple[int, int | None]],
        *,
        timestamp: float | None = None,
        max_lines: int = MAX_UNFOLD_LINES,
    ) -> str:
        """Retrieve multiple non-contiguous 1-based line ranges in a single call (bounded by max_lines)."""
        if isinstance(max_lines, bool) or int(max_lines) < 1:
            raise UnbloatError("`max_lines` must be an integer >= 1.")
        max_lines = int(max_lines)
        if not ranges:
            raise UnbloatError("Provide at least one (start_line, end_line) range.")
        if len(ranges) == 1:
            return self.unfold(
                slot_id,
                start_line=ranges[0][0],
                end_line=ranges[0][1],
                timestamp=timestamp,
                max_lines=max_lines,
            )

        slot = self._read_slot(slot_id)
        lines: list[str] = slot["lines"]
        n_lines = len(lines)

        # Normalize, sort, and merge overlapping/adjacent intervals.
        norm: list[tuple[int, int]] = []
        for raw_s, raw_e in ranges:
            s = max(1, int(raw_s))
            e = min(n_lines, int(raw_e) if raw_e is not None else min(n_lines, s + 79))
            if s > e:
                s = max(1, min(s, n_lines))
                e = s
            norm.append((s, e))
        norm.sort()
        merged: list[tuple[int, int]] = []
        for s, e in norm:
            if merged and s <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))

        blocks: list[str] = []
        total_emitted = 0
        truncated = False
        shown_spans: list[str] = []
        for s, e in merged:
            if max_lines and total_emitted >= max_lines:
                truncated = True
                break
            rem = (max_lines - total_emitted) if max_lines else (e - s + 1)
            eff_e = min(e, s + rem - 1)
            if eff_e < e:
                truncated = True
            blocks.append(
                "\n".join(f"L{idx}: {self._capped_line(lines[idx - 1])}" for idx in range(s, eff_e + 1))
            )
            shown_spans.append(f"L{s}-L{eff_e}")
            total_emitted += eff_e - s + 1

        footer = f"\n[truncated at {max_lines} total lines across batch]" if truncated else ""
        out = (
            f"[UNBLOAT:UNFOLD {slot_id} ({slot['label']}) | {', '.join(shown_spans)} of {n_lines}]\n"
            + "\n---\n".join(blocks)
            + footer
        )
        spent = count_tokens(out)
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = timestamp if timestamp is not None else self._clock()
            ledger["unfolds_count"] += 1
            ledger["unfold_tokens_spent"] += spent
        return out

    def restore(self, slot_id: str) -> str:
        """Reconstruct the exact original UTF-8 text of a vaulted slot (byte-for-byte
        preserving minified JSON, CRLF, trailing newline, and Unicode separators).

        Caveat: a slot folded with secret redaction enabled stores the redacted text, so
        restore returns that redacted text, not the original secrets.
        """
        slot = self._read_slot(slot_id)
        if "raw_content" in slot:
            return str(slot["raw_content"])
        lines: list[str] = slot["lines"]
        trailing = "\n" if slot.get("has_trailing_newline", False) else ""
        return "\n".join(lines) + trailing

    def search(
        self,
        slot_id: str,
        query: str,
        *,
        context_lines: int = 2,
        max_matches: int = 12,
        timestamp: float | None = None,
    ) -> str:
        """Search verbatim content inside a slot (regex or case-insensitive substring)."""
        if isinstance(max_matches, bool) or int(max_matches) < 1:
            raise UnbloatError("`max_matches` must be an integer >= 1.")
        max_matches = int(max_matches)
        slot = self._read_slot(slot_id)
        lines: list[str] = slot["lines"]
        n_lines = len(lines)

        hit_indices, blocks, timed_out, _ = self._match_windows(
            lines, query, context_lines=context_lines, max_matches=max_matches
        )

        timeout_note = ""
        if timed_out:
            timeout_note = (
                f"\n[search stopped after {MAX_SEARCH_SECONDS:.1f}s on a pathological pattern; "
                f"partial results only — simplify the regex or narrow the slot]"
            )
        if not hit_indices:
            out = f"[UNBLOAT:SEARCH {slot_id} | query={query!r} | 0 matches across {n_lines} lines]"
        else:
            more = (
                f"\n... (+{len(hit_indices) - max_matches} additional matches omitted)"
                if len(hit_indices) > max_matches
                else ""
            )
            out = (
                f"[UNBLOAT:SEARCH {slot_id} ({slot['label']}) | query={query!r} "
                f"| {len(hit_indices)} matches]\n"
                + "\n---\n".join(blocks)
                + more
            )

        spent = count_tokens(out + timeout_note)
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = timestamp if timestamp is not None else self._clock()
            ledger["searches_count"] += 1
            ledger["search_tokens_spent"] = int(ledger.get("search_tokens_spent", 0)) + spent
        return out + timeout_note

    def list_slots(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for p in sorted(self.slots_dir.glob("s_*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                items.append(
                    {
                        "slot_id": data["slot_id"],
                        "label": data["label"],
                        "content_type": data["content_type"],
                        "line_count": data["line_count"],
                        "raw_tokens": data["raw_tokens"],
                        "last_used_at": p.stat().st_mtime,
                    }
                )
            except Exception:
                continue
        return items

    def _read_slot(self, slot_id: str) -> dict[str, Any]:
        clean = slot_id.strip()
        if not clean.startswith("s_"):
            clean = f"s_{clean}"
        # Reject anything that is not a plain content hash: blocks `../` traversal and
        # keeps the vault directory the only place slots can come from.
        if not SLOT_ID_RE.match(clean):
            raise SlotNotFoundError(f"Invalid slot id {slot_id!r}; expected the form s_<hex> as shown in the digest.")
        path = self.slots_dir / f"{clean}.json"
        if not path.exists():
            raise SlotNotFoundError(f"Unbloat vault slot '{clean}' not found in {self.slots_dir}")
        return json.loads(path.read_text(encoding="utf-8"))

    # -------------------------------------------------------------------------
    # Fold 2: Single Living Whiteboard (`board_set`, `board_get`, `board_list`)
    # -------------------------------------------------------------------------

    def board_set_file(
        self,
        name: str,
        path: str | Path,
        *,
        note: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Update a whiteboard directly from a file on disk without re-sending the full draft in chat."""
        content, _ = self._read_bounded_file(path)
        return self.board_set(name=name, content=content, note=note, timestamp=timestamp)

    def board_patch(
        self,
        name: str,
        old_text: str,
        new_text: str,
        *,
        note: str = "",
        replace_all: bool = False,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Apply a targeted replacement atomically (the read and the write share one lock)."""
        with self._write_lock():
            return self._board_patch_unlocked(
                name=name,
                old_text=old_text,
                new_text=new_text,
                note=note,
                replace_all=replace_all,
                timestamp=timestamp,
            )

    def _board_patch_unlocked(
        self,
        name: str,
        old_text: str,
        new_text: str,
        note: str = "",
        replace_all: bool = False,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Apply a targeted text replacement to an existing whiteboard without re-sending the full draft."""
        if not old_text:
            raise UnbloatError("old_text must be non-empty for board patch.")
        slug = _slugify(name, "default")
        path = self.boards_dir / f"{slug}.json"
        if not path.exists():
            raise BoardNotFoundError(f"Whiteboard '{name}' does not exist.")
        board = json.loads(path.read_text(encoding="utf-8"))
        current = str(board["current_content"])
        count = current.count(old_text)
        if count == 0 and "\r\n" in current and "\n" in old_text and "\r" not in old_text:
            # `board_get` output does not show the '\r' of a CRLF board, so a multi-line snippet
            # copied from it can only match after adding them back.
            old_text = old_text.replace("\n", "\r\n")
            new_text = re.sub(r"\r?\n", "\r\n", new_text)
            count = current.count(old_text)
        if count == 0:
            raise UnbloatError(f"old_text not found in whiteboard '{slug}'.")
        if count > 1 and not replace_all:
            raise UnbloatError(
                f"old_text matched {count} times in whiteboard '{slug}'; include more context or pass replace_all=true."
            )
        updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
        return self._board_set_unlocked(name=slug, content=updated, note=note or "patched", timestamp=timestamp)

    def board_set(
        self,
        name: str,
        content: str,
        *,
        note: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Store or update a whiteboard atomically (lock held across read-modify-write)."""
        with self._write_lock():
            return self._board_set_unlocked(name=name, content=content, note=note, timestamp=timestamp)

    def _board_set_unlocked(
        self,
        name: str,
        content: str,
        note: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Store or update a single-version living artifact so old drafts don't stack in chat."""
        if self.redact_secrets:
            content, _ = redact_secrets_text(content)
            note, _ = redact_secrets_text(note)
        now = timestamp if timestamp is not None else self._clock()
        slug = _slugify(name, "default")
        path = self.boards_dir / f"{slug}.json"
        new_tokens = count_tokens(content)

        prev_content: str | None = None
        snapshots: dict[str, str] = {}
        if path.exists():
            board = json.loads(path.read_text(encoding="utf-8"))

            prev_content = board["current_content"]
            prev_version = int(board["version"])
            prev_tokens: int = board["current_tokens"]
            version = prev_version + 1
            snapshots = dict(board.get("snapshots") or {})
            snapshots[str(prev_version)] = prev_content
            keep_keys = sorted(snapshots.keys(), key=int)[-BOARD_SNAPSHOT_KEEP:]
            snapshots = {k: snapshots[k] for k in keep_keys}
            _, added, removed = _unified_body(prev_content, content)
            delta_summary = f"+{added}/-{removed} lines vs v{version - 1}"
            avoided_tokens = 0 if content == prev_content else prev_tokens  # No savings on identical re-writes
            history = board.get("history", [])
            history.append(
                {
                    "version": version - 1,
                    "tokens": prev_tokens,
                    "note": board.get("note", ""),
                    "archived_at": now,
                }
            )
        else:
            version = 1
            delta_summary = "initial revision"
            avoided_tokens = 0
            history = []

        record = {
            "schema_version": VAULT_SCHEMA_VERSION,
            "name": slug,
            "version": version,
            "updated_at": now,
            "note": note,
            "current_tokens": new_tokens,
            "line_count": len(content.splitlines()),
            "delta_summary": delta_summary,
            "current_content": content,
            "previous_content": prev_content,
            "snapshots": snapshots,
            "history": history[-15:],
        }
        self._atomic_write_json(path, record, indent=2)

        receipt = (
            f"[UNBLOAT:BOARD {slug} v{version} | {record['line_count']} lines "
            f"| {new_tokens} tok | {delta_summary}]"
            + (f"\nNote: {note}" if note else "")
        )

        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = now
            ledger["board_updates"] += 1
            ledger["board_tokens_avoided"] += avoided_tokens

        return {
            "name": slug,
            "version": version,
            "tokens": new_tokens,
            "avoided_tokens": avoided_tokens,
            "delta_summary": delta_summary,
            "receipt": receipt,
        }

    def board_get(self, name: str, *, since_version: int | None = None) -> str:
        slug = _slugify(name, "default")
        path = self.boards_dir / f"{slug}.json"
        if not path.exists():
            raise BoardNotFoundError(f"Whiteboard '{slug}' not found.")
        board = json.loads(path.read_text(encoding="utf-8"))
        if since_version is not None:
            rendered = self._board_delta(slug, board, int(since_version))
        else:
            rendered = (
                f"[UNBLOAT:BOARD {slug} v{board['version']} (latest) | {board['line_count']} lines]\n"
                f"{board['current_content']}"
            )
        spent = count_tokens(rendered)
        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = self._clock()
            ledger["board_tokens_spent"] = int(ledger.get("board_tokens_spent", 0)) + spent
        return rendered

    def _board_delta(self, slug: str, board: dict[str, Any], since_version: int) -> str:
        """Return only what changed since v<since_version>, up to BOARD_SNAPSHOT_KEEP versions back.

        Falls back to the full latest state when `since_version` is older than the retained
        snapshot window or when the diff itself is not smaller than the full artifact.
        """
        current = int(board["version"])
        if since_version >= current:
            return f"[UNBLOAT:BOARD {slug} v{current} | no changes since v{since_version}]"
        snapshots: dict[str, str] = dict(board.get("snapshots") or {})
        base_content = snapshots.get(str(since_version))
        if base_content is None and since_version == current - 1:
            base_content = board.get("previous_content")
        if base_content is None:
            avail = sorted(int(k) for k in snapshots.keys()) if snapshots else (
                [current - 1] if board.get("previous_content") is not None else []
            )
            avail_str = f"v{avail[0]}..v{avail[-1]}" if len(avail) > 1 else (f"v{avail[0]}" if avail else "none")
            return (
                f"[UNBLOAT:BOARD {slug} v{current} | FULL STATE (delta available for {avail_str})]\n"
                f"{board['current_content']}"
            )
        diff_lines, added, removed = _unified_body(base_content, board["current_content"])
        if not diff_lines:
            return f"[UNBLOAT:BOARD {slug} v{current} | no textual delta vs v{since_version}]"
        diff_text = "\n".join(diff_lines)
        if count_tokens(diff_text) >= count_tokens(board["current_content"]):
            return (
                f"[UNBLOAT:BOARD {slug} v{current} (latest, full state smaller than delta) "
                f"| {board['line_count']} lines]\n{board['current_content']}"
            )
        return (
            f"[UNBLOAT:BOARD {slug} v{current} | DELTA v{since_version} -> v{current} "
            f"(+{added}/-{removed} lines vs v{since_version} | full latest: board_get {slug})]\n"
            + diff_text
        )

    def list_boards(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.boards_dir.glob("*.json")):
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
                out.append(
                    {
                        "name": b["name"],
                        "version": b["version"],
                        "line_count": b["line_count"],
                        "current_tokens": b["current_tokens"],
                        "delta_summary": b["delta_summary"],
                        "note": b.get("note", ""),
                    }
                )
            except Exception:
                continue
        return out

    # -------------------------------------------------------------------------
    # Fold 3: Clean-Room Trial-and-Error Quarantine (`branch_*`)
    # -------------------------------------------------------------------------

    def branch_start(self, name: str, goal: str, timestamp: float | None = None) -> str:
        """Start (or reset) a clean-room branch, atomically."""
        with self._write_lock():
            return self._branch_start_unlocked(name=name, goal=goal, timestamp=timestamp)

    def _branch_start_unlocked(self, name: str, goal: str, timestamp: float | None = None) -> str:
        now = timestamp if timestamp is not None else self._clock()
        if self.redact_secrets:
            goal, _ = redact_secrets_text(goal)
        slug = _slugify(name, "exp")
        path = self.branches_dir / f"{slug}.json"
        record = {
            "schema_version": VAULT_SCHEMA_VERSION,
            "name": slug,
            "goal": goal,
            "status": "active",
            "started_at": now,
            "attempts": [],
            "resolution": None,
            "archive_slot_id": None,
        }
        self._atomic_write_json(path, record, indent=2)
        return f"[UNBLOAT:BRANCH {slug} STARTED | goal={goal}]"

    def branch_get(self, name: str) -> dict[str, Any]:
        """Read the stored metadata and attempts of an exploratory branch."""
        slug = _slugify(name, "exp")
        path = self.branches_dir / f"{slug}.json"
        if not path.exists():
            raise BranchNotFoundError(f"Branch '{slug}' not found.")
        return json.loads(path.read_text(encoding="utf-8"))

    def branch_note(self, name: str, attempt: str, timestamp: float | None = None) -> str:
        """Quarantine a failed attempt, atomically and with the vault's redaction policy."""
        with self._write_lock():
            return self._branch_note_unlocked(name=name, attempt=attempt, timestamp=timestamp)

    def _branch_note_unlocked(self, name: str, attempt: str, timestamp: float | None = None) -> str:
        now = timestamp if timestamp is not None else self._clock()
        if self.redact_secrets:
            attempt, _ = redact_secrets_text(attempt)
        slug = _slugify(name, "exp")
        path = self.branches_dir / f"{slug}.json"
        if not path.exists():
            self._branch_start_unlocked(slug, goal="ad-hoc exploration", timestamp=now)
        rec = json.loads(path.read_text(encoding="utf-8"))
        tok = count_tokens(attempt)
        rec["attempts"].append({"step": len(rec["attempts"]) + 1, "text": attempt, "tokens": tok, "at": now})
        self._atomic_write_json(path, rec, indent=2)
        return f"[UNBLOAT:BRANCH {slug} attempt #{len(rec['attempts'])} logged ({tok} tok quarantined)]"

    def branch_resolve(
        self,
        name: str,
        conclusion: str,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Collapse exploratory attempts into one verified conclusion, atomically."""
        with self._write_lock():
            return self._branch_resolve_unlocked(name=name, conclusion=conclusion, timestamp=timestamp)

    def _branch_resolve_unlocked(
        self,
        name: str,
        conclusion: str,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Collapse all failed exploratory attempts into a single verified conclusion."""
        now = timestamp if timestamp is not None else self._clock()
        if self.redact_secrets:
            conclusion, _ = redact_secrets_text(conclusion)
        slug = _slugify(name, "exp")
        path = self.branches_dir / f"{slug}.json"
        if not path.exists():
            self._branch_start_unlocked(slug, goal="direct resolution", timestamp=now)
        rec = json.loads(path.read_text(encoding="utf-8"))

        attempts_blob = "\n\n".join(
            f"--- Attempt #{a['step']} ---\n{a['text']}" for a in rec.get("attempts", [])
        )
        attempts_tokens = sum(int(a.get("tokens", 0)) for a in rec.get("attempts", []))

        archive_slot = None
        if attempts_blob.strip():
            # Archive raw dead-end attempts in vault without counting them twice as main-context ingest.
            sha = hashlib.sha256(attempts_blob.encode("utf-8", errors="surrogatepass")).hexdigest()
            # 12 hex chars, not 8: an 8-char prefix collides after ~77k blobs and the old code
            # silently reused whatever slot was already there, so a branch could restore
            # another branch's attempts.
            archive_slot = f"s_{sha[:12]}"
            slot_path = self.slots_dir / f"{archive_slot}.json"
            if slot_path.exists():
                try:
                    existing = json.loads(slot_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
                if existing.get("sha256") != sha:
                    raise UnbloatError(
                        f"Vault slot id collision on {archive_slot}; refusing to overwrite a "
                        "different payload. Re-run the resolve."
                    )
            else:
                lines, has_trailing_newline = self._split_lines_exact(attempts_blob)
                self._atomic_write_json(
                    slot_path,
                    {
                        "schema_version": VAULT_SCHEMA_VERSION,
                        "slot_id": archive_slot,
                        "label": f"branch:{slug}:attempts",
                        "sha256": sha,
                        "content_type": "document",
                        "created_at": now,
                        "line_count": len(lines),
                        "raw_tokens": attempts_tokens,
                        "has_trailing_newline": has_trailing_newline,
                        "lines": lines,
                    },
                )

        already_resolved = rec.get("status") == "resolved"
        rec["status"] = "resolved"
        rec["resolved_at"] = now
        rec["resolution"] = conclusion
        rec["archive_slot_id"] = archive_slot
        self._atomic_write_json(path, rec, indent=2)

        conclusion_tokens = count_tokens(conclusion)
        quarantined_net = 0 if already_resolved else max(0, attempts_tokens - conclusion_tokens)

        with self._ledger_update() as ledger:
            ledger["last_turn_at"] = now
            if not already_resolved:
                ledger["branches_resolved"] += 1
                ledger["branch_tokens_quarantined"] += quarantined_net
                ledger["branch_tokens_spent"] = int(ledger.get("branch_tokens_spent", 0)) + conclusion_tokens

        ref_note = f" | raw attempts archived in `{archive_slot}`" if archive_slot else ""
        summary = (
            f"[UNBLOAT:BRANCH {slug} RESOLVED | collapsed {len(rec['attempts'])} attempts "
            f"({attempts_tokens} -> {conclusion_tokens} tok){ref_note}]\n"
            f"Verified Conclusion: {conclusion}"
        )
        return {
            "name": slug,
            "attempts_count": len(rec["attempts"]),
            "attempts_tokens": attempts_tokens,
            "conclusion_tokens": conclusion_tokens,
            "quarantined_tokens": quarantined_net,
            "archive_slot_id": archive_slot,
            "summary": summary,
        }

    def list_branches(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.branches_dir.glob("*.json")):
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
                out.append(
                    {
                        "name": b["name"],
                        "goal": b["goal"],
                        "status": b["status"],
                        "attempts": len(b.get("attempts", [])),
                        "resolution": b.get("resolution"),
                        "archive_slot_id": b.get("archive_slot_id"),
                    }
                )
            except Exception:
                continue
        return out

    # -------------------------------------------------------------------------
    # Telemetry & Savings Summary
    # -------------------------------------------------------------------------

    def prune(
        self,
        *,
        max_age_days: float | None = None,
        keep_newest: int | None = None,
        max_bytes: int | None = None,
        dry_run: bool = False,
        exclude_slot_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Delete stale vault slots so the on-disk store cannot grow without bound.

        An unbounded vault is the failure mode that looks fine for a week and then
        eats gigabytes: every fold stores the full raw lines as JSON.
        """
        if max_age_days is None and keep_newest is None and max_bytes is None:
            raise UnbloatError("Provide max_age_days, keep_newest, and/or max_bytes; refusing to delete everything.")
        now = self._clock()
        cutoff = now - max_age_days * 86400 if max_age_days is not None else None

        with self._write_lock():
            # Slots a branch still points at are not garbage: prune used to delete the archive
            # of a resolved branch, leaving list_branches() and the handoff capsule advertising
            # a slot id that raises KeyError.
            referenced: set[str] = set()
            for branch_path in self.branches_dir.glob("*.json"):
                try:
                    branch_id = json.loads(branch_path.read_text(encoding="utf-8")).get("archive_slot_id")
                except Exception:
                    continue
                if branch_id:
                    referenced.add(str(branch_id))
            excluded = set(exclude_slot_ids or set()) | referenced

            entries: list[tuple[float, Path, int]] = []
            for path in self.slots_dir.glob("s_*.json"):
                try:
                    st = path.stat()
                    entries.append((st.st_mtime, path, st.st_size))
                except OSError:
                    continue
            entries.sort(key=lambda e: e[0])

            victims: list[tuple[float, Path, int]] = []
            if keep_newest is not None and keep_newest >= 0 and len(entries) > keep_newest:
                for entry in entries[: len(entries) - keep_newest]:
                    if entry[1].stem not in excluded:
                        victims.append(entry)
            if cutoff is not None:
                for entry in entries:
                    if entry[0] < cutoff and entry not in victims and entry[1].stem not in excluded:
                        victims.append(entry)
            if max_bytes is not None and max_bytes >= 0:
                remaining_bytes = sum(e[2] for e in entries if e not in victims)
                for entry in entries:
                    if remaining_bytes <= max_bytes:
                        break
                    if entry in victims or entry[1].stem in excluded:
                        continue
                    victims.append(entry)
                    remaining_bytes -= entry[2]

            freed = sum(v[2] for v in victims)
            labels_pruned = 0
            if not dry_run:
                for _, victim_path, _ in victims:
                    try:
                        victim_path.unlink()
                    except OSError:
                        pass
                labels_pruned = self._compact_label_index()

        return {
            "slots_before": len(entries),
            "slots_removed": len(victims),
            "slots_remaining": len(entries) - len(victims),
            "bytes_freed": freed,
            "labels_pruned": labels_pruned,
            "referenced_kept": len(referenced & {e[1].stem for e in entries}),
            "dry_run": dry_run,
        }

    def _compact_label_index(self) -> int:
        """Drop label index entries whose slot file no longer exists (caller holds the lock)."""
        if not self._label_index_path.exists():
            return 0
        index = self._load_label_index()
        if not isinstance(index, dict):
            return 0
        kept = {
            label: entry
            for label, entry in index.items()
            if isinstance(entry, dict) and (self.slots_dir / f"{entry.get('slot_id', '')}.json").exists()
        }
        removed = len(index) - len(kept)
        if removed:
            self._atomic_write(self._label_index_path, json.dumps(kept))
        return removed

    def mark_api_activity(self, timestamp: float | None = None) -> None:
        """Record that the PROVIDER was called (not just that the vault was used).

        The cache scheduler needs "when was the API last hit". Tracking only vault usage
        made a 6-minute chat with no fold look like a cold cache, so `unbloat_checkpoint`
        advised compacting into a cache that was still hot.
        """
        with self._ledger_update() as ledger:
            ledger["last_api_call_at"] = timestamp if timestamp is not None else self._clock()

    def stats(self) -> dict[str, Any]:
        ledger = self._load_ledger()
        raw_in = int(ledger["raw_tokens_ingested"])
        emitted = int(ledger["folded_tokens_emitted"])
        unfold_spent = int(ledger["unfold_tokens_spent"])
        search_spent = int(ledger.get("search_tokens_spent", 0))
        board_avoided = int(ledger["board_tokens_avoided"])
        board_spent = int(ledger.get("board_tokens_spent", 0))
        branch_quarantined = int(ledger["branch_tokens_quarantined"])
        branch_spent = int(ledger.get("branch_tokens_spent", 0))

        fold_net_saved = raw_in - (emitted + unfold_spent + search_spent)
        total_baseline_equivalent = raw_in + board_avoided + branch_quarantined + branch_spent
        total_unbloat_footprint = emitted + unfold_spent + search_spent + board_spent + branch_spent
        total_net_saved = fold_net_saved + board_avoided - board_spent + branch_quarantined
        pct_saved = (
            (total_net_saved / total_baseline_equivalent) * 100.0
            if total_baseline_equivalent > 0
            else 0.0
        )

        slot_files = sorted(self.slots_dir.glob("s_*.json"))
        vault_bytes = 0
        oldest_age_s = 0.0
        now_ts = self._clock()
        for sp in slot_files:
            try:
                st = sp.stat()
                vault_bytes += st.st_size
                oldest_age_s = max(oldest_age_s, now_ts - st.st_mtime)
            except OSError:
                continue

        return {
            "vault_dir": str(self.root),
            "tokenizer": ledger.get("tokenizer", tokenizer_backend()),
            "vault_bytes": vault_bytes,
            "oldest_slot_age_seconds": round(oldest_age_s, 1),
            "caps": {
                "max_fold_bytes": MAX_FOLD_BYTES,
                "max_unfold_lines": MAX_UNFOLD_LINES,
                "max_vault_bytes": self.max_vault_bytes,
            },
            "auto_pruned_slots": int(ledger.get("auto_pruned_slots", 0)),
            "seconds_since_last_turn": round(max(0.0, self._clock() - float(ledger["last_turn_at"])), 1),
            "last_turn_at": float(ledger["last_turn_at"]),
            "last_api_call_at": float(ledger.get("last_api_call_at") or 0.0),
            "slots_stored": len(list(self.slots_dir.glob("s_*.json"))),
            "active_boards": len(list(self.boards_dir.glob("*.json"))),
            "branches_tracked": len(list(self.branches_dir.glob("*.json"))),
            "folds_count": int(ledger["folds_count"]),
            "cached_ref_folds": int(ledger.get("cached_ref_folds", 0)),
            "delta_folds_count": int(ledger.get("delta_folds_count", 0)),
            "unfolds_count": int(ledger["unfolds_count"]),
            "searches_count": int(ledger["searches_count"]),
            "raw_tokens_ingested": raw_in,
            "folded_tokens_emitted": emitted,
            "unfold_tokens_spent": unfold_spent,
            "search_tokens_spent": search_spent,
            "fold_net_saved": fold_net_saved,
            "board_tokens_avoided": board_avoided,
            "board_tokens_spent": board_spent,
            "branch_tokens_quarantined": branch_quarantined,
            "branch_tokens_spent": branch_spent,
            "total_baseline_equivalent_tokens": total_baseline_equivalent,
            "total_unbloat_footprint_tokens": total_unbloat_footprint,
            "total_net_tokens_saved": total_net_saved,
            "net_reduction_pct": round(pct_saved, 2),
            "accounting_note": (
                "Single-fold deltas: raw tokens ingested vs digest+unfold tokens emitted. "
                "It is NOT a session bill — real savings scale with how many turns would have "
                "replayed the payload, so measure session cost with provider usage counters."
            ),
        }

    def budget(
        self,
        window_tokens: int,
        used_tokens: int,
        expected_remaining_turns: int = 8,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Proactively report remaining context budget and a concrete next action."""
        from .scheduler import PRICING_PRESETS

        if provider is not None and provider not in PRICING_PRESETS:
            raise UnbloatError(
                f"Unknown provider preset '{provider}'. Choose from: {', '.join(PRICING_PRESETS)}"
            )
        window = max(1, int(window_tokens))
        used = max(0, int(used_tokens))
        remaining = max(0, window - used)
        used_pct = round((used / window) * 100.0, 1)
        turns = max(1, int(expected_remaining_turns))

        if used * 100 >= 92 * window:
            status = "CRITICAL"
            action = "checkpoint_now"
        elif used * 100 >= 80 * window:
            status = "HIGH"
            action = "checkpoint_when_cold"
        elif used * 100 >= 60 * window:
            status = "CAUTION"
            action = "fold_new_outputs"
        else:
            status = "OK"
            action = "continue"

        per_fold_budget = max(120, min(600, remaining // max(4, turns)))
        st = self.stats()
        vault_bytes = int(st["vault_bytes"])
        vault_pct = (
            round((vault_bytes / self.max_vault_bytes) * 100.0, 1)
            if self.max_vault_bytes > 0
            else 0.0
        )
        slots = sorted(self.list_slots(), key=lambda s: int(s.get("raw_tokens", 0)), reverse=True)
        largest = [
            {
                "slot_id": s.get("slot_id"),
                "label": s.get("label"),
                "content_type": s.get("content_type"),
                "raw_tokens": s.get("raw_tokens"),
            }
            for s in slots[:3]
        ]
        out_dict: dict[str, Any] = {
            "window_tokens": window,
            "used_tokens": used,
            "remaining_tokens": remaining,
            "used_pct": used_pct,
            "status": status,
            "recommended_action": action,
            "per_fold_digest_budget": per_fold_budget,
            "expected_remaining_turns": turns,
            "seconds_since_last_turn": st["seconds_since_last_turn"],
            "vault_bytes": vault_bytes,
            "max_vault_bytes": self.max_vault_bytes,
            "vault_used_pct": vault_pct,
            "prune_recommended": self.max_vault_bytes > 0 and vault_pct >= 85.0,
            "largest_slots": largest,
        }
        if provider is not None:
            pricing = PRICING_PRESETS[provider]
            last_api = float(st.get("last_api_call_at") or 0.0)
            last_act = max(float(st["last_turn_at"]), last_api)
            elapsed = max(0.0, self._clock() - last_act)
            out_dict["provider"] = provider
            out_dict["cache_ttl_seconds"] = pricing.ttl_seconds
            out_dict["cache_is_hot"] = elapsed < pricing.ttl_seconds
        return out_dict

    def export_handoff_capsule(self) -> str:
        """Build a lossless State Capsule for clean session handoff after cache TTL expiry."""
        boards = self.list_boards()
        branches = self.list_branches()
        slots = self.list_slots()

        parts: list[str] = ["=== UNBLOAT HANDOFF CAPSULE ==="]

        if boards:
            parts.append("\n[1. Active Living Whiteboards (Latest Authoritative State)]")
            for b in boards:
                parts.append(self.board_get(b["name"]))

        resolved = [br for br in branches if br["status"] == "resolved" and br.get("resolution")]
        active_br = [br for br in branches if br["status"] != "resolved"]
        if resolved:
            parts.append("\n[2. Verified Decisions & Resolved Explorations (Dead Ends Stripped)]")
            for br in resolved:
                ref = f" (attempts vault: `{br['archive_slot_id']}`)" if br.get("archive_slot_id") else ""
                parts.append(f"- {br['name']} ({br['goal']}): {br['resolution']}{ref}")
        if active_br:
            parts.append("\n[3. Open Investigations]")
            for br in active_br:
                parts.append(f"- {br['name']}: {br['goal']} ({br['attempts']} attempts logged)")

        if slots:
            parts.append("\n[4. Lossless Vault Index (Unfold Any Line Span On Demand)]")
            # Slot files sort by content hash, which is random. Hand over the latest work first.
            slots.sort(key=lambda s: s["last_used_at"], reverse=True)
            for s in slots[:HANDOFF_MAX_SLOTS]:
                parts.append(
                    f"- `{s['slot_id']}`: {s['label']} ({s['content_type']}, "
                    f"{s['line_count']} lines, {s['raw_tokens']} tok)"
                )
            if len(slots) > HANDOFF_MAX_SLOTS:
                parts.append(f"- ... (+{len(slots) - HANDOFF_MAX_SLOTS} older slots still stored in {self.slots_dir})")

        parts.append("\n=== END UNBLOAT CAPSULE ===")
        return "\n".join(parts)
