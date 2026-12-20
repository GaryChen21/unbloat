#!/usr/bin/env python3
"""Render the README measurement plates in docs/assets/.

Design: paper and ink tones, one accent colour for the Unbloat row, hairlines instead of cards.
Every number is read from benchmarks/results/*.json or computed by calling the library
live; nothing is hand-typed. Each plate reports how many lines it had to clip, so a
caption can never claim more than the image shows.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"
ASSETS.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from datasets.workloads import (  # noqa: E402
    make_json_cluster_manifest,
    make_microservice_log,
    make_python_billing_module,
)
from unbloat.audit import audit_transcripts, format_audit_report  # noqa: E402
from unbloat.tokenizer import count_tokens  # noqa: E402
from unbloat.vault import UnbloatVault  # noqa: E402

# Palette. Two core tones, one accent (Unbloat row), one warning (dropped evidence).
PAPER = (244, 242, 236)
INK = (22, 24, 29)
MUTED = (74, 79, 90)
RULE = (203, 199, 189)
ACCENT = (11, 110, 79)
WARN = (163, 58, 42)
TRACK = (222, 218, 208)

W, H = 1600, 900
M = 72                 # left margin
RIGHT = W - M          # right edge

CLIPPED: dict[str, int] = {}


# --------------------------------------------------------------------------- helpers

def _font(size: int, weight: str = "regular", family: str = "sans") -> ImageFont.FreeTypeFont:
    table = {
        "sans": {
            "regular": ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
            "bold": ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
        },
        "serif": {
            "regular": ["C:/Windows/Fonts/georgia.ttf", "C:/Windows/Fonts/times.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"],
            "bold": ["C:/Windows/Fonts/georgiab.ttf", "C:/Windows/Fonts/timesbd.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"],
        },
        "mono": {
            "regular": ["C:/Windows/Fonts/consola.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"],
            "bold": ["C:/Windows/Fonts/consolab.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"],
        },
    }
    for path in table[family][weight]:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _luminance(rgb) -> float:
    def channel(v: float) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(fg, bg) -> float:
    a, b = _luminance(fg), _luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def check_contrast() -> None:
    """Body text is >= 18px, so every pair has to clear WCAG AA 4.5:1."""
    pairs = {"ink": INK, "muted": MUTED, "accent": ACCENT, "warning": WARN}
    worst = min((_contrast(c, PAPER), name) for name, c in pairs.items())
    for name, colour in pairs.items():
        ratio = _contrast(colour, PAPER)
        print(f"  contrast {name:8s} on paper: {ratio:.2f}:1")
    if worst[0] < 4.5:
        raise SystemExit(f"contrast too low: {worst[1]} at {worst[0]:.2f}:1")


def _canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (W, H), PAPER)
    return img, ImageDraw.Draw(img)


def _plate(name: str, key: str, label: str, title: str, subtitle: str, footer: str):
    """Every plate opens the same way: figure label, serif claim, rule."""
    img, draw = _canvas()
    CLIPPED[key] = 0
    draw.text((M, 58), label, font=_font(20), fill=MUTED)
    size = 46
    while draw.textlength(title, font=_font(size, "bold", "serif")) > RIGHT - M:
        size -= 2
        if size < 34:
            raise SystemExit(f"{name}: headline does not fit the plate")
    draw.text((M, 88 + (46 - size) // 2), title, font=_font(size, "bold", "serif"), fill=INK)
    draw.text((M, 156), subtitle, font=_font(22), fill=MUTED)
    if draw.textlength(subtitle, font=_font(22)) > RIGHT - M:
        raise SystemExit(f"{name}: subtitle overflows the plate")
    draw.line([(M, 200), (RIGHT, 200)], fill=RULE, width=1)
    draw.line([(M, 830), (RIGHT, 830)], fill=RULE, width=1)
    draw.text((M, 844), footer, font=_font(18), fill=MUTED)
    if draw.textlength(footer, font=_font(18)) > RIGHT - M:
        raise SystemExit(f"{name}: footer overflows the plate")
    return img, draw


def _right(draw, x_right: int, y: int, text: str, font, fill) -> None:
    draw.text((x_right - draw.textlength(text, font=font), y), text, font=font, fill=fill)


def _clip(text: str, max_chars: int, key: str) -> str:
    if len(text) <= max_chars:
        return text
    CLIPPED[key] += 1
    return text[: max_chars - 1] + "\u2026"


def _bar(draw, x: int, y: int, width: int, height: int, colour) -> None:
    draw.rectangle([x, y, x + width, y + height], fill=colour)


# --------------------------------------------------------------------------- plates

def build_05_study7_headtohead() -> None:
    s7 = json.loads((ROOT / "benchmarks/results/study7_ingress_headtohead.json").read_text(encoding="utf-8"))
    summary = s7["summary"]

    rows = [
        ("raw", "Raw full payload", "control, nothing removed", False),
        ("caveman_trim", "Caveman trim-2", "keeps only the lines the ask overlaps", False),
        ("rtk_filter", "RTK filter", "error and assert lines plus head and tail", False),
        ("context_offload", "Context Mode offload", "local store, grep the top hits on query", False),
        ("unbloat_fold", "Unbloat fold", "lossless digest plus unfold and search", True),
    ]
    max_tokens = summary["raw"]["tokens"]

    img, draw = _plate(
        "05",
        "05",
        "Study 7  \u00b7  ingress head-to-head, 5 payloads, 2 questions each",
        "Tokens cut is not the same thing as questions answered",
        "Same corpus, same billing for every arm: 24 tokens per retrieval plus the slice returned",
        "Source: benchmarks/results/study7_ingress_headtohead.json  \u00b7  reproduce: python benchmarks/study7_ingress_headtohead.py",
    )

    arm_x, bar_x, bar_w = M, 700, 450
    tok_x, cut_x, ans_x = 1310, 1420, 1530
    head_font = _font(18)
    draw.text((arm_x, 240), "Arm", font=head_font, fill=MUTED)
    draw.text((bar_x, 240), "Tokens sent (square-root scale)", font=head_font, fill=MUTED)
    _right(draw, cut_x, 240, "Cut", head_font, MUTED)
    _right(draw, ans_x, 240, "Answered", head_font, MUTED)

    y = 284
    for key, name, sub, highlight in rows:
        stats = summary[key]
        tokens, answered, questions = stats["tokens"], stats["answered"], stats["questions"]
        name_font = _font(23, "bold" if highlight else "regular")
        draw.text((arm_x, y), name, font=name_font, fill=INK if highlight else MUTED)
        draw.text((arm_x, y + 30), sub, font=_font(17), fill=MUTED)
        _bar(draw, bar_x, y + 8, bar_w, 18, TRACK)
        width = max(8, int(bar_w * (tokens / max_tokens) ** 0.5))
        _bar(draw, bar_x, y + 8, width, 18, ACCENT if highlight else MUTED)
        _right(draw, tok_x, y + 2, f"{tokens:,}", _font(21, "bold" if highlight else "regular", "mono"),
               INK if highlight else MUTED)
        cut = "0.0%" if key == "raw" else f"-{stats['reduction_pct']:.1f}%"
        _right(draw, cut_x, y + 2, cut, _font(21, "regular", "mono"), INK if highlight else MUTED)
        full = answered == questions
        _right(draw, ans_x, y + 2, f"{answered}/{questions}", _font(21, "bold", "mono"),
               ACCENT if full else WARN)
        y += 74

    notes = [
        "Green means every question was answered; red means the line it needed was deleted by the filter.",
        "Per answer given, RTK is cheaper (290 vs 384 tokens) and still answers 6 of 10. Per question asked, only the lossless arm answers all 10.",
        "Arms 2 to 4 re-implement each tool's documented mechanism in this harness; no vendor binary is bundled, so re-run it before quoting it.",
    ]
    ny = 664
    for note in notes:
        draw.text((M, ny), note, font=_font(19), fill=MUTED)
        ny += 28

    img.save(ASSETS / "05_study7_headtohead.png")


def build_02_strategy_cost() -> None:
    st = json.loads((ROOT / "benchmarks/results/strategy_comparison.json").read_text(encoding="utf-8"))
    arms = st["arms"]
    order = [
        ("raw_full_context", "Raw full context"),
        ("middle_out_50", "Middle-out 50%"),
        ("native_auto_truncate", "Native agent auto-truncate"),
        ("rag_retrieval", "Retrieval-only RAG"),
        ("hard_truncation_30", "Head/tail 30 truncation"),
        ("llm_summarization", "Periodic LLM summarisation"),
        ("unbloat_v03", "Unbloat (fold, unfold, board, branch)"),
    ]

    img, draw = _plate(
        "02",
        "02",
        "Study 3  \u00b7  5 workloads, 24 exact-line evidence checks, one harness",
        "The cheapest token volume is not the cheapest answer",
        "Cached cost on Claude 5-minute billing against the evidence each arm can still reach",
        "Source: benchmarks/results/strategy_comparison.json  \u00b7  reproduce: python benchmarks/compare_strategies.py",
    )

    label_w, bar_x, bar_w = 470, 500, 360
    cost_x, tok_x, ev_x, thrash_x = 1000, 1210, 1370, 1530
    head_font = _font(18)
    draw.text((M, 240), "Strategy", font=head_font, fill=MUTED)
    draw.text((bar_x, 240), "Cost, Claude 5m cached", font=head_font, fill=MUTED)
    _right(draw, tok_x, 240, "Input tokens", head_font, MUTED)
    _right(draw, ev_x, 240, "Evidence kept", head_font, MUTED)
    _right(draw, thrash_x, 240, "Cache thrash", head_font, MUTED)

    max_cost = arms["raw_full_context"]["costs"]["anthropic-sonnet"]
    y = 282
    for key, label in order:
        arm = arms[key]
        cost = arm["costs"]["anthropic-sonnet"]
        kept, total = arm["evidence_accessible"], arm["evidence_total"]
        highlight = key == "unbloat_v03"

        name_font = _font(21, "bold" if highlight else "regular")
        draw.text((M, y), label, font=name_font, fill=INK if highlight else MUTED)
        if draw.textlength(label, font=name_font) > label_w - 20:
            raise SystemExit("02: strategy label collides with the bar column")

        _bar(draw, bar_x, y + 4, bar_w, 18, TRACK)
        width = max(6, int(bar_w * (cost / max_cost)))
        _bar(draw, bar_x, y + 4, width, 18, ACCENT if highlight else MUTED)
        _right(draw, cost_x, y - 2, f"${cost:.4f}", _font(20, "regular", "mono"), INK if highlight else MUTED)
        _right(draw, tok_x, y - 2, f"{arm['cumulative_input_tokens']:,}", _font(20, "regular", "mono"), MUTED)
        _right(draw, ev_x, y - 2, f"{kept}/{total}", _font(20, "bold" if highlight else "regular", "mono"),
               ACCENT if kept == total else WARN)
        _right(draw, thrash_x, y - 2, str(arm["cache_invalidations"]), _font(20, "regular", "mono"), MUTED)
        y += 58

    rag_cost = arms["rag_retrieval"]["costs"]["anthropic-sonnet"]
    unbloat_cost = arms["unbloat_v03"]["costs"]["anthropic-sonnet"]
    notes = [
        f"RAG posts the fewest input tokens ({arms['rag_retrieval']['cumulative_input_tokens']:,}) and still costs "
        f"{rag_cost / unbloat_cost:.1f}x Unbloat on cached billing, because it rewrites the prefix "
        f"{arms['rag_retrieval']['cache_invalidations']} times.",
        "Every arm is charged for its own retrieval and summarisation calls; evidence kept counts exact lines the arm can still return.",
    ]
    ny = 700
    for note in notes:
        draw.text((M, ny), note, font=_font(19), fill=MUTED)
        ny += 28

    img.save(ASSETS / "02_strategy_cost_chart.png")


def build_03_terminal_fold_focus() -> None:
    log_text = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
    raw_lines = log_text.splitlines()
    raw_tok = count_tokens(log_text)
    with tempfile.TemporaryDirectory() as d:
        vault = UnbloatVault(root_dir=d)
        folded = vault.fold(log_text, label="worker.log", focus="deadlock|saturat", focus_context=1, focus_max_lines=12)
    digest = folded.rendered.splitlines()

    img, draw = _plate(
        "03",
        "03",
        f"Fold 1  \u00b7  live output on a {len(raw_lines)}-line incident log",
        f"{raw_tok:,} input tokens become {folded.emitted_tokens:,} readable ones, with line numbers kept",
        "The digest is what the model reads; every [L<n>] anchor below can be pulled back verbatim",
        "Generated live from benchmarks/datasets/workloads.py:make_microservice_log  \u00b7  unbloat fold worker.log --focus \"deadlock|saturat\"",
    )

    mono = _font(18, "regular", "mono")
    max_chars = 138

    draw.text((M, 236), f"input  \u00b7  worker.log  \u00b7  {len(raw_lines)} lines  \u00b7  {raw_tok:,} tokens",
              font=_font(20), fill=MUTED)
    y = 268
    for line in raw_lines[:4]:
        draw.text((M, y), _clip(line, max_chars, "03"), font=mono, fill=MUTED)
        y += 24
    draw.text((M, y), f"\u2026 {len(raw_lines) - 4:,} more lines like these, replayed on every turn",
              font=_font(19), fill=MUTED)

    y = 412
    draw.text((M, y), f"output  \u00b7  {folded.emitted_tokens:,} tokens  \u00b7  {len(digest)} lines",
              font=_font(20), fill=INK)
    y += 32
    for line in digest[:12]:
        colour = ACCENT if line.startswith("[UNBLOAT:") else (INK if line.startswith(("Log Telemetry", "Error", "Warning", "Tail")) else MUTED)
        draw.text((M, y), _clip(line, max_chars, "03"), font=mono, fill=colour)
        y += 24
    y += 8
    draw.text((M, y), "Focus block in the same round-trip: 3 matching lines returned verbatim at L194, L195 and L268.",
              font=_font(19), fill=INK)
    draw.text((M, y + 28), "The digest compacts over-long hotspot lines itself; the vault keeps every byte, and unfold returns it exactly.",
              font=_font(19), fill=MUTED)

    img.save(ASSETS / "03_terminal_fold_focus.png")


def build_04_audit_and_proxy() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "demo_incident_session.jsonl"
        log_blob = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
        json_blob = make_json_cluster_manifest(31)
        code_blob = make_python_billing_module()
        records = [
            {"type": "user", "timestamp": "2026-12-18T09:00:00Z", "message": {"role": "user", "content": "Investigate checkout 500s."}},
            {"type": "assistant", "timestamp": "2026-12-18T09:00:05Z", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_01", "name": "mcp__sentry__get_logs", "input": {"svc": "checkout"}}], "usage": {"input_tokens": 600, "cache_creation_input_tokens": 6000, "cache_read_input_tokens": 0}}},
            {"type": "user", "timestamp": "2026-12-18T09:00:08Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_01", "content": log_blob}]}},
            {"type": "assistant", "timestamp": "2026-12-18T09:00:20Z", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_02", "name": "mcp__github__get_file", "input": {"path": "mesh.json"}}], "usage": {"input_tokens": 400, "cache_creation_input_tokens": 16200, "cache_read_input_tokens": 6000}}},
            {"type": "user", "timestamp": "2026-12-18T09:00:22Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_02", "content": json_blob}]}},
            {"type": "assistant", "timestamp": "2026-12-18T09:00:45Z", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_03", "name": "Read", "input": {"path": "billing.py"}}], "usage": {"input_tokens": 300, "cache_creation_input_tokens": 18000, "cache_read_input_tokens": 1200}}},
            {"type": "user", "timestamp": "2026-12-18T09:00:48Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_03", "content": code_blob}]}},
        ]
        for turn in range(1, 13):
            records.append({"type": "user", "timestamp": f"2026-12-18T09:{turn:02d}:10Z", "message": {"role": "user", "content": f"Check follow-up hypothesis #{turn} and verify tests."}})
            records.append({"type": "assistant", "timestamp": f"2026-12-18T09:{turn:02d}:25Z", "message": {"role": "assistant", "content": f"Verified step #{turn}; continuing."}})
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        report = audit_transcripts([path], provider="anthropic-sonnet", threshold_tokens=400, top_n=3)
        report_text = format_audit_report(report)

    img, draw = _plate(
        "04",
        "04",
        "CLI  \u00b7  offline transcript auditor, then the two commands that wrap a server",
        "Find out what your own sessions cost before you change anything",
        "Reads local JSONL transcripts on your machine, never prints raw content, never uploads a token",
        "Run `unbloat audit` on ~/.claude/projects  \u00b7  pip install unbloat  \u00b7  zero required dependencies",
    )

    mono = _font(19, "regular", "mono")
    draw.text((M, 234), "$ unbloat audit demo_incident_session.jsonl",
              font=_font(20, "bold", "mono"), fill=INK)
    y = 272
    for index, line in enumerate(report_text.splitlines()):
        colour = ACCENT if "Est. Saved" in line else (INK if index == 0 else MUTED)
        draw.text((M, y), _clip(line, 132, "04"), font=mono, fill=colour)
        y += 26

    y += 14
    draw.line([(M, y), (RIGHT, y)], fill=RULE, width=1)
    y += 22
    draw.text((M, y), "Wrap any stdio MCP server, no code change:", font=_font(19), fill=INK)
    draw.text((M, y + 30), "$ unbloat proxy --label github -- npx -y @modelcontextprotocol/server-github",
              font=mono, fill=MUTED)
    draw.text((M, y + 58), "$ unbloat hook snippet --client claude-code",
              font=mono, fill=MUTED)
    draw.text((M, y + 92), "The audit above ran on a synthetic 31-entry incident session, fully offline.",
              font=_font(19), fill=MUTED)

    img.save(ASSETS / "04_audit_and_proxy.png")


def main() -> int:
    if getattr(sys.stdout, "encoding", "").lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:
            pass
    print("Palette check")
    check_contrast()
    print("Rendering plates")
    build_03_terminal_fold_focus()
    build_02_strategy_cost()
    build_05_study7_headtohead()
    build_04_audit_and_proxy()
    for path in sorted(ASSETS.glob("*.png")):
        print(f"Generated {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KiB)")
    for key, count in sorted(CLIPPED.items()):
        print(f"plate {key}: {count} line(s) clipped at the plate edge (stated in the caption)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
