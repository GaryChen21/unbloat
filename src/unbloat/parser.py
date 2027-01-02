"""Deterministic structural outline extractor for lossless Unbloat digests.

Instead of blind head/tail truncation (which permanently hides evidence in the middle
of files and logs), the structural parser emits a compact, line-indexed X-Ray map so an
LLM agent knows exact 1-based `[Lstart-Lend]` coordinates to unfold on demand.
"""

from __future__ import annotations

import ast
import json
import re
import time
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from json import decoder as _json_decoder, scanner as _json_scanner
from pathlib import Path
from typing import Any

_LOG_LINE_RE = re.compile(
    # Case-insensitive only for the level words and Traceback; the CamelCase class check
    # stays case-sensitive, otherwise `default`/`fault` in ordinary prose matched it and a
    # markdown config doc was classified as a log.
    r"((?i:\b(?:ERROR|CRITICAL|FATAL|WARN|WARNING|INFO|DEBUG|TRACE|FAIL|FAILED|PANIC)\b)"
    r"|(?i:Traceback \(most recent call last\))"
    r"|\b(?:[A-Z][A-Za-z0-9_]*(?:Error|Exception|Fault))\b"
    r"|(?i:\bHTTP/\d\.\d\"\s+[45]\d{2}\b))"
)
_SEVERE_LOG_RE = re.compile(
    # Bare level words count only in upper case, because "error" and "failed" are common in
    # prose. In lower case they need a shape that marks them as a level: `level=error`,
    # `"severity": "critical"`, `[error]`, `12:00:01 error`, `error:`, `error[E0382]`, `error TS2304`.
    r"(\b(?:ERROR|CRITICAL|FATAL|FAIL|FAILED|PANIC)\b"
    r"|(?i:\b(?:log_?)?(?:level|lvl|levelname|severity)\\?[\"']?\s*[=:]\s*\\?[\"']?(?:error|err|critical|crit|fatal|panic|alert|emerg|severe)\b)"
    r"|(?i:\[(?:error|critical|crit|fatal|panic)\])"
    r"|(?i:\d{2}:\d{2}:\d{2}\S*\s+(?:error|critical|fatal|panic)\b)"
    r"|(?i:(?:^|:\d+:|\)?:)\s*(?:fatal error|error|fatal|panic)(?:\[\w+\]|\s+[A-Z]+\d+)?:)"
    r"|Traceback \(most recent call last\)"
    r"|\b[A-Z][A-Za-z0-9_]*(?:Error|Exception|Fault):?"
    r"|\bstatus[=:\s]+[45]\d{2}\b"
    r"|\bHTTP/\d\.\d\"\s+[45]\d{2}\b)"
)
_WARN_LOG_RE = re.compile(r"\b(?:WARN|WARNING|RETRY|TIMEOUT|DEPRECATED)\b", re.IGNORECASE)
_DMESG_LINE_RE = re.compile(r"^\[\s*\d+\.\d+\]\s+(?:([A-Za-z0-9_./-]+):\s+)?")
_SYSLOG_LINE_RE = re.compile(
    r"^(?:[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\s+\S+\s+([A-Za-z0-9_./-]+)(?:\[\d+\])?:"
)

_DEF_MODIFIERS = (
    r"public|private|protected|internal|static|final|abstract|sealed|open|override|virtual|partial"
    r"|readonly|inline|suspend|synchronized|native|unsafe|async|extern"
)
_CODE_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?"
    # Rust visibility, then any run of Java/C#/Kotlin/Swift/PHP/TypeScript modifiers.
    r"(?:pub(?:\([^)]*\))?\s+)?(?:const\s+(?=(?:unsafe\s+|async\s+)*fn\b))?"
    r"(?:(?:" + _DEF_MODIFIERS + r")\s+(?:\"[^\"]*\"\s+)?)*(?:(?:data|case)\s+(?=class\b))?"
    r"(?:(class|interface|type|enum|struct|trait|impl)(?:<[^>]*>)?\s+([A-Za-z_][A-Za-z0-9_]*)"
    # These keywords are ordinary English words, so the rest of the line has to look like code.
    r"|(record|object|mod|union)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:[({<;:]|extends\b|$)"
    r"|(fun)\s+(?:<[^>]*>\s*)?(?:[\w<>?]+\.)?([A-Za-z_][A-Za-z0-9_]*)\s*\("
    # `func (r *Repo) Load(` is a Go method: the receiver sits before the name.
    r"|(def|function|fn|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)"
    r"|(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*)\s*=>)"
)
# Java/C# methods and constructors have no keyword. Requiring a modifier keeps calls such as
# `return load(x)` and declarations such as `private final Foo foo = new Foo()` out.
_MODIFIED_METHOD_RE = re.compile(
    r"^\s*(?:(?:" + _DEF_MODIFIERS + r")\s+)+(?:<[^()=;{}]*>\s+)?"
    r"(?:[A-Za-z_][\w.]*(?:<[^()=;{}]*>)?(?:\[\])*\??\s+)?[A-Za-z_]\w*\("
)
_TS_EXTRA_DEF_RE = re.compile(
    r"^\s*(?:"
    r"export\s+default\s+(?:async\s+)?(?:abstract\s+)?(?:function\s*\*?\s*(?:[A-Za-z_$][\w$]*)?\s*\(|class\b)"
    r"|(?:export\s+)?(?:declare\s+)?const\s+enum\s+[A-Za-z_$][\w$]*"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*\s*[A-Za-z_$][\w$]*"
    r")"
)
_RUST_GO_EXTRA_DEF_RE = re.compile(
    r"^\s*(?:"
    # Rust `impl` blocks with nested generics/lifetimes (`impl<'a, T: Into<U>> Trait for Type<'a, T>`)
    r"(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?impl(?:\s*<[^;{]{0,200}>)?\s+[A-Za-z_'(]"
    # Rust `macro_rules! name` and `pub const` / `pub static` items
    r"|(?:pub(?:\([^)]*\))?\s+)?macro_rules!\s+[A-Za-z_][A-Za-z0-9_]*"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+(?:mut\s+)?[A-Za-z_][A-Za-z0-9_]*\s*:"
    # Go grouped `type ( Name struct {` / `Name interface {` declarations
    r"|[A-Za-z_][A-Za-z0-9_]*(?:\s*\[[^;\]{]{1,120}\])?\s+(?:struct|interface)\s*\{"
    r")"
)
_TS_CONST_PREFIX_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+[A-Za-z_$][\w$]*\b(.*)$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_NUMBERED_SEC_RE = re.compile(r"^(\d+(?:\.\d+){0,3})[.)]\s+([A-Z][^\n]{3,90})$")
_PAGE_MARKER_RE = re.compile(
    r"^\s*(?:---\s*)?Page\s+(\d+)(?:\s*(?:/|of)\s*\d+)?(?:\s*---)?\s*$",
    re.IGNORECASE,
)
_NUMBERED_SYM_RE = re.compile(r"^(.*?)(\d+)$")
_CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".ps1",
}


_NEW_TABLE_RE = re.compile(
    r"(\bPASSED\b|\bFAILED\b|^\s*E\s+\w*(?:Error|Exception|assert)\b"
    r"|^\s*---+ FAIL: |^\s*panic: |^\s*(?:ok|FAIL)\s+\S+\s+[\d.]+s"
    r"|Tests?:\s+\d+ failed|Test Suites?:\s+\d+ failed"
    r"|^\s*✕ |^\s*✓ |^={3,} .*\b(?:failed|passed)\b.*={3,}$)",
    re.MULTILINE,
)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
# Statements inside a code span that a reader almost always wants to jump to.
_NOTABLE_CODE_RE = re.compile(
    r"(^\s*raise\s+\w+|^\s*except\s+|^\s*assert\s+|\bsys\.exit\(|\bos\._exit\("
    r"|^\s*return\s+None\b|\bTODO\b|\bFIXME\b|\bHACK\b|\bBUG\b"
    r"|^\s*panic\(|^\s*throw\s+new\s+\w*Error)",
    re.IGNORECASE,
)
# Added lines that reviewers must see: permissive fallbacks, disabled checks, TODOs.
_DIFF_RISK_HIGH_RE = re.compile(
    r"(return\s+True\s*(?:#|$)"
    r"|except\s*(?:Exception)?\s*:\s*pass"
    r"|verify\s*=\s*False|verify_ssl\s*=\s*False|insecure\s*=\s*True"
    r"|csrf_exempt|skipValidation|--no-verify|allow_all|disable_?auth|trust_all|unsafe"
    r"|\bBUG\b|\bFIXME\b|\bHACK\b)",
    re.IGNORECASE,
)
_DIFF_RISK_RE = re.compile(
    r"(return\s+True\s*(?:#|$)"
    r"|except\s*(?:Exception)?\s*:\s*pass"
    r"|verify\s*=\s*False|verify_ssl\s*=\s*False|insecure\s*=\s*True"
    r"|csrf_exempt|skipValidation|--no-verify|noqa|type:\s*ignore"
    r"|\bBUG\b|\bFIXME\b|\bHACK\b|\bXXX\b|\bTODO\b"
    r"|allow_all|disable_?auth|trust_all|unsafe)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StructuralDigest:
    content_type: str
    line_count: int
    summary_lines: list[str]


def _looks_like_diff(text: str) -> bool:
    lines: list[str] = []
    for raw in _split_lines(text):
        lines.append(_rstrip_cr(raw)[:512])
        if len(lines) >= 400:
            break
    if any(ln.startswith("diff --git ") for ln in lines):
        return True
    hunks = sum(1 for ln in lines if _DIFF_HUNK_RE.match(ln))
    has_minus_hdr = any(ln.startswith("--- ") for ln in lines)
    has_plus_hdr = any(ln.startswith("+++ ") for ln in lines)
    if has_minus_hdr and has_plus_hdr and hunks >= 1:
        return True
    added = sum(1 for ln in lines if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")))
    return hunks >= 2 and added >= 4


_TEST_VERDICT_RE = re.compile(
    r"(^={3,}[^\r\n]{0,240}?\b\d+ (?:failed|passed|errors?|skipped)\b[^\r\n]{0,240}?={3,}$"
    r"|^={3,}[^\r\n]{0,240}?\b(?:failed|passed)\b[^\r\n]{0,240}?={3,}$"
    # pytest prints "4 passed, 2 warnings in 0.11s" and "1 failed, 4 passed, 1 xfailed in ...";
    # only allowing failed/passed/skipped/error tokens made ordinary runs classify as a
    # document or a log.
    r"|^[ \t]*\d+ (?:passed|failed)(?:, \d+ \w+)* in [\d.]+s"
    r"|^[ \t]*Test Files\s+\d+|^[ \t]*Test Suites?:\s+\d+|^[ \t]*Tests:\s+\d+"
    r"|^[ \t]*(?:ok|FAIL)\s+\S+\s+[\d.]+s"
    r"|^[ \t]*--- FAIL: \S+"
    r"|^[ \t]*test result: (?:ok|FAILED)\."
    r"|^[ \t]*Ran \d+ tests? in [\d.]+s)",
    re.MULTILINE,
)
_TEST_DETAIL_RE = re.compile(r"^\s*E\s+\w*(?:Error|Exception|assert)\b|^\s*\[?ERROR\]?\s", re.MULTILINE)


def _looks_like_test_report(text: str) -> bool:
    """Detect a test-runner report by its VERDICT, not by stray keywords.

    Two occurrences of the word "FAILED" (or two "✓") in a production log or a markdown
    doc used to be enough to classify it as a test report — and the digest then printed
    "this run looks green" over a log full of real failures. A verdict line (pytest/go
    test/jest/cargo) or a real assertion-detail block is now required.
    """
    raw_lines = _split_lines(text)
    head_slice = [_rstrip_cr(ln)[:512] for ln in raw_lines[:600]]
    tail_slice = [_rstrip_cr(ln)[:512] for ln in raw_lines[-200:]] if len(raw_lines) > 600 else []
    sample = "\n".join(head_slice + tail_slice)
    if _TEST_VERDICT_RE.search(sample):
        return True
    details = len(_TEST_DETAIL_RE.findall(sample))
    return details >= 2 and bool(re.search(r"^\s*(?:PASSED|FAILED)\s+\S+|::test_|^\s*_{3,}", sample, re.MULTILINE))


def detect_content_type(text: str, source_hint: str = "") -> str:
    """Classify payload into `python`, `code`, `json`, `jsonl`, `log`, `table`, `pdf`, or `document`."""
    ext = Path(source_hint).suffix.lower() if source_hint else ""
    stripped = text.lstrip()

    # Content wins over extension for patch/pytest artefacts: a diff saved as `patch.py`
    # must never be outlined as source code, and a log saved as `response.json` is not JSON.
    if _looks_like_diff(text):
        return "diff"
    if _looks_like_test_report(text):
        return "testreport"
    if ext == ".py":
        return "python"
    if ext in {".csv", ".tsv"}:
        return "table"
    if ext in {".jsonl", ".ndjson"} and _looks_like_jsonl(text, min_ratio=0.50, min_objs=2):
        return "jsonl"
    if ext == ".json":
        if _looks_like_json(stripped):
            return "json"
        if _looks_like_jsonl(text):
            return "jsonl"
    elif stripped.startswith(("{", "[")) and _looks_like_json(stripped):
        return "json"
    if _looks_like_jsonl(text):
        return "jsonl"
    if ext in {".log", ".out", ".err"}:
        return "log"
    if ext in _CODE_EXTENSIONS:
        return "code"
    if ext in {".md", ".rst", ".txt", ".adoc"}:
        # Check if a .txt file is actually a log dump or pasted source code
        if _log_density(text) >= 0.18:
            return "log"
        if ext == ".txt":
            if _looks_like_python(text):
                return "python"
            if _code_density(text) >= 0.06:
                return "code"
        if _looks_like_pdf_text(text):
            return "pdf"
        if _detect_table_kind(text, ext=ext) is not None and not _has_markdown_headings(text):
            return "table"
        return "document"

    if _log_density(text) >= 0.16:
        return "log"
    if _looks_like_python(text):
        return "python"
    if _code_density(text) >= 0.06:
        return "code"
    if _looks_like_pdf_text(text):
        return "pdf"
    if _detect_table_kind(text, ext=ext) is not None and not _has_markdown_headings(text):
        return "table"
    return "document"


def _split_lines(text: str) -> list[str]:
    """Split on "\n" ONLY, exactly like the vault does.

    `str.splitlines()` also breaks on \r, \f, \v, U+2028, U+0085 ... so any payload
    containing one of those (progress bars with \r, PDF text, JS output) got MORE lines
    than the vault stored, and every `[L...]` anchor in the digest pointed at the wrong
    line. Mirrors `UnbloatVault._split_lines_exact`: a single trailing newline does not
    create an extra line.
    """
    core = text[:-1] if text.endswith("\n") else text
    if core == "" and not text.endswith("\n"):
        return []
    return core.split("\n")


def _rstrip_cr(line: str) -> str:
    return line[:-1] if line.endswith("\r") else line


_JSON_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s{}\[\]:,"]+')


def pretty_json_verbatim(text: str) -> str:
    """Indent JSON like `json.dumps(indent=2)` without changing any value.

    Going through `json.loads` rewrote what `unfold` calls verbatim: `19.90` became `19.9`,
    `1E5` became `100000.0`, and a repeated key disappeared. Escapes such as `\\u00e9` are still
    decoded so the text stays readable and searchable. Raises ValueError on invalid JSON.
    """
    json.loads(text)
    out: list[str] = []
    depth = 0
    opened = False  # the previous token opened a container that is still empty
    for match in _JSON_TOKEN_RE.finditer(text):
        tok = match.group()
        if tok in "}]":
            depth -= 1
            out.append(tok if opened else "\n" + "  " * depth + tok)
            opened = False
            continue
        if opened:
            out.append("\n" + "  " * depth)
            opened = False
        if tok in "{[":
            depth += 1
            opened = True
            out.append(tok)
        elif tok == ",":
            out.append(",\n" + "  " * depth)
        elif tok == ":":
            out.append(": ")
        elif tok[0] == '"' and "\\" in tok:
            decoded = json.dumps(json.loads(tok), ensure_ascii=False)
            out.append(tok if re.search("[\ud800-\udfff]", decoded) else decoded)
        else:
            out.append(tok)
    return "".join(out)


def pretty_json_records_verbatim(text: str, *, min_long_line: int = 1000) -> str | None:
    """Expand minified JSON, 2-line/multi-record JSONL, or concatenated JSON streams.

    Preserves exact numeric literals and repeated keys via `pretty_json_verbatim`.
    Returns `None` when the input is not pure minified JSON/JSONL or would not gain
    line granularity, leaving the caller's original text untouched.
    """
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "{[":
        return None
    raw_lines = text.splitlines()
    raw_n_lines = max(1, len(raw_lines))
    if raw_n_lines > 3 and not any(len(ln) >= min_long_line for ln in raw_lines):
        return None

    # Fast path: single minified JSON document (<= 3 lines).
    if raw_n_lines <= 3:
        try:
            pretty = pretty_json_verbatim(text)
            if pretty.count("\n") + 1 > raw_n_lines:
                return pretty
        except Exception:
            pass

    # Multi-record path: 2-line JSONL, concatenated JSON objects on 1-3 lines, or
    # multi-line JSONL containing ultra-long minified lines.
    decoder = json.JSONDecoder()
    n = len(text)
    idx = 0
    slices: list[str] = []
    try:
        while idx < n:
            while idx < n and text[idx].isspace():
                idx += 1
            if idx >= n:
                break
            if text[idx] not in "{[":
                return None
            val, end = decoder.raw_decode(text, idx)
            if not isinstance(val, (dict, list)):
                return None
            slices.append(text[idx:end])
            idx = end
    except Exception:
        return None

    if not slices:
        return None

    try:
        expanded = "\n".join(pretty_json_verbatim(s) for s in slices)
    except Exception:
        return None
    if expanded.count("\n") + 1 <= raw_n_lines:
        return None
    return expanded


def _looks_like_json(stripped: str) -> bool:
    # Bound by the fold ceiling, not an arbitrary 2 MB: a 5 MB minified API dump saved as
    # `.txt` was classified as a document and outlined as prose.
    if len(stripped) > 16 * 1024 * 1024:
        return False
    try:
        json.loads(stripped)
        return True
    except Exception:
        return False


def _looks_like_jsonl(text: str, *, min_ratio: float = 0.70, min_objs: int = 3) -> bool:
    """True when >=min_objs non-empty sampled lines are predominantly valid JSON objects (`{...}`)."""
    sampled: list[str] = []
    for raw in _split_lines(text):
        s = raw.strip()
        if not s:
            continue
        sampled.append(s)
        if len(sampled) >= 60:
            break
    if len(sampled) < min_objs:
        return False
    valid_objs = 0
    for ln in sampled:
        if len(ln) > 262_144 or not (ln.startswith("{") and ln.endswith("}")):
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if isinstance(obj, dict):
            valid_objs += 1
    return valid_objs >= min_objs and (valid_objs / len(sampled)) >= min_ratio


def _looks_like_python(text: str) -> bool:
    hits = sum(
        1 for ln in text.splitlines()[:120]
        if ln.lstrip().startswith(("def ", "async def ", "class ", "from ", "import "))
    )
    return hits >= 3


def _log_density(text: str) -> float:
    sample = text.splitlines()[:200]
    if not sample:
        return 0.0
    hits = sum(
        1 for ln in sample
        if _LOG_LINE_RE.search(ln) or _DMESG_LINE_RE.match(ln) or _SYSLOG_LINE_RE.match(ln)
    )
    return hits / len(sample)


def _is_ts_arrow_def(line: str) -> bool:
    """Linear O(n) check for JS/TS arrow function declarations (`[export] const fn[: T] = [async] [<G>](...)[: R] =>`)."""
    head = line[:320]
    if "=>" not in head:
        return False
    m = _TS_CONST_PREFIX_RE.match(head)
    if not m:
        return False
    rest = m.group(1)
    depth = 0
    eq_pos = -1
    i = 0
    n = len(rest)
    while i < n:
        ch = rest[i]
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth = max(0, depth - 1)
        elif ch == "=" and depth == 0:
            nxt = rest[i + 1] if i + 1 < n else ""
            prv = rest[i - 1] if i > 0 else ""
            if nxt not in ("=", ">") and prv not in ("!", "<", ">", "="):
                eq_pos = i
                break
        i += 1
    if eq_pos < 0:
        return False
    rhs = rest[eq_pos + 1 :].lstrip()
    if rhs.startswith("async") and len(rhs) > 5 and (rhs[5].isspace() or rhs[5] in "(<"):
        rhs = rhs[5:].lstrip()
    if rhs.startswith(("(", "<")):
        return True
    return bool(re.match(r"^[A-Za-z_$][\w$]*\s*=>", rhs))


def _is_code_definition(line: str) -> bool:
    probe = line[:512]
    return bool(
        _CODE_DEF_RE.match(probe)
        or _MODIFIED_METHOD_RE.match(probe)
        or _TS_EXTRA_DEF_RE.match(probe)
        or _RUST_GO_EXTRA_DEF_RE.match(probe)
        or _is_ts_arrow_def(probe)
    )


def _code_density(text: str) -> float:
    sample = text.splitlines()[:200]
    if not sample:
        return 0.0
    hits = sum(1 for ln in sample if _is_code_definition(ln))
    return hits / len(sample)


def _fenced_mask(lines: list[str]) -> list[bool]:
    """True for lines inside a ``` / ~~~ code fence (including the fence lines).

    A `# comment` inside a fenced block is not an H1, and a `1. item` inside it is not a
    numbered section. Without this, a README with code samples produced an outline of
    shell comments.
    """
    mask: list[bool] = []
    fence: str | None = None
    for ln in lines:
        stripped = ln.lstrip()
        if fence is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                mask.append(True)
                continue
            mask.append(False)
        else:
            mask.append(True)
            if stripped.startswith(fence):
                fence = None
    return mask


def _has_markdown_headings(text: str) -> bool:
    lines = text.splitlines()[:60]
    mask = _fenced_mask(lines)
    return any(_MD_HEADING_RE.match(ln) and not mask[i] for i, ln in enumerate(lines))


def _looks_like_pdf_text(text: str) -> bool:
    if "\f" in text:
        return True
    markers = sum(1 for ln in text.splitlines()[:400] if _PAGE_MARKER_RE.match(ln))
    return markers >= 2


def _count_delimited_cols(line: str, delim: str) -> int:
    """Linear O(1) quote-aware column counter on bounded line prefix (`0` if unclosed quote)."""
    probe = line[:4096]
    in_quote = False
    delims = 0
    i = 0
    n = len(probe)
    while i < n:
        ch = probe[i]
        if ch == '"':
            if in_quote and i + 1 < n and probe[i + 1] == '"':
                i += 2
                continue
            in_quote = not in_quote
        elif ch == delim and not in_quote:
            delims += 1
        i += 1
    if in_quote:
        return 0
    return delims + 1


def _detect_table_kind(text: str, ext: str = "") -> str | None:
    sample: list[str] = []
    for raw in _split_lines(text):
        s = _rstrip_cr(raw).strip()
        if not s:
            continue
        sample.append(s)
        if len(sample) >= 40:
            break
    min_rows = 2 if ext in {".csv", ".tsv"} else 4
    if len(sample) < min_rows:
        return None
    md_rows = sum(1 for ln in sample if ln.startswith("|") and ln.count("|") >= 3)
    if len(sample) >= 4 and md_rows >= 4 and md_rows / len(sample) >= 0.6:
        return "markdown"
    for delim, kind in (("\t", "tsv"), (",", "csv")):
        probe_rows = sample[:25]
        col_counts = [_count_delimited_cols(ln, delim) for ln in probe_rows]
        first_cols = col_counts[0]
        if first_cols < 2:
            continue
        same = sum(1 for c in col_counts if c == first_cols)
        ratio = same / len(col_counts)
        if ext in {".csv", ".tsv"}:
            if ratio >= 0.70:
                return kind
        elif first_cols >= 3:
            if len(probe_rows) >= 4 and ratio >= 0.75:
                return kind
        elif first_cols == 2 and len(sample) >= 11 and ratio >= 0.90:
            # Extensionless 2-column CSV/TSV requires >=10 uniform data rows + header and
            # compact cells so ordinary prose sentences with one comma do not false-match.
            if all(len(ln) <= 240 and not ln.startswith(("#", "//", "- ", "* ")) for ln in probe_rows):
                return kind
    return None


MAX_PRESERVE_FIELDS = 32
MAX_PRESERVE_FIELD_NAME_CHARS = 128


def extract_preserved_fields(
    text: str,
    lines: list[str],
    fields: list[str],
    max_items: int = 32,
    max_value_chars: int = 512,
    timeout_seconds: float = 2.0,
) -> list[str]:
    """Extract requested field values verbatim (with `[L...]` anchors) from JSON, JSONL, or logs.

    Values up to `max_value_chars` are kept completely intact (never clipped by line-width caps).
    """
    if len(fields) > MAX_PRESERVE_FIELDS:
        raise ValueError(f"Too many preserve_fields ({len(fields)} > {MAX_PRESERVE_FIELDS}).")
    wanted: list[str] = []
    for raw_f in fields:
        if not isinstance(raw_f, str) or not raw_f.strip():
            continue
        cleaned = raw_f.strip()
        if len(cleaned) > MAX_PRESERVE_FIELD_NAME_CHARS:
            raise ValueError(
                f"Preserve field name longer than {MAX_PRESERVE_FIELD_NAME_CHARS} characters."
            )
        wanted.append(cleaned)
    if not wanted or max_items <= 0 or max_value_chars <= 0:
        return []
    wanted_set = set(wanted)
    seen: set[tuple[str, str]] = set()
    hits: list[tuple[int | None, str, str]] = []
    capped = False
    timed_out = False
    deadline = time.monotonic() + max(0.05, timeout_seconds)

    def _fmt_val(v: Any) -> str:
        if isinstance(v, str):
            raw = v.replace("\r", "\\r").replace("\n", "\\n")
        elif isinstance(v, (bool, int, float)) or v is None:
            raw = json.dumps(v)
        else:
            raw = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        if len(raw) > max_value_chars:
            return raw[:max_value_chars] + f"...({len(raw)} chars)"
        return raw

    def _walk_json_obj(root_obj: Any, fixed_line: int | None = None) -> None:
        nonlocal capped
        stack: list[tuple[str, Any]] = [("", root_obj)]
        visited = 0
        key_lines_cache: dict[str, int | None] = {}
        while stack and visited < 20000:
            prefix, node = stack.pop()
            visited += 1
            if isinstance(node, dict):
                items = list(node.items())
                for k, v in items:
                    full_path = f"{prefix}.{k}" if prefix else k
                    if k in wanted_set or full_path in wanted_set:
                        disp_key = full_path if full_path in wanted_set else k
                        val_str = _fmt_val(v)
                        dedup_key = (disp_key, val_str)
                        if dedup_key not in seen:
                            if len(hits) >= max_items:
                                capped = True
                                return
                            seen.add(dedup_key)
                            if fixed_line is not None:
                                anchor: int | None = fixed_line
                            else:
                                anchor = (
                                    _find_json_value_line(lines, v, k)
                                    if isinstance(v, (str, int, float)) and not isinstance(v, bool)
                                    else None
                                )
                                if anchor is None:
                                    if k not in key_lines_cache:
                                        key_lines_cache[k] = _find_json_key_lines(lines, [k]).get(k)
                                    anchor = key_lines_cache[k]
                            hits.append((anchor, disp_key, val_str))
                for k, v in reversed(items):
                    if isinstance(v, (dict, list)):
                        next_prefix = f"{prefix}.{k}" if prefix else k
                        stack.append((next_prefix, v))
            elif isinstance(node, list):
                for item in reversed(node):
                    if isinstance(item, (dict, list)):
                        stack.append((prefix, item))

    parsed_json: Any = None
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed_json = json.loads(text)
        except Exception:
            parsed_json = None

    if isinstance(parsed_json, (dict, list)):
        _walk_json_obj(parsed_json, fixed_line=None)
    else:
        # JSONL per-line JSON parse first, falling back to log key=value / key: value regex.
        alts = "|".join(re.escape(k) for k in sorted(wanted_set, key=len, reverse=True))
        kv_re = re.compile(
            rf'(?<![A-Za-z0-9_.-])(?:"({alts})"|({alts}))\s*[:=]\s*'
            rf'(?:"((?:[^"\\\r\n]|\\.)*)"|\'((?:[^\'\\\r\n]|\\.)*)\'|([^\s,;\]\)\}}]+))'
        )
        for idx, ln in enumerate(lines, start=1):
            if time.monotonic() >= deadline:
                timed_out = True
                break
            ln_stripped = ln.lstrip()
            if ln_stripped.startswith(("{", "[")):
                try:
                    row_obj = json.loads(ln_stripped)
                except Exception:
                    row_obj = None
                if isinstance(row_obj, (dict, list)):
                    _walk_json_obj(row_obj, fixed_line=idx)
                    if capped:
                        break
                    continue
            for m in kv_re.finditer(ln[:65536]):
                key = m.group(1) or m.group(2) or ""
                val = (
                    m.group(3)
                    if m.group(3) is not None
                    else (m.group(4) if m.group(4) is not None else (m.group(5) or ""))
                )
                val_str = _fmt_val(val)
                dedup_key = (key, val_str)
                if dedup_key in seen:
                    continue
                if len(hits) >= max_items:
                    capped = True
                    break
                seen.add(dedup_key)
                hits.append((idx, key, val_str))
            if capped:
                break

    if not hits:
        return []
    out = ["Preserved Fields:"]
    for anchor, key, val_str in hits:
        loc = f"[L{anchor}] " if anchor is not None else ""
        out.append(f"  {loc}{key}={val_str}")
    if capped:
        out.append(f"  ... (capped at {max_items} preserved fields)")
    elif timed_out:
        out.append("  ... (partial: preserve field time budget reached)")
    return out


def build_structural_digest(
    text: str,
    source_hint: str = "",
    max_outline_items: int = 28,
    preserve_fields: list[str] | None = None,
    preserve_max_items: int = 32,
    preserve_max_value_chars: int = 512,
) -> StructuralDigest:
    """Build a compact, line-indexed structural X-Ray digest of `text`."""
    lines = [_rstrip_cr(ln) for ln in _split_lines(text)]
    n_lines = len(lines)
    ctype = detect_content_type(text, source_hint=source_hint)

    if ctype == "python":
        outline = _digest_python(text, lines, max_outline_items)
    elif ctype == "code":
        outline = _digest_generic_code(lines, max_outline_items)
    elif ctype == "json":
        outline = _digest_json(text, lines, max_outline_items)
    elif ctype == "jsonl":
        outline = _digest_jsonl(lines, max_outline_items)
    elif ctype == "log":
        outline = _digest_log(lines, max_outline_items)
    elif ctype == "testreport":
        outline = _digest_testreport(lines, max_outline_items)
    elif ctype == "diff":
        outline = _digest_diff(lines, max_outline_items)
    elif ctype == "table":
        outline = _digest_table(text, lines, max_outline_items)
    elif ctype == "pdf":
        outline = _digest_pdf(text, lines, max_outline_items)
    else:
        outline = _digest_document(lines, max_outline_items)

    if preserve_fields:
        preserved = extract_preserved_fields(
            text,
            lines,
            preserve_fields,
            max_items=preserve_max_items,
            max_value_chars=preserve_max_value_chars,
        )
        if preserved:
            outline = [*outline, *preserved]

    return StructuralDigest(
        content_type=ctype,
        line_count=n_lines,
        summary_lines=outline,
    )


def _notable_code_anchors(lines: list[str], max_items: int = 8) -> list[str]:
    """Index raise/except/assert/TODO sites inside code spans with exact line numbers.

    A symbol outline tells you *where* a class is, not *what inside it can blow up*.
    Without this, the only way to answer "what raises here?" is to unfold the whole
    class — which defeats the point of folding.
    """
    groups: dict[str, list[int]] = {}
    samples: dict[str, str] = {}
    for idx, ln in enumerate(lines, start=1):
        if not _NOTABLE_CODE_RE.search(ln):
            continue
        txt = ln.strip()
        if txt.startswith(("+", "-")):
            continue
        sig = re.sub(r"\b\d+\b", "<N>", txt)[:90]
        groups.setdefault(sig, []).append(idx)
        samples.setdefault(sig, txt[:95])
    if not groups:
        return []
    # One compact line: the digest must stay cheap. Detail is one `unfold` away.
    budget = max(2, min(5, max_items))
    parts = []
    for sig, locs in list(groups.items())[:budget]:
        kind = re.match(r"\s*(\w+)", samples[sig])
        label = kind.group(1).lower() if kind else "stmt"
        parts.append(f"{label}{_format_line_locs(locs)}")
    if len(groups) > budget:
        parts.append(f"+{len(groups) - budget} more")
    return ["Notable Anchors: " + ", ".join(parts)]


def _ast_lines_overflow(text: str, lines: list[str]) -> bool:
    """True when `ast` sees more lines than the vault does (lone \\r, form feeds, U+2028)."""
    if len(text.splitlines()) == len(lines):
        return False
    return True


def _digest_python(text: str, lines: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # ValueError: "source code string cannot contain null bytes" (Python 3.10/3.11)
        return _digest_generic_code(lines, max_items)
    # `ast` counts a lone \r as a line break while the vault splits on \n only, so every
    # node.lineno can exceed len(lines) and the digest crashed with IndexError on
    # CR-only payloads (old Mac exports, progress bars). Ast spans are unusable there.
    if _ast_lines_overflow(text, lines):
        return _digest_generic_code(lines, max_items)

    imports: list[str] = []
    # Keep structured metadata for consecutive sibling-function grouping.
    entries: list[tuple[str, dict[str, Any] | None]] = []

    for node in tree.body:
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or "."
            imports.append(mod)
        elif isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno)
            methods = [
                f"{m.name}(L{m.lineno}-{getattr(m, 'end_lineno', m.lineno)})"
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            m_preview = ", ".join(methods[:6])
            if len(methods) > 6:
                m_preview += f", +{len(methods) - 6} more"
            doc = ast.get_docstring(node)
            doc_snip = f" — {doc.splitlines()[0][:65]}" if doc else ""
            entries.append((
                f"  [L{node.lineno}-L{end}] class {node.name}{doc_snip}"
                + (f" | methods: {m_preview}" if m_preview else ""),
                None,
            ))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            args = [a.arg for a in node.args.args[:5]]
            arg_str = ", ".join(args) + (", ..." if len(node.args.args) > 5 else "")
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            doc = ast.get_docstring(node)
            doc_snip = f" — {doc.splitlines()[0][:60]}" if doc else ""
            rendered = f"  [L{node.lineno}-L{end}] {prefix} {node.name}({arg_str}){doc_snip}"
            m_num = _NUMBERED_SYM_RE.match(node.name)
            meta = (
                {
                    "prefix": prefix,
                    "stem": m_num.group(1),
                    "num": int(m_num.group(2)),
                    "raw_num": m_num.group(2),
                    "args": arg_str,
                    "start": node.lineno,
                    "end": end,
                    "doc": doc_snip,
                }
                if m_num and m_num.group(1)
                else None
            )
            entries.append((rendered, meta))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    val_preview = lines[min(max(1, node.lineno), len(lines)) - 1].strip()[:80]
                    entries.append((f"  [L{node.lineno}] const {val_preview}", None))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name) and node.target.id.isupper():
                val_preview = lines[min(max(1, node.lineno), len(lines)) - 1].strip()[:80]
                entries.append((f"  [L{node.lineno}] const {val_preview}", None))

    symbols = _collapse_numbered_symbols(entries)

    if imports:
        uniq = list(dict.fromkeys(imports))
        imp_str = ", ".join(uniq[:10]) + (f" (+{len(uniq) - 10} more)" if len(uniq) > 10 else "")
        out.append(f"Imports: {imp_str}")

    if symbols:
        out.append("Symbols & Line Spans:")
        out.extend(symbols[:max_items])
        if len(symbols) > max_items:
            out.append(f"  ... (+{len(symbols) - max_items} additional symbols; use `search` to locate)")
    else:
        out.extend(_head_tail_anchors(lines))

    notable = _notable_code_anchors(lines, max(4, max_items // 3))
    if notable:
        out.extend(notable)

    return out


def _digest_generic_code(lines: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    defs: list[tuple[int, str]] = []
    imports_count = 0

    for idx, line in enumerate(lines, start=1):
        stripped = line[:512].strip()
        if stripped.startswith(("import ", "from ", "#include ", "use ", "pub use ", "require(", "package ")):
            imports_count += 1
            continue
        if _is_code_definition(line):
            sig = stripped.rstrip("{").strip()[:92]
            defs.append((idx, sig))

    if imports_count:
        out.append(f"Header/Imports: {imports_count} import/include statements")

    if defs:
        out.append("Definitions & Line Anchors:")
        for i, (lineno, sig) in enumerate(defs[:max_items]):
            next_line = defs[i + 1][0] - 1 if i + 1 < len(defs) else len(lines)
            out.append(f"  [L{lineno}-L{next_line}] {sig}")
        if len(defs) > max_items:
            out.append(f"  ... (+{len(defs) - max_items} more definitions)")
    else:
        out.extend(_head_tail_anchors(lines))

    notable = _notable_code_anchors(lines, max(4, max_items // 3))
    if notable:
        out.extend(notable)

    return out


_PY_TB_HEADER_RE = re.compile(r"Traceback \(most recent call last\):")
_PY_TB_FILE_RE = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in ([^\r\n]+))?')
_PY_TB_EXC_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Warning|KeyboardInterrupt|SystemExit|GeneratorExit)\b[^\r\n]*)"
)
_JS_ERR_HEAD_RE = re.compile(
    r"^(?:[^\r\n]{0,160}?\b)?((?:Uncaught\s+)?[A-Za-z_$][\w$]*(?:Error|Exception):\s*[^\r\n]+|Error:\s*[^\r\n]+)"
)
_JS_AT_FRAME_RE = re.compile(r"^\s+at\s+(?:([^\s()]+)\s+\(([^()]+\:\d+(?::\d+)?)\)|([^\s()]+\:\d+(?::\d+)?))")
_JAVA_EXC_HEAD_RE = re.compile(
    r"^(?:Exception in thread \"[^\"]+\"\s+|Caused by:\s+)?([A-Za-z0-9_$.]+(?:Exception|Error)(?::\s*[^\r\n]*)?)\s*$"
)
_JAVA_AT_FRAME_RE = re.compile(r"^\s+at\s+([A-Za-z0-9_$.<>]+)\(([^()]+\.(?:java|kt|scala):\d+)\)")
_GO_PANIC_RE = re.compile(r"^(?:[^\r\n]{0,160}?\s)?panic:\s*([^\r\n]+)")
_GO_FRAME_RE = re.compile(r"^\s*([^\s:]+\.go:\d+)\b")
_RUST_PANIC_RE = re.compile(
    r"thread '([^']+)' panicked at (?:'([^']+)',\s*([^\s\r\n]+:\d+:\d+)|([^\s\r\n]+:\d+:\d+):?)"
)


def _is_library_frame(path_or_sym: str) -> bool:
    low = path_or_sym.replace("\\", "/").lower()
    return (
        "/site-packages/" in low
        or "/dist-packages/" in low
        or "node_modules/" in low
        or "node:internal" in low
        or low.startswith(("internal/", "java.", "javax.", "jdk.", "sun.", "runtime/"))
        or "/go/src/runtime/" in low
        or "/rustc/" in low
        or "/lib/python" in low
    )


def _extract_log_stack_traces(lines: list[str], max_traces: int = 4) -> list[str]:
    """Extract structured stack trace summaries (headline + most relevant app frame with `[L...]`)."""
    n = len(lines)
    traces: list[str] = []
    seen_sigs: set[str] = set()
    i = 0

    while i < n and len(traces) < max_traces:
        ln = lines[i][:1024]

        # 1. Python Traceback
        if _PY_TB_HEADER_RE.search(ln):
            start_ln = i + 1
            frames: list[tuple[int, str, str, str]] = []  # (lineno, file, line_num, func)
            exc_line = start_ln
            exc_text = "Traceback"
            j = i + 1
            while j < min(n, i + 120):
                lj = lines[j][:1024]
                fm = _PY_TB_FILE_RE.match(lj)
                if fm:
                    frames.append((j + 1, fm.group(1), fm.group(2), (fm.group(3) or "").strip()))
                    j += 1
                    if j < n and lines[j][:8].startswith("    ") and not _PY_TB_FILE_RE.match(lines[j][:1024]):
                        j += 1
                    continue
                if frames:
                    em = _PY_TB_EXC_RE.match(lj)
                    if em:
                        exc_line = j + 1
                        exc_text = em.group(1).strip()[:110]
                        j += 1
                        break
                    if not lj.strip():
                        break
                j += 1
            if frames:
                app_frames = [f for f in frames if not _is_library_frame(f[1])]
                chosen = app_frames[-1] if app_frames else frames[-1]
                fn_part = f" in {chosen[3]}" if chosen[3] else ""
                sig = f"py:{exc_text}:{chosen[1]}:{chosen[2]}"
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    traces.append(
                        f"  [L{start_ln}-L{exc_line}] Python {exc_text} -> "
                        f"[L{chosen[0]}] {chosen[1]}:{chosen[2]}{fn_part}"
                    )
                i = max(i + 1, j)
                continue

        # 2. Rust panic (`thread '...' panicked at ...`)
        rm = _RUST_PANIC_RE.search(ln)
        if rm:
            start_ln = i + 1
            th_name = rm.group(1)
            if rm.group(2) is not None:
                msg = rm.group(2)[:90]
                loc = rm.group(3)
                end_ln = start_ln
            else:
                loc = rm.group(4)
                nxt_s = lines[i + 1][:512].strip() if i + 1 < n else ""
                msg = nxt_s[:90] if nxt_s else "panicked"
                end_ln = start_ln + (1 if nxt_s else 0)
            sig = f"rust:{th_name}:{loc}:{msg}"
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                span = f"[L{start_ln}-L{end_ln}]" if end_ln > start_ln else f"[L{start_ln}]"
                traces.append(f"  {span} Rust panic ({th_name}): {msg} -> [L{start_ln}] {loc}")
            i = end_ln
            continue

        # 3. Go panic (`panic: ...` followed by goroutine / `.go:line` frames)
        gm = _GO_PANIC_RE.match(ln)
        if gm:
            start_ln = i + 1
            p_msg = gm.group(1).strip()[:95]
            go_frames: list[tuple[int, str, str]] = []
            j = i + 1
            while j < min(n, i + 80):
                lj = lines[j][:1024]
                gfm = _GO_FRAME_RE.match(lj)
                if gfm:
                    fn_hint = lines[j - 1][:256].strip()[:60] if j > i + 1 else ""
                    go_frames.append((j + 1, gfm.group(1), fn_hint))
                elif go_frames and not lj.strip():
                    break
                j += 1
            if go_frames:
                app_go = [f for f in go_frames if not _is_library_frame(f[1])]
                chosen_go = app_go[0] if app_go else go_frames[0]
                end_ln = go_frames[-1][0]
                sig = f"go:{p_msg}:{chosen_go[1]}"
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    traces.append(
                        f"  [L{start_ln}-L{end_ln}] Go panic: {p_msg} -> [L{chosen_go[0]}] {chosen_go[1]}"
                    )
                i = max(i + 1, j)
                continue

        # 4. Java / JVM stack trace (`...Exception: ...` followed by `at pkg.Cls.m(File.java:N)`)
        if i + 1 < n and _JAVA_AT_FRAME_RE.match(lines[i + 1][:1024]):
            jm = _JAVA_EXC_HEAD_RE.match(ln.strip())
            headline = jm.group(1).strip()[:100] if jm else ln.strip()[:100]
            start_ln = i + 1
            j_frames: list[tuple[int, str, str]] = []
            j = i + 1
            while j < min(n, i + 80):
                jfm = _JAVA_AT_FRAME_RE.match(lines[j][:1024])
                if jfm:
                    j_frames.append((j + 1, jfm.group(1), jfm.group(2)))
                    j += 1
                else:
                    break
            if j_frames:
                app_jv = [f for f in j_frames if not _is_library_frame(f[1])]
                chosen_jv = app_jv[0] if app_jv else j_frames[0]
                end_ln = j_frames[-1][0]
                sig = f"java:{headline}:{chosen_jv[2]}"
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    traces.append(
                        f"  [L{start_ln}-L{end_ln}] JVM {headline} -> "
                        f"[L{chosen_jv[0]}] {chosen_jv[1]}({chosen_jv[2]})"
                    )
                i = j
                continue

        # 5. JS / TS / Node V8 stack trace (`Error: ...` followed by `at fn (file:line:col)`)
        if i + 1 < n and _JS_AT_FRAME_RE.match(lines[i + 1][:1024]):
            jsm = _JS_ERR_HEAD_RE.match(ln.strip())
            headline = jsm.group(1).strip()[:100] if jsm else ln.strip()[:100]
            start_ln = i + 1
            js_frames: list[tuple[int, str, str]] = []
            j = i + 1
            while j < min(n, i + 80):
                jsfm = _JS_AT_FRAME_RE.match(lines[j][:1024])
                if jsfm:
                    fn_name = jsfm.group(1) or ""
                    loc = jsfm.group(2) or jsfm.group(3) or ""
                    js_frames.append((j + 1, fn_name, loc))
                    j += 1
                else:
                    break
            if js_frames:
                app_js = [f for f in js_frames if not _is_library_frame(f[2])]
                chosen_js = app_js[0] if app_js else js_frames[0]
                end_ln = js_frames[-1][0]
                fn_part = f" in {chosen_js[1]}" if chosen_js[1] else ""
                sig = f"js:{headline}:{chosen_js[2]}"
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    traces.append(
                        f"  [L{start_ln}-L{end_ln}] JS/TS {headline} -> "
                        f"[L{chosen_js[0]}] {chosen_js[2]}{fn_part}"
                    )
                i = j
                continue

        i += 1

    if not traces:
        return []
    return [f"Stack Traces ({len(traces)} detected):", *traces]
def _digest_log(lines: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    level_counts: Counter[str] = Counter()
    severe_groups: dict[str, list[int]] = {}
    severe_samples: dict[str, str] = {}
    mention_groups: dict[str, list[int]] = {}
    mention_samples: dict[str, str] = {}
    warn_groups: dict[str, list[int]] = {}
    warn_samples: dict[str, str] = {}
    subsys_spans: dict[str, list[int]] = {}
    subsys_samples: dict[str, str] = {}

    for idx, line in enumerate(lines, start=1):
        dm = _DMESG_LINE_RE.match(line)
        sm = _SYSLOG_LINE_RE.match(line) if not dm else None
        if dm:
            fac = dm.group(1) or "kernel"
            subsys_spans.setdefault(fac, []).append(idx)
            subsys_samples.setdefault(fac, line.strip()[:95])
        elif sm:
            fac = sm.group(1)
            subsys_spans.setdefault(fac, []).append(idx)
            subsys_samples.setdefault(fac, line.strip()[:95])

        up = line.upper()
        mentions_error = "ERROR" in up or "FATAL" in up or "CRITICAL" in up or "FAIL" in up or "EXCEPTION" in up
        if mentions_error:
            level_counts["ERROR/FAIL"] += 1
        elif "WARN" in up:
            level_counts["WARN"] += 1
        elif "INFO" in up:
            level_counts["INFO"] += 1
        elif "DEBUG" in up:
            level_counts["DEBUG"] += 1

        if _SEVERE_LOG_RE.search(line):
            norm = _normalize_log_signature(line)
            severe_groups.setdefault(norm, []).append(idx)
            severe_samples.setdefault(norm, _sample_line(line, 115))
        elif _WARN_LOG_RE.search(line):
            norm = _normalize_log_signature(line)
            warn_groups.setdefault(norm, []).append(idx)
            warn_samples.setdefault(norm, _sample_line(line, 105))
        elif mentions_error:
            norm = _normalize_log_signature(line)
            mention_groups.setdefault(norm, []).append(idx)
            mention_samples.setdefault(norm, _sample_line(line, 105))

    counts_str = ", ".join(f"{k}={v}" for k, v in level_counts.most_common()) or "unstructured output"
    out.append(f"Log Telemetry ({len(lines)} lines): {counts_str}")

    if max_items > 0:
        stack_block = _extract_log_stack_traces(lines, max_traces=min(4, max(1, max_items // 4)))
        if stack_block:
            out.extend(stack_block)

    if severe_groups:
        out.append("Error / Failure Hotspots (deduplicated with exact line coords):")
        budget = max(0, (max_items * 2) // 3)
        for sig, locs in list(severe_groups.items())[:budget]:
            loc_str = _format_line_locs(locs)
            out.append(f"  {loc_str} {severe_samples[sig]}")
        if len(severe_groups) > budget:
            out.append(f"  ... (+{len(severe_groups) - budget} more unique error patterns)")
    elif mention_groups:
        # The telemetry line counts these as ERROR/FAIL, so say where they are.
        out.append("Lines mentioning errors (no severity tag recognised):")
        budget = max(3, max_items // 3)
        for sig, locs in list(mention_groups.items())[:budget]:
            out.append(f"  {_format_line_locs(locs)} {mention_samples[sig]}")
        if len(mention_groups) > budget:
            out.append(f"  ... (+{len(mention_groups) - budget} more unique lines)")

    if warn_groups and len(out) < max_items:
        out.append("Warning / Anomaly Hotspots:")
        rem = max(3, max_items - len(out))
        for sig, locs in list(warn_groups.items())[:rem]:
            loc_str = _format_line_locs(locs)
            out.append(f"  {loc_str} {warn_samples[sig]}")

    # For kernel/dmesg/syslog logs where severity tags are sparse, index top subsystems with line spans.
    if subsys_spans and len(severe_groups) + len(warn_groups) < 4 and len(out) < max_items:
        out.append("Subsystems / Facilities (line spans):")
        rem = max(4, max_items - len(out) - 4)
        ranked = sorted(subsys_spans.items(), key=lambda kv: (-len(kv[1]), kv[1][0]))[:rem]
        for fac, locs in ranked:
            span = f"[L{locs[0]}-L{locs[-1]}]" if locs[0] != locs[-1] else f"[L{locs[0]}]"
            out.append(f"  {span} {fac} ({len(locs)}x): {subsys_samples[fac]}")

    # Always include final 3 non-empty lines (exit summary / test verdict)
    non_empty_tail = [(i + 1, ln.strip()) for i, ln in enumerate(lines) if ln.strip()][-3:]
    if non_empty_tail:
        out.append("Tail Verdict:")
        for lineno, txt in non_empty_tail:
            out.append(f"  [L{lineno}] {txt[:115]}")

    return out


def _clean_diff_path(raw: str) -> str:
    s = raw.strip().split("\t", 1)[0].strip()
    if s.startswith(("a/", "b/")) and len(s) > 2:
        return s[2:]
    return s


def _digest_diff(lines: list[str], max_items: int) -> list[str]:
    """Outline a unified diff: per-file spans & +/- stats, hunk coordinates, changed definitions, and risky added lines."""
    out: list[str] = []
    # Single O(n) pass collecting per-file spans, +/- counts, hunks, changed symbol definitions, and risk signals.
    file_records: list[list[Any]] = []  # [display_name, start_line, end_line, added, removed]
    seen_git_headers = any(ln.startswith("diff --git ") for ln in lines)
    cur_rec: list[Any] | None = None
    hunks: list[tuple[int, str]] = []
    changed_defs: list[tuple[int, str]] = []
    seen_defs: set[str] = set()
    total_added = 0
    total_removed = 0

    high: dict[str, list[int]] = {}
    low: dict[str, list[int]] = {}
    high_samples: dict[str, str] = {}
    low_samples: dict[str, str] = {}

    n_lines = len(lines)
    for idx, ln in enumerate(lines, start=1):
        probe = ln[:512]
        if probe.startswith("diff --git "):
            if cur_rec is not None:
                cur_rec[2] = idx - 1
            raw_pair = probe[len("diff --git ") :].strip()
            parts = raw_pair.split()
            disp = _clean_diff_path(parts[-1]) if parts else raw_pair
            cur_rec = [disp, idx, n_lines, 0, 0, raw_pair]
            file_records.append(cur_rec)
            continue

        if probe.startswith("--- ") and not seen_git_headers:
            if cur_rec is not None:
                cur_rec[2] = idx - 1
            src_name = _clean_diff_path(probe[4:])
            cur_rec = [src_name, idx, n_lines, 0, 0, src_name]
            file_records.append(cur_rec)
            continue

        if probe.startswith("+++ ") and not probe.startswith("+++ /dev/null"):
            plus_raw = probe[4:].strip()
            clean_plus = _clean_diff_path(plus_raw)
            if cur_rec is None:
                cur_rec = [clean_plus, max(1, idx - 1), n_lines, 0, 0, plus_raw]
                file_records.append(cur_rec)
            else:
                cur_rec[0] = clean_plus
                cur_rec[5] = plus_raw
            continue

        if _DIFF_HUNK_RE.match(probe):
            hunk_file = cur_rec[5] if cur_rec is not None else "(inline)"
            hunks.append((idx, f"{hunk_file}  {probe.strip()[:60]}"))
            continue

        if probe.startswith("+") and not probe.startswith("+++"):
            total_added += 1
            if cur_rec is not None:
                cur_rec[3] += 1
            body_after_sign = probe[1:]
            if _is_code_definition(body_after_sign):
                sig_txt = "+" + body_after_sign.strip().rstrip("{").strip()[:90]
                if sig_txt not in seen_defs:
                    seen_defs.add(sig_txt)
                    changed_defs.append((idx, sig_txt))
            txt = probe.strip()
            if _DIFF_RISK_HIGH_RE.search(txt):
                sig = _normalize_diff_signature(txt)
                high.setdefault(sig, []).append(idx)
                high_samples.setdefault(sig, txt)
            elif _DIFF_RISK_RE.search(txt):
                sig = _normalize_diff_signature(txt)
                low.setdefault(sig, []).append(idx)
                low_samples.setdefault(sig, txt)
        elif probe.startswith("-") and not probe.startswith("---"):
            total_removed += 1
            if cur_rec is not None:
                cur_rec[4] += 1
            body_after_sign = probe[1:]
            if _is_code_definition(body_after_sign):
                sig_txt = "-" + body_after_sign.strip().rstrip("{").strip()[:90]
                if sig_txt not in seen_defs:
                    seen_defs.add(sig_txt)
                    changed_defs.append((idx, sig_txt))

    if cur_rec is not None:
        cur_rec[2] = n_lines

    out.append(
        f"Unified diff: {len(file_records) or 1} file(s), {n_lines} lines, "
        f"+{total_added} added / -{total_removed} removed"
    )

    if len(file_records) >= 2 and max_items > 0:
        file_budget = max(4, min(12, max_items // 2))
        out.append("Changed Files:")
        for rec in file_records[:file_budget]:
            out.append(f"  [L{rec[1]}-L{rec[2]}] {rec[0]} (+{rec[3]} / -{rec[4]})")
        if len(file_records) > file_budget:
            out.append(f"  ... (+{len(file_records) - file_budget} more files)")

    hunk_budget = max(6, max_items // 2) if max_items > 0 else 0
    if hunks and hunk_budget > 0:
        out.append("Hunk Index (exact anchors):")
        for lineno, desc in hunks[:hunk_budget]:
            out.append(f"  [L{lineno}] {desc}")
        if len(hunks) > hunk_budget:
            out.append(f"  ... (+{len(hunks) - hunk_budget} more hunks)")

    if changed_defs and max_items > 0:
        def_budget = max(3, min(10, max_items // 2))
        out.append("Changed Definitions:")
        for lineno, d_sig in changed_defs[:def_budget]:
            out.append(f"  [L{lineno}] {d_sig}")
        if len(changed_defs) > def_budget:
            out.append(f"  ... (+{len(changed_defs) - def_budget} more changed definitions)")

    risk_budget = max(4, max_items // 2) if max_items > 0 else 0
    if high and risk_budget > 0:
        out.append("Risky Added Lines — high signal (review these first):")
        for sig, locs in list(high.items())[:risk_budget]:
            out.append(f"  {_format_line_locs(locs)} {high_samples[sig][:110]}")
        if len(high) > risk_budget:
            out.append(f"  ... (+{len(high) - risk_budget} more high-signal patterns)")
    elif low:
        out.append("Risky Added Lines: no high-signal pattern (only lint-suppression noise)")
    else:
        out.append("Risky Added Lines: none matched permissive-fallback / disabled-check patterns")
    if low:
        total_low = sum(len(v) for v in low.values())
        sample = low_samples[next(iter(low))]
        out.append(
            f"Low-signal suppressions: {total_low} added line(s) match noqa/TODO/type-ignore "
            f"(grouped, e.g. {sample[:70]})"
        )
    return out


def _normalize_diff_signature(line: str) -> str:
    """Collapse `trace_step_12_4 = validate(token, 4)` and its 199 siblings into one pattern."""
    s = re.sub(r"\b\d+(?:_\d+)*\b", "<N>", line)
    return s[:95]


def _digest_testreport(lines: list[str], max_items: int) -> list[str]:
    """Outline a test-runner report (pytest / unittest / jest / vitest / cargo test / go test): failures first."""
    out: list[str] = []
    failed_names: list[tuple[int, str]] = []
    seen_failed: set[str] = set()
    detail_lines: list[tuple[int, str]] = []
    passed = 0
    errors = 0
    skipped = 0

    for idx, ln in enumerate(lines, start=1):
        s = ln[:512].strip()
        if not s:
            continue
        # Failing test headers across pytest, unittest, jest/vitest, go test, and cargo test
        if (
            re.match(r"^(?:FAILED|FAIL:?|✕|×|●)\s+\S+", s)
            or re.match(r"^--- FAIL: \S+", s)
            or re.match(r"^test\s+\S+\s+\.\.\.\s+FAILED\b", s)
        ):
            key = s[:100]
            if key not in seen_failed:
                seen_failed.add(key)
                failed_names.append((idx, key))
        elif re.match(r"^ERROR:?\s+(?:\S+::\S+|\S+\s*\([^)]+\)|\S+\.\w+)(?:\s+-\s.*)?$", s):
            errors += 1
            key = s[:100]
            if key not in seen_failed:
                seen_failed.add(key)
                failed_names.append((idx, key))
        elif re.match(r"^_+\s+(?:\S+|ERROR (?:collecting|at \w+ of) .+?)\s+_+$", s):
            stripped_hdr = s.strip("_ ")[:100]
            if stripped_hdr.startswith("ERROR "):
                errors += 1
            if stripped_hdr not in seen_failed:
                seen_failed.add(stripped_hdr)
                failed_names.append((idx, stripped_hdr))
        # Assertion / panic / mismatch details across Python, JS/TS, Rust, and Go
        elif (
            re.match(r"^E\s+\S", s)
            or s.startswith(
                (
                    "panic:",
                    "AssertionError",
                    "Error:",
                    "TypeError:",
                    "expect(",
                    "Expected:",
                    "Received:",
                    "assertion ",
                    "left: ",
                    "right: ",
                )
            )
            or re.match(r"^thread '[^']+' panicked at\b", s)
            or re.match(r"^\S+_test\.go:\d+:\s+\S", s)
        ):
            detail_lines.append((idx, s[:115]))
        # Skipped / ignored markers
        elif (
            re.search(r"\bSKIPPED\b", s)
            or re.match(r"^test\s+\S+\s+\.\.\.\s+ignored\b", s)
            or re.match(r"^--- SKIP: \S+", s)
            or re.match(r"^(?:○|↓)\s+\S+", s)
        ):
            skipped += 1
        # Passing markers (folded into summary count)
        elif (
            re.search(r"\bPASSED\b", s)
            or re.match(r"^ok\s+\S+", s)
            or re.match(r"^test\s+\S+\s+\.\.\.\s+ok\b", s)
            or re.match(r"^--- PASS: \S+", s)
            or re.match(r"^(?:✓|√|PASS)\s+\S+", s)
        ):
            passed += 1

    verdict = ""
    for ln in reversed(lines):
        s_rev = ln[:512].strip()
        if re.search(
            r"(?:\d+ (?:failed|passed|errors?\b)|^FAIL\b|^ok\s|^test result: (?:ok|FAILED)\.|^Ran \d+ tests? in )",
            s_rev,
        ):
            verdict = s_rev[:110]
            break

    extra_counts = ""
    if errors:
        extra_counts += f", {errors} error marker(s)"
    if skipped:
        extra_counts += f", {skipped} skipped"
    out.append(
        f"Test Report ({len(lines)} lines): {len(failed_names)} failing marker(s), "
        f"{passed} passing marker(s){extra_counts}"
    )
    budget = max(4, max_items // 2) if max_items > 0 else 0
    if failed_names and budget > 0:
        out.append("Failing Tests (exact anchors):")
        for lineno, name in failed_names[:budget]:
            out.append(f"  [L{lineno}] {name}")
        if len(failed_names) > budget:
            out.append(f"  ... (+{len(failed_names) - budget} more failing tests)")
    if detail_lines and budget > 0:
        out.append("Failure Detail (assertions / errors):")
        for lineno, txt in detail_lines[:budget]:
            out.append(f"  [L{lineno}] {txt}")
        if len(detail_lines) > budget:
            out.append(f"  ... (+{len(detail_lines) - budget} more failure detail lines)")
    if verdict:
        out.append(f"Final Verdict: {verdict}")
    if not failed_names and not detail_lines:
        if re.search(r"\b[1-9]\d* (?:failed|error)|^FAIL\b|test result: FAILED", verdict, re.IGNORECASE):
            out.append(
                "Verdict reports failures but no detail lines were parseable — unfold the tail of the report."
            )
        elif re.search(r"\b[1-9]\d* passed|^ok\s|test result: ok|^Ran \d+ tests?", verdict):
            out.append("No failure markers found and the verdict reports a pass; tail verdict above.")
        else:
            out.append("No failure markers and no pass verdict found — unfold the tail before calling this run green.")
    return out


def _normalize_log_signature(line: str) -> str:
    """Normalise a log line into a grouping key.

    Volatile identifiers must go, not just timestamps: 120 rollback errors differing only
    in `tx=NNN` used to produce 21 "unique" hotspots under a header that claimed they were
    deduplicated. The tail is preserved too, because a fixed 95-char prefix merged two
    different errors whose distinguishing detail sat past the cut.
    """
    s = re.sub(r"\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?", "<TS>", line.strip())
    s = re.sub(r"0x[0-9a-fA-F]+", "<HEX>", s)
    s = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<UUID>", s)
    s = re.sub(r"\b\d+(?:[._:]\d+)*\b", "<N>", s)
    if len(s) <= 140:
        return s
    return f"{s[:92]}\u2026{s[-46:]}"


def _sample_line(line: str, width: int) -> str:
    """Trim a long log line to `width` chars keeping both ends (head + tail).

    A plain prefix cut hid the discriminating field of the second error class (the cause
    often sits at the end of the line: `DEFINITIVE_CAUSE=...`).
    """
    s = line.strip()
    if len(s) <= width:
        return s
    head = max(20, (width * 3) // 5)
    tail = max(10, width - head - 1)
    return f"{s[:head]}\u2026{s[-tail:]}"


def _format_line_locs(locs: list[int]) -> str:
    if len(locs) == 1:
        return f"[L{locs[0]}]"
    if len(locs) <= 3:
        return "[" + ", ".join(f"L{x}" for x in locs) + "]"
    return f"[L{locs[0]}..L{locs[-1]} x{len(locs)}]"


_JSONL_TS_KEYS = ("timestamp", "ts", "time", "@timestamp", "created_at", "date")
_JSONL_ERR_LEVELS = frozenset({"error", "err", "fatal", "critical", "panic", "warn", "warning"})


def _compact_jsonl_preview(obj: dict[str, Any], max_chars: int = 105) -> str:
    parts: list[str] = []
    for k, v in list(obj.items())[:6]:
        if isinstance(v, str):
            sv = v.replace("\r", " ").replace("\n", " ")
            val = f'"{sv[:36]}..."' if len(sv) > 36 else f'"{sv}"'
        elif isinstance(v, (bool, int, float)) or v is None:
            val = json.dumps(v)
        elif isinstance(v, list):
            val = f"[{len(v)}]"
        elif isinstance(v, dict):
            val = f"{{{len(v)}}}"
        else:
            val = str(v)[:24]
        parts.append(f"{k}={val}")
        if sum(len(p) for p in parts) >= max_chars:
            break
    joined = ", ".join(parts)
    return joined[:max_chars] + ("..." if len(joined) > max_chars else "")


def _digest_jsonl(lines: list[str], max_items: int) -> list[str]:
    """Build a structured schema, timestamp, and anomaly digest for JSONL / NDJSON streams."""
    valid_records = 0
    non_json_lines = 0
    key_counts: Counter[str] = Counter()
    shape_counts: Counter[tuple[str, ...]] = Counter()
    ts_key_used: str | None = None
    first_ts: str | None = None
    last_ts: str | None = None
    anomalies: list[tuple[int, str, str]] = []  # (lineno, tag, preview)
    seen_anomaly_sigs: set[tuple[str, str]] = set()
    total_anomalies = 0
    head_rec: tuple[int, dict[str, Any]] | None = None
    tail_rec: tuple[int, dict[str, Any]] | None = None

    n = len(lines)
    # Cap JSON parsing on huge streams by scanning first 2500 + last 2500 lines
    if n > 5000:
        indices = list(range(2500)) + list(range(n - 2500, n))
        sampled_note = f" (sampled 5,000 of {n:,} lines)"
    else:
        indices = list(range(n))
        sampled_note = ""

    max_anom = max(0, min(max_items, 10))
    parsed_chars = 0
    max_parse_chars = 4_000_000
    for i in indices:
        raw_ln = lines[i]
        if len(raw_ln) > 262_144:
            non_json_lines += 1
            continue
        s = raw_ln.strip()
        if not s:
            continue
        if parsed_chars + len(s) > max_parse_chars:
            if not sampled_note:
                sampled_note = f" (sampled up to 4 MB across {n:,} lines)"
            break
        parsed_chars += len(s)
        lineno = i + 1
        try:
            obj = json.loads(s)
        except Exception:
            non_json_lines += 1
            continue
        if not isinstance(obj, dict):
            non_json_lines += 1
            continue

        valid_records += 1
        if head_rec is None:
            head_rec = (lineno, obj)
        tail_rec = (lineno, obj)

        keys = tuple(obj.keys())
        for k in keys:
            key_counts[k] += 1
        shape_counts[tuple(sorted(keys))] += 1

        # Timestamp tracking
        if ts_key_used is None:
            for tk in _JSONL_TS_KEYS:
                tv = obj.get(tk)
                if isinstance(tv, (str, int, float)) and not isinstance(tv, bool) and str(tv).strip():
                    ts_key_used = tk
                    first_ts = str(tv).strip()[:40]
                    last_ts = first_ts
                    break
        else:
            tv = obj.get(ts_key_used)
            if isinstance(tv, (str, int, float)) and not isinstance(tv, bool) and str(tv).strip():
                last_ts = str(tv).strip()[:40]

        # Anomaly / error detection
        reasons: list[str] = []
        for lk in ("level", "severity", "lvl"):
            lv = obj.get(lk)
            if isinstance(lv, str) and lv.strip().lower() in _JSONL_ERR_LEVELS:
                reasons.append(f"{lk}={lv.strip()}")
                break
        for sk in ("status", "status_code", "statusCode", "http_status"):
            sv = obj.get(sk)
            if isinstance(sv, int) and not isinstance(sv, bool) and sv >= 400:
                reasons.append(f"{sk}={sv}")
                break
        for ek in ("error", "err", "exception"):
            ev = obj.get(ek)
            if ev not in (None, "", False, {}, []):
                reasons.append(f"{ek}")
                break

        if reasons:
            total_anomalies += 1
            tag = " ".join(reasons)
            raw_sig = obj.get("msg") or obj.get("message") or obj.get("error") or tag
            if isinstance(raw_sig, str):
                msg_sig = raw_sig[:60]
            elif isinstance(raw_sig, (int, float, bool)):
                msg_sig = str(raw_sig)[:60]
            elif isinstance(raw_sig, dict):
                msg_sig = f"dict({len(raw_sig)})"
            elif isinstance(raw_sig, list):
                msg_sig = f"list({len(raw_sig)})"
            else:
                msg_sig = tag[:60]
            sig = (tag, msg_sig)
            if sig not in seen_anomaly_sigs and len(anomalies) < max_anom:
                seen_anomaly_sigs.add(sig)
                anomalies.append((lineno, tag, _compact_jsonl_preview(obj)))

    extra = f", {non_json_lines} non-object line(s)" if non_json_lines else ""
    out = [f"JSONL Stream: {valid_records} records across {n} lines{extra}{sampled_note}"]
    if max_items <= 0:
        return out

    if key_counts:
        top_keys = ", ".join(f"{k} ({c})" for k, c in key_counts.most_common(min(8, max(3, max_items))))
        out.append(f"  Schema ({len(shape_counts)} shape(s)): top keys = {top_keys}")

    if ts_key_used and first_ts and last_ts:
        if first_ts == last_ts:
            out.append(f"  Timestamp ({ts_key_used}): {first_ts}")
        else:
            out.append(f"  Timestamp Range ({ts_key_used}): {first_ts} .. {last_ts}")

    if total_anomalies and anomalies:
        out.append(f"  Anomalies / Errors ({total_anomalies} record(s)):")
        for lineno, tag, preview in anomalies:
            out.append(f"    [L{lineno}] ({tag}) {preview}")
        if total_anomalies > len(anomalies):
            out.append(f"    ... (+{total_anomalies - len(anomalies)} more anomalous record(s))")

    if head_rec is not None and max_items >= 3:
        out.append("  Sample Records:")
        out.append(f"    [L{head_rec[0]}] {_compact_jsonl_preview(head_rec[1])}")
        if tail_rec is not None and tail_rec[0] != head_rec[0]:
            out.append(f"    [L{tail_rec[0]}] {_compact_jsonl_preview(tail_rec[1])}")

    return out


def _digest_json(text: str, lines: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    locator = _JsonLocator(text)
    try:
        data = locator.load()
    except Exception:
        return _digest_document(lines, max_items)

    if isinstance(data, dict):
        out.append(f"JSON Object: {len(data)} top-level keys across {len(lines)} lines")
        key_anchors = _find_json_key_lines(lines, list(data.keys()))
        for k in list(data.keys())[:max_items]:
            v = data[k]
            l_tag = f"[L{key_anchors[k]}] " if k in key_anchors else ""
            out.append(f"  {l_tag}{k}: {_describe_json_value(v)}")
        out.extend(_json_collection_shape(data, lines, locator, max_items))
        for k, v in data.items():
            if isinstance(v, list) and len(v) >= 4:
                out.extend(_json_records_outliers(k, v, lines, locator))
        out.extend(_json_tree_outline(data, lines, locator, max_items))
        if len(data) > max_items:
            out.append(f"  ... (+{len(data) - max_items} more keys)")
    elif isinstance(data, list):
        out.append(f"JSON Array: {len(data)} items across {len(lines)} lines")
        if data:
            out.append(f"  Item[0] shape: {_describe_json_value(data[0])}")
            if len(data) > 1:
                out.append(f"  Item[{len(data) - 1}] shape: {_describe_json_value(data[-1])}")
            out.extend(_json_records_outliers("items", data, lines, locator))
            out.extend(_json_tree_outline(data, lines, locator, max_items))
    else:
        out.append(f"JSON Scalar ({type(data).__name__}): {str(data)[:100]}")

    return out


_IDENTIFIER_KEYS = ("name", "id", "service", "key", "host", "file", "path", "test", "node")


class _JsonLocator:
    """Parse JSON and remember which lines each object came from.

    Anchors used to be found by searching the document for the identifier, so the odd record
    `{"id": 17}` in `orders` was reported at the line of `{"id": 17}` in `users`. Search only
    inside the record's own lines instead.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._offsets: dict[int, tuple[int, int]] = {}
        self._newlines: list[int] | None = None

    def load(self) -> Any:
        spans: dict[int, tuple[int, int]] = {}
        dec = json.JSONDecoder()

        def parse_object(s_and_end: Any, strict: Any, scan_once: Any, *rest: Any) -> Any:
            obj, end = _json_decoder.JSONObject(s_and_end, strict, scan_once, *rest)
            spans[id(obj)] = (s_and_end[1] - 1, end)
            return obj, end

        dec.parse_object = parse_object
        dec.scan_once = _json_scanner.py_make_scanner(dec)
        try:
            data = dec.decode(self._text)
        except RecursionError:
            return json.loads(self._text)  # nested too deep to track; anchors are omitted
        self._offsets = spans  # `data` keeps every surviving object alive, so its id stays valid
        return data

    def line_span(self, obj: Any) -> tuple[int, int] | None:
        """Return the 1-based `(first_line, last_line)` of a parsed object."""
        span = self._offsets.get(id(obj))
        if span is None:
            return None
        if self._newlines is None:
            self._newlines = [m.start() for m in re.finditer("\n", self._text)]
        return bisect_right(self._newlines, span[0]) + 1, bisect_right(self._newlines, span[1] - 1) + 1


def _json_record_line(lines: list[str], locator: _JsonLocator, record: dict[str, Any], key: str | None) -> int | None:
    """Line of `record[key]`, or of the record itself when it has no identifier."""
    span = locator.line_span(record)
    if span is None:
        return None
    first, last = span
    found = _find_json_value_line(lines[first - 1 : last], record.get(key), key) if key else None
    return first if found is None else first + found - 1


def _find_json_value_line(
    lines: list[str], value: Any, key: str | None = None
) -> int | None:
    """Locate the 1-based line holding a record's identifier.

    A plain substring search is far too loose: identifier `41` matched `"svc_041"`,
    `1481` matched a port, and any numeric id matched some unrelated number first. When
    a key is known, match `"<key>": <value>`; otherwise require a quoted string token.
    """
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    if isinstance(value, str):
        patterns = [re.compile(rf'"{re.escape(key)}"\s*:\s*"{re.escape(value)}"')] if key else []
        patterns.append(re.compile(rf'"{re.escape(value)}"'))
    else:
        patterns = [re.compile(rf'"{re.escape(key)}"\s*:\s*{re.escape(str(value))}(?!\d)')] if key else []
        patterns.append(re.compile(rf":\s*{re.escape(str(value))}(?!\d)"))
    for pat in patterns:
        for idx, ln in enumerate(lines, start=1):
            if pat.search(ln):
                return idx
    return None


def _json_records_outliers(
    parent: str, records: list[Any], lines: list[str], locator: _JsonLocator
) -> list[str]:
    """Find the odd record(s) in a JSON array of homogeneous objects.

    Array-of-records is the dominant shape from APIs and manifests (`{"services": [...]}`,
    GitHub API payloads, k8s lists) and was previously invisible to the digest: fifty
    identical entries with one `fail_open: true` must not cost a full unfold to find.
    Only categorical fields (`1 < distinct values <= 3`) vote, so per-item identifiers
    like `name` or `port` never make every record look unique.
    """
    same_shape = [r for r in records if isinstance(r, dict)]
    if len(same_shape) < 4:
        return []

    flat: list[dict[str, Any]] = []
    for rec in same_shape:
        row: dict[str, Any] = {}
        for k, v in rec.items():
            if isinstance(v, dict):
                for kk, vv in v.items():
                    if isinstance(vv, (bool, int, float, str)):
                        row[f"{k}.{kk}"] = vv
            elif isinstance(v, (bool, int, float, str)):
                row[k] = v
        flat.append(row)

    fields = {k for row in flat for k in row}
    categorical: dict[str, int] = {}
    for field in fields:
        distinct = {json.dumps(row.get(field), sort_keys=True) for row in flat if field in row}
        if 1 < len(distinct) <= 3:
            categorical[field] = len(distinct)
    if not categorical:
        return []

    # NOTE: build the signature from the FLATTENED row. Reading nested fields off the raw
    # record (`rec.get("tls.fail_open")`) always yielded None, so an outlier buried in a
    # nested object could never be reported.
    sigs: dict[tuple, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for rec, row in zip(same_shape, flat):
        sig = tuple(
            (f, json.dumps(row.get(f), sort_keys=True)) for f in sorted(categorical)
        )
        sigs.setdefault(sig, []).append((rec, row))
    if len(sigs) < 2:
        return []

    common_sig, common_records = max(sigs.items(), key=lambda kv: len(kv[1]))
    rare = [(sig, recs) for sig, recs in sigs.items() if sig is not common_sig]
    total_rare = sum(len(r) for _, r in rare)
    out = [
        f"  {parent}: {len(same_shape)} records; {len(common_records)} share one shape, "
        f"{total_rare} differ ({len(rare)} odd shape(s)) on {', '.join(sorted(categorical)[:6])}"
    ]
    for sig, pairs in rare[: min(4, len(rare))]:
        rec = pairs[0][0]
        ident_key = next(
            (k for k in _IDENTIFIER_KEYS if isinstance(rec.get(k), (str, int)) and not isinstance(rec.get(k), bool)),
            None,
        )
        ident = rec.get(ident_key) if ident_key else None
        anchor = _json_record_line(lines, locator, rec, ident_key)
        loc = f"[L{anchor}] " if anchor else ""
        diffs = [f"{f}={v}" for f, v in sig if (f, v) not in common_sig]
        label = str(ident) if ident is not None else "(record)"
        out.append(f"    OUTLIER {loc}{label}: " + ", ".join(diffs[:6]))
    if len(rare) > 4:
        out.append(f"    ... (+{len(rare) - 4} more odd shapes)")
    return out


def _find_json_key_lines(lines: list[str], keys: list[str]) -> dict[str, int]:
    wanted = set(keys)
    found: dict[str, tuple[int, int]] = {}  # key -> (indent, line_no)
    key_re = re.compile(r'^(\s{0,24})"([^"]+)"\s*:')
    for idx, ln in enumerate(lines, start=1):
        m = key_re.match(ln)
        if not m:
            continue
        k = m.group(2)
        if k not in wanted:
            continue
        indent = len(m.group(1))
        prev = found.get(k)
        if prev is None or indent < prev[0]:
            found[k] = (indent, idx)
    return {k: line_no for k, (_, line_no) in found.items()}


def _describe_json_value(v: Any, _depth: int = 0) -> str:
    if isinstance(v, dict):
        if _depth >= 3:
            return f"object({len(v)} keys)"
        sub = ", ".join(list(v.keys())[:6])
        more = f", +{len(v) - 6}" if len(v) > 6 else ""
        return f"object({len(v)} keys: {sub}{more})"
    if isinstance(v, list):
        if _depth >= 3:
            return f"array(len={len(v)})"
        sample = _describe_json_value(v[0], _depth=_depth + 1) if v else "empty"
        return f"array(len={len(v)}, elem={sample})"
    if isinstance(v, str):
        snip = v.replace("\n", " ")[:55]
        return f'str("{snip}{"..." if len(v) > 55 else ""}")'
    return repr(v)[:60]


_TREE_CHILD_KEYS = ("children", "nodes", "elements", "layers", "frames", "components", "items")


def _extract_tree_children(node: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    for ck in _TREE_CHILD_KEYS:
        val = node.get(ck)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return ck, [c for c in val if isinstance(c, dict)]
        if isinstance(val, dict) and ck == "nodes":
            # Figma `/nodes` endpoint maps node_id -> {"document": {...}}
            nested = [v.get("document") if isinstance(v, dict) and isinstance(v.get("document"), dict) else v for v in val.values() if isinstance(v, dict)]
            if nested:
                return ck, nested
    return None, []


def _json_tree_outline(data: Any, lines: list[str], locator: _JsonLocator, max_items: int) -> list[str]:
    """Emit a compact, line-anchored hierarchy for deeply-nested JSON trees (e.g. Figma MCP node trees)."""
    roots: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        if _extract_tree_children(data)[1]:
            roots.append(("root", data))
        else:
            for k, v in data.items():
                if isinstance(v, dict) and _extract_tree_children(v)[1]:
                    roots.append((k, v))
                elif isinstance(v, dict) and k == "nodes":
                    for nk, nv in v.items():
                        if isinstance(nv, dict) and isinstance(nv.get("document"), dict):
                            roots.append((f"nodes.{nk}", nv["document"]))
    elif isinstance(data, list):
        for i, item in enumerate(data[:4]):
            if isinstance(item, dict) and _extract_tree_children(item)[1]:
                roots.append((f"[{i}]", item))

    if not roots:
        return []

    out: list[str] = []
    max_visit = 5000
    max_outline = min(max(max_items, 6), 12)

    for root_label, root_node in roots[:3]:
        type_counts: Counter[str] = Counter()
        total_nodes = 0
        max_depth = 0
        truncated = False
        # First pass: full iterative count of nodes, max_depth, and node types
        stack: list[tuple[dict[str, Any], int]] = [(root_node, 0)]
        while stack:
            node, depth = stack.pop()
            total_nodes += 1
            if depth > max_depth:
                max_depth = depth
            ntype = node.get("type") or node.get("kind") or node.get("tag")
            if isinstance(ntype, str) and ntype:
                type_counts[ntype] += 1
            if total_nodes >= max_visit:
                truncated = True
                break
            _, children = _extract_tree_children(node)
            for child in reversed(children):
                stack.append((child, depth + 1))

        if total_nodes < 6 or max_depth < 2:
            continue

        # Second pass: compact structural outline (depth <= 3, sampling siblings when a parent has > 4)
        outline_entries: list[tuple[int, dict[str, Any] | None, int, str]] = []
        # (depth, node_or_None_for_ellipsis, child_count, note)
        walk: list[tuple[dict[str, Any], int]] = [(root_node, 0)]
        while walk and len(outline_entries) < max_outline:
            node, depth = walk.pop()
            _, children = _extract_tree_children(node)
            outline_entries.append((depth, node, len(children), ""))
            if depth >= 3 or not children:
                continue
            # At depth >= 2, cap children shown per parent to 2 so sibling sections stay visible
            if depth >= 2 and len(children) > 3:
                kept = children[:2]
                omitted = len(children) - len(kept)
                # Push ellipsis marker last (so it renders after the kept children)
                walk.append(({"__ellipsis__": f"... (+{omitted} more sibling nodes)"}, depth + 1))
                for child in reversed(kept):
                    walk.append((child, depth + 1))
            else:
                for child in reversed(children[:6]):
                    walk.append((child, depth + 1))

        top_types = ", ".join(f"{t}: {c}" for t, c in type_counts.most_common(6))
        types_part = f": types={{{top_types}}}" if top_types else ""
        cap_note = "+" if truncated else ""
        out.append(
            f"  Tree Outline ({root_label}, {total_nodes}{cap_note} nodes, max_depth={max_depth}){types_part}"
        )
        shown_nodes = 0
        for depth, node, n_children, _ in outline_entries:
            indent = "    " + ("  " * depth)
            if node is not None and "__ellipsis__" in node:
                out.append(f"{indent}{node['__ellipsis__']}")
                continue
            assert node is not None
            shown_nodes += 1
            nid = node.get("id")
            nname = node.get("name") or node.get("title") or node.get("label")
            ntype = node.get("type") or node.get("kind") or node.get("tag")
            has_id = isinstance(nid, (str, int)) and not isinstance(nid, bool)
            anchor = _json_record_line(lines, locator, node, "id" if has_id else "name")
            loc = f"[L{anchor}] " if anchor else ""
            label = str(nname)[:48] if nname else (str(nid)[:32] if nid is not None else "(node)")
            meta: list[str] = []
            if isinstance(ntype, str) and ntype:
                meta.append(ntype)
            if isinstance(nid, (str, int)) and not isinstance(nid, bool) and str(nid) != label:
                meta.append(f"id={nid}")
            if n_children:
                meta.append(f"{n_children} children")
            meta_str = f" ({', '.join(meta)})" if meta else ""
            out.append(f"{indent}{loc}{label}{meta_str}")
        if total_nodes > shown_nodes:
            out.append(f"    ... (+{total_nodes - shown_nodes}{cap_note} deeper/sibling nodes; use `search` or `unfold`)")

    return out


def _digest_document(lines: list[str], max_items: int) -> list[str]:
    out: list[str] = []
    sections: list[tuple[int, str]] = []

    mask = _fenced_mask(lines)
    for idx, ln in enumerate(lines, start=1):
        if mask[idx - 1]:
            continue
        m_hd = _MD_HEADING_RE.match(ln)
        if m_hd:
            lvl = len(m_hd.group(1))
            indent = "  " * max(0, lvl - 1)
            sections.append((idx, f"{indent}{m_hd.group(2).strip()[:85]}"))
            continue
        m_num = _NUMBERED_SEC_RE.match(ln.strip())
        if m_num:
            sections.append((idx, f"{m_num.group(1)}. {m_num.group(2).strip()[:80]}"))

    if sections:
        out.append(f"Document Outline ({len(sections)} sections, {len(lines)} lines):")
        for i, (lineno, title) in enumerate(sections[:max_items]):
            end_line = sections[i + 1][0] - 1 if i + 1 < len(sections) else len(lines)
            out.append(f"  [L{lineno}-L{end_line}] {title}")
        if len(sections) > max_items:
            out.append(f"  ... (+{len(sections) - max_items} more sections)")
    else:
        # Chunked window anchors every ~50 lines so no part of plain text is invisible.
        out.append(f"Plain Text Map ({len(lines)} lines):")
        step = max(25, len(lines) // min(max_items, 12)) if lines else 25
        for start in range(0, len(lines), step):
            end = min(len(lines), start + step)
            first_non_empty = next((ln.strip() for ln in lines[start:end] if ln.strip()), "")
            out.append(f"  [L{start + 1}-L{end}] {first_non_empty[:95]}")

    return out


def _head_tail_anchors(lines: list[str]) -> list[str]:
    out = ["Preview Anchors:"]
    for i, ln in enumerate(lines[:5], start=1):
        if ln.strip():
            out.append(f"  [L{i}] {ln.strip()[:95]}")
    if len(lines) > 10:
        out.append(f"  ... ({len(lines) - 8} middle lines indexed in vault) ...")
        for i in range(max(6, len(lines) - 2), len(lines) + 1):
            if lines[i - 1].strip():
                out.append(f"  [L{i}] {lines[i - 1].strip()[:95]}")
    return out


def _json_collection_shape(
    data: dict[str, Any], lines: list[str], locator: _JsonLocator, max_items: int
) -> list[str]:
    """Surface the odd one out in a homogeneous collection.

    A 45-service manifest is 300 lines of near-identical JSON; the only thing a reader needs
    is `which one differs, and how`. Only *categorical* fields (few distinct values across the
    collection) participate in the comparison — per-item fields like `port` are unique by
    design and would otherwise make every entry look like an outlier.
    """
    out: list[str] = []
    for parent, value in data.items():
        if not isinstance(value, dict) or len(value) < 3:
            continue
        children = [(k, v) for k, v in value.items() if isinstance(v, dict)]
        if len(children) < 3:
            continue

        # categorical leaf fields: flattened key -> value, kept only when value repeats
        flat: list[dict[str, Any]] = []
        for _, child in children:
            row: dict[str, Any] = {}
            for k, v in child.items():
                if isinstance(v, dict):
                    for kk, vv in v.items():
                        row[f"{k}.{kk}"] = vv
                elif isinstance(v, (bool, int, float, str)):
                    row[k] = v
            flat.append(row)

        categorical: dict[str, set] = {}
        for field in {k for row in flat for k in row}:
            vals = {json.dumps(row.get(field), sort_keys=True) for row in flat if field in row}
            if 1 < len(vals) <= 3:  # repeated category, not a per-item identifier
                categorical[field] = vals
        if not categorical:
            continue

        sigs: dict[tuple, list[str]] = {}
        for (child_name, _), row in zip(children, flat):
            sig = tuple((f, json.dumps(row.get(f), sort_keys=True)) for f in sorted(categorical))
            sigs.setdefault(sig, []).append(child_name)
        if len(sigs) < 2:
            continue

        common_sig, common_children = max(sigs.items(), key=lambda kv: len(kv[1]))
        rare = [(sig, kids) for sig, kids in sigs.items() if sig is not common_sig]
        out.append(
            f"  {parent}: {len(children)} entries; {len(common_children)} share one shape, "
            f"{sum(len(k) for _, k in rare)} differ ({len(rare)} odd shape(s)) on "
            f"{', '.join(sorted(categorical)[:6])}"
        )
        for sig, kids in rare[: min(4, len(rare))]:
            child = kids[0]
            child_line = _json_record_line(lines, locator, value[child], None)
            loc = f"[L{child_line}] " if child_line else ""
            diffs = [f"{f}={v}" for f, v in sig if (f, v) not in common_sig]
            out.append(f"    OUTLIER {loc}{child}: " + ", ".join(diffs[:6]))
        if len(rare) > 4:
            out.append(f"    ... (+{len(rare) - 4} more odd shapes)")
    return out


def _collapse_numbered_symbols(entries: list[tuple[str, dict[str, Any] | None]]) -> list[str]:
    """Group >=3 consecutive numbered sibling functions with matching signatures into one line."""
    out: list[str] = []
    i = 0
    n = len(entries)
    while i < n:
        rendered, meta = entries[i]
        if meta is None:
            out.append(rendered)
            i += 1
            continue
        j = i + 1
        while j < n:
            _, nxt = entries[j]
            if (
                nxt is not None
                and nxt["prefix"] == meta["prefix"]
                and nxt["stem"] == meta["stem"]
                and nxt["args"] == meta["args"]
                and nxt["num"] == entries[j - 1][1]["num"] + 1  # type: ignore[index]
            ):
                j += 1
            else:
                break
        run_len = j - i
        if run_len >= 3:
            last_meta = entries[j - 1][1]
            assert last_meta is not None
            out.append(
                f"  [L{meta['start']}-L{last_meta['end']}] {run_len}x {meta['prefix']} "
                f"{meta['stem']}{{{meta['raw_num']}..{last_meta['raw_num']}}}({meta['args']}){meta['doc']}"
            )
            i = j
        else:
            out.append(rendered)
            i += 1
    return out


def _split_delimited_row_bounded(line: str, delim: str, max_cols: int = 64) -> list[str]:
    """Linear O(1) CSV/TSV single-line cell splitter on `line[:8192]` (immune to 128 KiB csv.Error)."""
    probe = line[:8192]
    cells: list[str] = []
    cur: list[str] = []
    in_quote = False
    i = 0
    n = len(probe)
    while i < n:
        ch = probe[i]
        if ch == '"':
            if in_quote and i + 1 < n and probe[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            in_quote = not in_quote
        elif ch == delim and not in_quote:
            if len(cells) < max_cols:
                cells.append("".join(cur).strip())
            else:
                cells.append("")
            cur = []
        else:
            if len(cur) < 256:
                cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _digest_csv(text: str, lines: list[str], kind: str, max_items: int) -> list[str]:
    """Linear-time O(n) structural digest for CSV and TSV tables with exact `[L...]` anchors."""
    import csv as _csv
    import io as _io

    delim = "\t" if kind == "tsv" else ","
    raw_rows: list[tuple[int, list[str]]] = []
    # Use stdlib csv.reader for RFC 4180 multi-line quoted records when lines are normal-sized,
    # falling back seamlessly to bounded O(n) line splitting on oversized (>64 KiB) or malformed rows.
    has_oversized_line = any(len(ln) > 65536 for ln in lines[:2000])
    if not has_oversized_line and len(text) <= 2 * 1024 * 1024:
        reader = _csv.reader(_io.StringIO(text), delimiter=delim)
        try:
            for fields in reader:
                if not any(f.strip() for f in fields):
                    continue
                raw_rows.append((reader.line_num, [c.strip()[:240] for c in fields[:64]]))
                if len(raw_rows) >= 25_000:
                    break
        except _csv.Error:
            pass

    if not raw_rows:
        for idx, ln in enumerate(lines, start=1):
            if not ln.strip():
                continue
            raw_rows.append((idx, _split_delimited_row_bounded(ln, delim)))
            if len(raw_rows) >= 25_000:
                break

    if not raw_rows:
        return _head_tail_anchors(lines)

    hdr_line, header = raw_rows[0]
    data_rows = raw_rows[1:]
    # Only estimate remaining rows by non-empty lines when the 25,000-record scan ceiling was hit;
    # below that, `len(data_rows)` is exact even when RFC 4180 quoted fields span multiple lines.
    if len(raw_rows) >= 25_000 and len(lines) > raw_rows[-1][0]:
        extra_non_empty = sum(1 for ln in lines[raw_rows[-1][0] :] if ln.strip())
        total_data_rows = len(data_rows) + extra_non_empty
    else:
        total_data_rows = len(data_rows)
    tail_override: list[tuple[int, list[str]]] = []
    if len(raw_rows) >= 25_000 and len(lines) > raw_rows[-1][0]:
        for rev_idx in range(len(lines), max(hdr_line, len(lines) - 20), -1):
            if lines[rev_idx - 1].strip():
                tail_override.append((rev_idx, _split_delimited_row_bounded(lines[rev_idx - 1], delim)))
                if len(tail_override) >= 2:
                    break
        tail_override.reverse()

    ncols = len(header)
    col_preview = ", ".join(header[:12]) + (f", +{ncols - 12} more" if ncols > 12 else "")
    out = [
        f"Table ({kind}, {total_data_rows} rows x {ncols} cols, {len(lines)} lines):",
        f"  [L{hdr_line}] Columns: {col_preview}",
    ]
    if max_items <= 0:
        return out

    if data_rows:
        first_ln, first_vals = data_rows[0]
        out.append(f"  [L{first_ln}] First: " + " | ".join(first_vals[:8])[:110])
        if len(data_rows) >= 4 and max_items >= 6:
            sec_ln, sec_vals = data_rows[1]
            out.append(f"  [L{sec_ln}] Row 2: " + " | ".join(sec_vals[:8])[:110])
    if len(data_rows) > 1:
        eff_tail = tail_override if tail_override else data_rows[-2:]
        if len(data_rows) >= 4 and max_items >= 6 and len(eff_tail) == 2 and eff_tail[0][0] > data_rows[1][0]:
            prev_ln, prev_vals = eff_tail[0]
            out.append(f"  [L{prev_ln}] Tail-1: " + " | ".join(prev_vals[:8])[:110])
        last_ln, last_vals = eff_tail[-1]
        out.append(f"  [L{last_ln}] Last:  " + " | ".join(last_vals[:8])[:110])

    outliers: list[tuple[int, str]] = []
    if len(data_rows) >= 6:
        seen_lines: set[int] = set()
        for ci in range(min(ncols, 12)):
            vals = [(ln_no, r[ci]) for ln_no, r in data_rows if ci < len(r)]
            counts = Counter(v for _, v in vals)
            if 2 <= len(counts) <= 4:
                top_val, top_cnt = counts.most_common(1)[0]
                if top_cnt >= 0.7 * len(vals):
                    col_name = header[ci] or f"col{ci}"
                    for ln_no, v in vals:
                        if v != top_val and counts[v] <= 2 and ln_no not in seen_lines:
                            seen_lines.add(ln_no)
                            outliers.append((ln_no, f"{col_name}={v} (typical: {top_val})"))
    cap = max(0, min(4, max_items - len(out)))
    for ln_no, note in outliers[:cap]:
        out.append(f"  OUTLIER [L{ln_no}] {note}")
    if len(outliers) > cap:
        out.append(f"  ... (+{len(outliers) - cap} more outlier rows; use `search`)")
    return out


def _digest_table(text: str, lines: list[str], max_items: int) -> list[str]:
    """Build a compact schema + sample + outlier digest for CSV, TSV, or Markdown tables."""
    kind = _detect_table_kind(text) or ("tsv" if "\t" in (lines[0][:4096] if lines else "") else "csv")
    if kind != "markdown":
        return _digest_csv(text, lines, kind, max_items)

    raw_rows = [
        (idx, [c.strip() for c in ln[:4096].strip().strip("|").split("|")])
        for idx, ln in enumerate(lines, start=1)
        if ln.lstrip().startswith("|")
        and not re.fullmatch(r"[\s|:\-]+", ln[:4096].strip())
    ]

    if not raw_rows:
        return _head_tail_anchors(lines)

    hdr_line, header = raw_rows[0]
    data_rows = raw_rows[1:]
    ncols = len(header)
    col_preview = ", ".join(header[:12]) + (f", +{ncols - 12} more" if ncols > 12 else "")
    out = [
        f"Table ({kind}, {len(data_rows)} rows x {ncols} cols, {len(lines)} lines):",
        f"  [L{hdr_line}] Columns: {col_preview}",
    ]
    if data_rows:
        first_ln, first_vals = data_rows[0]
        out.append(f"  [L{first_ln}] First: " + " | ".join(first_vals[:8])[:110])
    if len(data_rows) > 1:
        last_ln, last_vals = data_rows[-1]
        out.append(f"  [L{last_ln}] Last:  " + " | ".join(last_vals[:8])[:110])

    # Highlight rare single-occurrence categorical values when the column is otherwise uniform.
    outliers: list[tuple[int, str]] = []
    if len(data_rows) >= 6:
        seen_lines: set[int] = set()
        for ci in range(min(ncols, 12)):
            vals = [(ln_no, r[ci]) for ln_no, r in data_rows if ci < len(r)]
            counts = Counter(v for _, v in vals)
            if 2 <= len(counts) <= 4:
                top_val, top_cnt = counts.most_common(1)[0]
                if top_cnt >= 0.7 * len(vals):
                    col_name = header[ci] or f"col{ci}"
                    for ln_no, v in vals:
                        if v != top_val and counts[v] <= 2 and ln_no not in seen_lines:
                            seen_lines.add(ln_no)
                            outliers.append((ln_no, f"{col_name}={v} (typical: {top_val})"))
    cap = max(0, min(4, max_items - len(out)))
    for ln_no, note in outliers[:cap]:
        out.append(f"  OUTLIER [L{ln_no}] {note}")
    if len(outliers) > cap:
        out.append(f"  ... (+{len(outliers) - cap} more outlier rows; use `search`)")
    return out


def _digest_pdf(text: str, lines: list[str], max_items: int) -> list[str]:
    """Build a page-indexed digest for extracted PDF text (`\\f` or `Page N` markers)."""
    pages: list[tuple[str, int, int, str]] = []
    page_starts: list[tuple[str, int]] = []

    if "\f" in text:
        # Line numbers must match the vault, which indexes on "\n" only: a form feed stays
        # INSIDE a line. Page N therefore starts on the line where its form feed sits, and
        # the cursor advances by the number of newlines in the chunk, not by "visible" lines.
        cursor = 1
        for page_num, chunk in enumerate(text.split("\f"), start=1):
            page_starts.append((f"P{page_num}", cursor))
            cursor = max(cursor, cursor + chunk.count("\n"))
    else:
        for idx, ln in enumerate(lines, start=1):
            m = _PAGE_MARKER_RE.match(ln)
            if m:
                page_starts.append((f"P{m.group(1)}", idx))

    if not page_starts:
        return _digest_document(lines, max_items)

    for i, (label, start) in enumerate(page_starts):
        nxt = page_starts[i + 1][1] if i + 1 < len(page_starts) else len(lines) + 1
        end = max(start, min(len(lines), nxt - 1)) if nxt > start else start
        # Two pages can share one physical line (text/form-feed/text), so scan the whole
        # window and fall back to the page's own start line.
        window = lines[start - 1 : min(len(lines), end + 1)] or lines[start - 1 : start]
        page_text = "\n".join(window)
        segment = page_text.split("\f")
        own = segment[1] if label != "P1" and len(segment) > 1 else segment[0]
        snip = ""
        for ln in (own or page_text).split("\n"):
            cleaned = ln.strip()
            if cleaned and not _PAGE_MARKER_RE.match(cleaned):
                snip = cleaned[:85]
                break
        pages.append((label, start, end, snip))

    out = [f"Paginated Document ({len(pages)} pages, {len(lines)} lines):"]
    for label, start, end, snip in pages[:max_items]:
        out.append(f"  [{label} L{start}-L{end}] {snip}")
    if len(pages) > max_items:
        out.append(f"  ... (+{len(pages) - max_items} more pages)")
    return out
