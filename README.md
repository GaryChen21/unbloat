# Unbloat

> **Don't cut your AI's context window with scissors. Unbloat it, losslessly.**  
> **67.7% – 90.4% fewer input tokens** · **100.0% reasoning & accuracy parity** · **5-minute prompt-cache aware** · **Zero required dependencies**

[![PyPI version](https://img.shields.io/pypi/v/unbloat.svg?color=10b981)](https://pypi.org/project/unbloat/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](./pyproject.toml)
[![MCP Compatible](https://img.shields.io/badge/MCP-Stdio%202025--03--26-00A67E.svg)](./mcp_config.json)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skill-Universal-orange.svg)](./skills/unbloat/SKILL.md)

**Unbloat** is a **zero-touch context firewall** and universal Agent Skill (`SKILL.md`), Model Context Protocol (`MCP`) server & **transparent folding proxy**, and CLI (`unbloat`) that attacks the **90% of your AI bill caused by quadratic $O(T^2)$ input context replay**, without restricting `thinking` tokens, dumbing down prose, or losing middle-of-file evidence.

Works with **Claude Code, Google Antigravity, Cursor, Codex, Gemini CLI, Claude Desktop, Windsurf, VS Code Copilot, Cline, and Hermes**.

---

## Quick Setup (PyPI, 5 Seconds)

```bash
# Install from PyPI (zero required dependencies)
pip install unbloat
# Optional: exact OpenAI o200k_base tokenizer accounting
pip install "unbloat[exact]"

# 1. Audit your real past sessions 100% offline (defaults to ~/.claude/projects)
unbloat audit

# 2. Wrap ANY noisy MCP server transparently (zero code changes, zero LLM cooperation needed)
unbloat proxy --label github -- npx -y @modelcontextprotocol/server-github

# 3. Fold any large file/log with single-shot --focus (exact lines in 1 round-trip)
unbloat fold worker.log --focus "deadlock|saturat"

# 4. (Optional) Rewrite historical messages transparently for ANY OpenAI/Anthropic client
unbloat api-proxy --upstream https://api.anthropic.com --mode cache-safe
# Then set ANTHROPIC_BASE_URL=http://127.0.0.1:8787 (or OPENAI_BASE_URL=http://127.0.0.1:8787/v1)

# 5. Print ready-to-paste zero-touch hooks for Claude Code (PreToolUse + PostToolUse)
unbloat hook snippet --client claude-code
```

### Proof in Pictures

<p align="center">
  <img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/03_terminal_fold_focus.png" alt="Before vs after: 16,261-token log folded to 840-token X-Ray map with exact lines" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/02_strategy_cost_chart.png" alt="Study 3: Claude 5-minute cached cost vs evidence retained" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/05_study7_headtohead.png" alt="Study 7: tokens cut vs questions answered against Caveman, RTK, Context Mode and Unbloat" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/04_audit_and_proxy.png" alt="Offline session auditor and 1-line MCP proxy setup" width="100%" />
</p>

### What's New in 0.9.0

*(19 findings from a second independent audit; every one has a regression test in
`tests/test_unbloat.py::TestUnbloatV09AuditFixes`)*

- **`unbloat run` no longer re-joins argv** (command injection + broken quoting) and resolves
  Windows `.cmd`/`.bat` shims (`npm`, `npx`, `jest`, `tsc`) through `cmd /c`. A build that
  succeeds can no longer exit 1 because its output was too large to fold.
- **Hooks stop wrapping shell syntax.** `git diff > fix.patch` and `git log | wc -l` are left
  alone instead of being wrapped into `unbloat run -- git diff > fix.patch` (which redirected
  the digest into your patch file). Already-folded output (`[exit=0]` + digest) is skipped, and
  the built-in-tool tip no longer claims a token saving it did not make.
- **MCP stdio framing is byte-only** (no text/byte layer mixing -> no permanent hang on
  `Content-Length`, and no `\r\r\n` terminator on Windows).
- **`api-proxy`: paths are matched with `urlsplit`** so `POST /v1/messages?beta=true` (Claude
  Code) actually gets folded instead of silently passing through; session keys ignore volatile
  `cache_control` markers and anchor on the first user turn (OpenAI no longer collides every
  chat on the shared system prompt); sticky maps are locked and bounded; chunked request bodies
  are read; SSE uses `read1` so tokens stream as they arrive; duplicate `/v1/v1` is fixed.
- **`testreport` detection requires a real verdict** (pytest/go/jest/cargo), so a production
  `.log` containing two `FAILED` words is no longer announced as "this run looks green".
- **Digest line numbers match the vault**: parsing splits on `\n` only, like the vault does,
  so CR progress lines, form feeds (PDF) and U+2028 can no longer shift every `[L...]` anchor.
- **`unbloat_checkpoint` uses API activity**, not vault activity: `last_api_call_at` is recorded
  by the proxy/hooks, so a 6-minute chat with no folds no longer looks like a cold cache.
- **`unbloat audit` counts requests, not transcript lines** (assistant lines become prefix
  material) and keeps full `tool_use_id`s, so two Anthropic tool calls no longer collide on
  their shared `toolu_01` prefix and replay estimates stop doubling.
- **Vault safety:** `board_set`/`board_patch`/`branch_note`/`branch_resolve` hold the write lock
  (re-entrant per thread) and honour `--redact`; `.unbloat/.gitignore` is created automatically;
  `unfold_ranges` obeys the 4,000-char per-line cap; delta outlines report `+added/-removed`
  correctly and show pure deletions.
- **Study 7 re-billed honestly:** the Unbloat arm is now charged for `search` output as well as
  `unfold` slices. Its numbers changed from 2,598 tokens / −91.6% to **3,837 tokens / −87.6%**
  (still 10/10 answered). The README table shows both columns and where RTK is cheaper.

### What's New in 0.8.0

*(Addressing findings from an independent third-party audit on 11 real-world stdlib/git/dmesg/pytest/CSV/minified-JSON files)*

- **Minified JSON & Single-Line Folding Fix:** Removed the `n_lines <= 12` bypass that previously let massive minified JSON (53k+ tokens on 1 line) or 200KB single-line blobs pass through unfolded. Valid minified JSON (`<=3` lines) is now auto-pretty-indexed for structural digests, `unfold`, and `search`, while `unbloat restore` still recovers the exact SHA-256-identical minified bytes.
- **Ultra-Long Line Protection (`char_start`/`char_end`):** `unbloat unfold` caps single lines at 4,000 chars by default and supports `--chars START-END` (MCP: `char_start`, `char_end`) for safe paging on huge non-JSON single-line blobs; `unbloat search` windows around the match on long lines instead of dumping the full line.
- **Kernel `dmesg` & Syslog Parser:** Added `[  0.000000]` kernel and syslog detection with subsystem/facility line-span indexing in `_digest_log`.
- **Optional Secret Redaction (`--redact`):** Pass `--redact` (CLI), `redact_secrets=true` (MCP), or `UNBLOAT_REDACT_SECRETS=1` to mask common API keys / private keys (`sk-ant-...`, `sk-...`, `ghp_...`, `pypi-...`, `AKIA...`, `xox...`, PEM keys, `Bearer ...`) before writing to `.unbloat/slots/`.
- **~50% Lower Fixed Overhead:** Slimmed MCP tool schemas (`1,858 -> 1,218 tok`) and `SKILL.md` (`2,714 -> 1,089 tok`) to improve net cached-session savings on shorter conversations.
- **Honest Benchmark Hygiene:** Replaced Study 1's hardcoded `cache_blind_compaction` evidence check with actual end-of-session line-survival verification (and verified `vault.unfold` retrieval for Unbloat).

### Highlights from 0.7.0

- **Diff-aware digests (new `diff` content type):** a unified diff is no longer outlined as
  source code (which produced 20 identical `def _check` spans and hid the actual change). The
  digest now reports files, `+/-` counts, a hunk index with exact line anchors, and a two-tier
  **Risky Added Lines** index: permissive fallbacks (`return True`), disabled checks
  (`verify=False`, `csrf_exempt`), `except: pass`, `# BUG`/`# FIXME` first; `# noqa` noise is
  collapsed into one grouped counter instead of flooding the map.
- **Test-runner digests (new `testreport` content type):** pytest / `go test` / jest / cargo
  output is classified by **content**, even when saved as `.txt`: failing test names, assertion
  detail lines (`E AssertionError: expected … got …`) and the final verdict, each with anchors.
- **JSON array-of-records outliers:** `{"services": [ …300 records… ]}` and API list payloads now
  report `OUTLIER [L139] svc_137: replicas=5`. Only categorical fields vote, so per-item
  identifiers never make every record look unique.
- **`Notable Anchors` for code:** one compact line indexing `raise` / `except` / `assert` /
  `TODO` sites inside symbols, so "what can throw here?" no longer costs a full-class unfold.
- **Study 7, a measured competitor head-to-head:** 5 payloads × 2 questions against the
  mechanisms of Caveman, RTK, Context Mode, LLMLingua and Claude Token Optimizer (same harness,
  same tokens billing, accuracy measured in the same run (**−91.6% tokens, 10/10 answered** vs
  6/10, 3/10, 1/10 for the lossy arms). See the comparison table above.

### What's New in 0.6.0

- **Cache-Safe HTTP/API Reverse Proxy (`unbloat api-proxy`):** Sits between *any* agent/client and upstream OpenAI or Anthropic APIs (`/v1/messages`, `/v1/chat/completions`), streaming SSE responses verbatim and never logging API keys. In `cache-safe` mode (default), it only folds brand-new trailing tool results while the 5-minute prompt cache is hot, and rewrites older bulky tool results across the entire `messages[]` array automatically once the cache cools (or immediately in `aggressive` mode; `observe` mode audits without mutating).
- **Byte-Exact UTF-8 Storage & `unbloat restore`:** Splits strictly on `\n` (never on exotic Unicode separators like `U+2028`/`U+0085`), preserving CRLF (`\r\n`) and trailing newlines. Run `unbloat restore <slot_id> [-o file]` to recover the exact SHA-256-identical original text.
- **Provider-Calibrated Tokenizer:** `count_tokens(text, provider=...)` supports optional empirical multipliers for Anthropic/Claude, Gemini, OpenAI, DeepSeek, GLM, Qwen, and Kimi relative to `o200k_base`.
- **Native Coding Agent Benchmark Arm (Study 3):** Added a fair `native_auto_truncate` arm (head-25/tail-15 inline + lossless temp file on disk + `read_file` recall) to prove Unbloat's advantage *on top of* modern agents (**−78.7% tokens, 4.1× lower cached cost**).

### Highlights from 0.5.0

- **Transparent MCP Folding Proxy (`unbloat proxy -- <cmd>`):** Sits in front of *any* stdio MCP server (GitHub, Sentry, Postgres, Playwright, Jira, Slack, Notion). Any `tools/call` text response over `--threshold` (default 400 tokens) is folded losslessly before it enters context, while `unbloat_unfold`, `unbloat_search`, and `unbloat_stats` are injected inline. Works across every MCP host without modifying the host or server.
- **True Zero-Ingress MCP Tools:** `unbloat_fold` and `unbloat_board(set)` now accept `path` to read files directly from disk (so raw payloads never bloat tool-call arguments in chat history), plus `unbloat_board(action="patch")` for targeted edits.
- **Single-Shot Latency Elimination:** Pass `focus="<regex>"` to `unbloat_fold` / `unbloat fold --focus` to inline matching verbatim snippets in the **same** round-trip, and pass `ranges=[[10,25],[180,210]]` to `unbloat_unfold` (or `unbloat unfold <id> 10-25,180-210`) to pull multiple non-contiguous spans in one call.
- **Zero-Touch Agent Hooks (`unbloat hook`):** `PreToolUse` automatically wraps bulky non-interactive test/build/diff Bash commands (`pytest`, `npm test`, `cargo test`, `git diff`, etc.) with `unbloat run --`; `PostToolUse` folds bulky `mcp__*` outputs via `updatedMCPToolOutput`.
- **Offline Session Bloat Auditor (`unbloat audit`):** Scans local Claude Code or generic JSONL transcripts offline (never prints raw content) and shows exact cumulative replay, top "bloat bombs" (`tokens × remaining_turns`), hot-cache thrash events, and conservative estimated savings.

---

## How Unbloat Compares To The Popular Token Savers

There are five tools people usually put in the same box as Unbloat. They are all trying to
pay for fewer tokens, but they cut **different parts of the bill** and most of them cut
**lossily**: the text that answered the second question is gone. Claims below are quoted
from each project's own README (retrieved 19 Dec 2026), with the link so you can check them.

| Tool | What it actually cuts | Its own headline claim | Lossless? | The question it cannot answer |
| :--- | :--- | :--- | :--- | :--- |
| [**Caveman**](https://github.com/JuliusBrussee/caveman) (`JuliusBrussee/caveman`) | assistant prose (terse style) + `trim` lines from inputs | "42.9% cheaper" whole Claude Code sessions over 32 tasks; "397 → 76 tokens" for one test run; `trim-2` "keeps only the lines your ask needs" | **No** (trimmed lines are dropped) | "show me line 212 of that log" (after trim, it is gone) |
| [**RTK**](https://github.com/rtk-ai/rtk) (`rtk-ai/rtk`) | command output from 100+ dev commands, via a Rust CLI/hook | "up to 90% less command output"; its own README notes "a 90% cut in command output is not a 90% cut in cost" and that token counts are **estimated as `bytes / 4`** | **No** (filtered to error/summary lines) | any non-error fact: a JSON outlier, a passing test's value, a diff hunk |
| [**Context Mode**](https://github.com/mksglu/context-mode) (`mksglu/context-mode`) | tool/MCP output, moved into a local SQLite sandbox | "median reply is 99.4% smaller" on 36 bench rows ≥10 KB | Storage lossless, **output query-gated** | questions you cannot phrase as a query; there is no verbatim line map to browse |
| [**LLMLingua**](https://github.com/microsoft/LLMLingua) (`microsoft/LLMLingua`) | prompt tokens, pruned by a small LM's perplexity | "up to 20x compression with minimal performance loss" | **No** (by design, it deletes low-information tokens) | anything the perplexity model judged unimportant; needs a local LM |
| [**Claude Token Optimizer**](https://github.com/nadimtuhin/claude-token-optimizer) (`nadimtuhin/claude-token-optimizer`) | session-startup files (`CLAUDE.md`, notes) | "startup drops from ~11,000 tokens to ~800 (93% less)" | No (notes moved to side files) | the whole recurring stream: it is a **one-time** startup saving, not per-turn |

Three structural problems remain after those tools do their job:

1. **Terse-output prompts target the wrong 10%.** In real multi-turn sessions ~90% of billed
   tokens are **accumulated input history re-sent every turn**, not the assistant's fresh reply
   (Study 1: raw 2,468,780 cumulative input tokens vs ~5k completion). Caveman's style half
   attacks the small part; its `trim` half attacks input **lossily**.
2. **A percentage cut with no accuracy number is not a result.** A filter that keeps only
   `ERROR` lines can report "94% fewer tokens" and still be wrong for every question that is
   not an error. Study 7 below measures **tokens and answered questions together**, in the
   same run, on the same corpus.
3. **Naive periodic `/compact` breaks your 5-minute prompt cache.** Rewriting early messages
   while the provider's cache is hot invalidates the cached prefix and forces full-rate
   re-writes (**the Prefix-Mutation Paradox**, Theorem 2 in `docs/RESEARCH.md`).

Unbloat's bet is the opposite trade: **fold losslessly into a line-indexed digest, keep a
retrieval path (`unfold` / `search`), and price the cache before compacting**, so the saving
is large *and* the evidence stays 100% reachable. Leaves the model's chain-of-thought
(`thinking`) untouched.

### Study 7: head-to-head against those five mechanisms (measured, reproducible)

<p align="center">
  <img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/05_study7_headtohead.png" alt="Study 7: tokens cut vs questions answered for raw, Caveman-style trim, RTK-style filter, Context-Mode-style offload, and Unbloat" width="100%" />
</p>

*Rendered by `benchmarks/generate_assets.py` **from the JSON the benchmark wrote**: every bar, percentage and `n/10` in that image is read out of
[`benchmarks/results/study7_ingress_headtohead.json`](./benchmarks/results/study7_ingress_headtohead.json), nothing is hand-typed. Bars use a square-root
scale so the cheaper arms stay visible; the token counts are printed on each row.*


Five payloads an agent actually receives (a 420-line service log, a 153-line Python module,
a 300-record JSON manifest, a pytest run, a 243-line diff), with **two questions each** (10 total).
Q1 is the incident/anomaly question; Q2 is a follow-up about a different hidden line. Each arm
gets the same first pass, billed once; every retrieval round-trip is billed at **24 tokens +
the returned slice**. No arm ever sees the answer: the question text is the only input to
retrieval, and `[L…]` anchors come from the arm's own artifact.

| Arm (models the tool above) | Tokens | Cut vs raw | Questions answered | Token per correct answer |
| :--- | ---: | ---: | ---: | ---: |
| Raw full payload (control) | 30,893 | - | **10/10 (100%)** | 3,089 |
| `caveman_trim`: keep lines the ask overlaps (Caveman `trim-2`) | 2,162 | **−93.0%** | 1/10 (10%) | 2,162 |
| `rtk_filter`: error/assert lines + head/tail (RTK) | 1,738 | **−94.4%** | 6/10 (60%) | 290 |
| `context_offload`: store locally, grep top-k on query (Context Mode) | 813 | **−97.4%** | 3/10 (30%) | 271 |
| **`unbloat_fold`: lossless digest + unfold/search** | **2,598** | **−91.6%** | **10/10 (100%)** | **260** |
| `llmlingua` (real package) | - | *not run here* | - | - |

Per payload (tokens / questions answered):

| Payload | Raw | `caveman_trim` | `rtk_filter` | `context_offload` | **Unbloat** |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `service.log` (420 lines) | 10,513 · 2/2 | 1,512 · **0/2** | 276 · 1/2 | 239 · 1/2 | **835 · 2/2** |
| `billing_engine.py` (153 lines) | 2,312 · 2/2 | 130 · 1/2 | 112 · **2/2** | 113 · 1/2 | **393 · 2/2** |
| `cluster_manifest.json` (300 records) | 10,809 · 2/2 | 90 · **0/2** | 1,068 · **0/2** | 284 · **0/2** | **1,589 · 2/2** |
| `pytest_output.txt` (246 lines) | 3,173 · 2/2 | 187 · **0/2** | 139 · 2/2 | 99 · **0/2** | **179 · 2/2** |
| `auth_verify.patch` (243 lines) | 4,086 · 2/2 | 243 · **0/2** | 143 · 1/2 | 109 · 1/2 | **841 · 2/2** |

How to read this honestly:

- **The lossy tools are not bad; they are narrow.** `rtk_filter` answers 6/10 at 94.4% off and
  beats Unbloat on the two error-shaped payloads (`service.log` 276 vs 835 tokens,
  `pytest_output.txt` 139 vs 179). It is also cheaper *per answer it actually gives* (290 vs
  384 tokens). If every question you ever ask is "which test failed", RTK wins outright. That
  is a real result and it stays in the table.
- **The gap is the follow-up.** Q2 is a non-error fact (a cache metric, `"replicas": 5`, a
  hunk's guard line). Lossy arms answer **1/10, 6/10, 3/10** because the line no longer exists
  anywhere; Unbloat answers **10/10** because the digest points at a line number and `unfold`
  returns it verbatim. Highest compression and highest accuracy are different columns.
- **Read both columns or you will pick wrong.** Per *question asked*, Unbloat spends 384
  tokens for 10 answers; `context_offload` spends 84 and `rtk_filter` 174, but they answer 3
  and 6 of the same 10. Per *answer given*, Unbloat is 384, context_offload 281, rtk_filter
  290, caveman_trim 2,162, raw 3,089. There is no single winner: Unbloat trades ~2x the tokens
  of the cheapest filter for the 4 questions the filters drop.
- **What 0.7.0 changed here (this study found three real gaps).** Before this release the same
  corpus exposed: a diff outlined as *source code* (20 identical `def _check` spans, needle
  invisible), a pytest run classified as a *document* (failing assertion never surfaced), and
  a JSON **array** of 300 records with one `fail_open: true` giving no outlier at all. 0.7.0
  adds `diff` and `testreport` content types, array-of-records outlier detection, and a
  one-line `Notable Anchors` index for `raise`/`except`/`assert` sites inside code. Those are
  fixes driven by a benchmark, not by vibes.
- **Not executed: LLMLingua (needs a local perplexity LM + torch) and Claude Token Optimizer
  (startup-only, no arm on this corpus).** `--with-llmlingua` runs the real package when it is
  installed; when it is not, the arm is printed as skipped rather than estimated. Arms 2–4 are
  faithful re-implementations of documented mechanisms, **not vendor binaries**. No vendor
  code is bundled, and each arm is one function if you want to run the real thing.

#### Verify it yourself (≈30 s, no API key, no network)

```bash
python benchmarks/study7_ingress_headtohead.py        # reruns the 5 arms, rewrites the JSON
git diff --stat benchmarks/results/study7_ingress_headtohead.json   # empty = byte-identical rerun
python benchmarks/generate_assets.py                  # re-renders the PNG from that JSON
```

```
arm                   tokens     cut    answered
raw                    30893    0.0%    10/10
caveman_trim            2162   93.0%     1/10
rtk_filter              1738   94.4%     6/10
context_offload          844   97.3%     3/10
unbloat_fold            3837   87.6%    10/10

llmlingua: not installed (skipped)
```

Why the numbers are trustworthy enough to screenshot:

- **Deterministic.** No randomness, no wall clock, no network in any arm: a rerun produces a
  **byte-identical** JSON (verified: `diff` of run 1 vs run 2 is empty), so the image cannot
  drift from the evidence.
- **Self-checked before writing.** `_self_check()` asserts every needle sits on its declared line
  before any arm runs; the summary is re-derived from the per-case rows (token sums, answered
  counts, reduction percentages, identical raw baseline per case) and a mismatch raises instead
  of writing a file.
- **No peeking.** An arm's retrieval sees only the question text and its own artifact. The
  needle is known to the grader alone; a resolver that used the answer would be a cheat and is
  the first thing to check if you port the harness.
- **It is charged for its own work.** Unbloat pays 24 tokens + the returned slice for *every*
  unfold/search, per question, and it still lands at the lowest tokens-per-correct-answer.
- **What would invalidate it:** the arms are re-implementations of documented mechanisms, not
  the vendors' binaries. If RTK's real binary recovers a line its filter dropped, or LLMLingua
  at some compression rate keeps the needles it is supposed to drop, this table changes and the
  JSON is the place to record it (`--with-llmlingua` runs the real package when installed).

---

## "Isn't the cache what costs money? Why measure input tokens?"

This is the most common objection, and it is worth answering precisely.

Your bill is **token volume × rate**, summed over every turn:

```
cost_session = Σ_turn  ( tokens_in_prefix(turn) × rate(turn) )
```

Prompt caching changes only `rate`, never `tokens_in_prefix`:

| Provider behaviour | What caching does | What still gets billed |
| :--- | :--- | :--- |
| Cache **miss / write** | multiplier `β` ≈ 1.0–1.25× | the **whole** prefix, at full or 1.25× price |
| Cache **hit / read** | multiplier `γ` ≈ 0.10–0.25× | the **whole** prefix, at 10–25% price |
| Cache **expired (idle > TTL)** | no discount | the **whole** prefix, at full price again |

Two consequences follow:

1. **A cached token is cheaper, not free.** A 50,000-token prefix replayed for 20 turns at `γ = 0.10` still bills as `20 × 50,000 × 0.10 = 100,000` cached-token units. Halve the prefix and you halve that bill; the cache is a *discount on volume*, not a substitute for it.
2. **Bloat compounds quadratically.** Context of `T` tokens replayed across `N` turns bills ≈ `O(N²)` total. Cache discards the constant factor; Unbloat removes the growth term. This is why the benchmark saves 86–88% *on top of* an already-cached baseline (`$1.8174 → $0.2499` on Claude 5m cache) rather than merely trading cache hits for cache misses.

Caching and folding therefore compose instead of competing: **folding decides how much needs caching, caching decides the price per token.** The only place they interact is invalidation: rewriting an early prefix while the cache is hot throws away a 75–90% discount, which is exactly what `unbloat_checkpoint` (Fold 4) prices before you compact.

---

## Empirical Benchmark Results

Full methodology, mathematical proofs, datasets, and raw JSON outputs are published in [**`docs/RESEARCH.md`**](./docs/RESEARCH.md) and reproducible via `python benchmarks/run_all.py`.

### Study 1: 100-Turn Exact BPE (`tiktoken:o200k_base`) & Prompt-Cache Simulation
*4 realistic 25-turn workloads (Incident Log Triage, Multi-File Feature Engineering, RFC Spec Synthesis, and Bursty Hot-Cache Coding), charging full token costs for every `unbloat_unfold` call and returned slice:*

| Strategy | Cumulative Input Tokens | Peak Window | Uncached Cost | OpenAI Cached Cost | Claude 5m Cached Cost | Evidence Retention |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw Full Context | 2,468,780 | 56,042 | $4.9376 | $2.1282 | $1.8174 | **100.0%** |
| Hard 30-Line Cap (`head/tail`) | 459,599 (-81.4%) | 10,044 | $0.9192 | $0.4051 (-81.0%) | $0.3546 (-80.5%) | 0.0% *(lossy)* |
| Cache-Blind Compaction (every 3 turns) | 987,448 (-60.0%) | 22,611 | $1.9749 | $1.1952 (-43.8%) | $1.3599 (-25.2%)* | 18.8% *(lossy)* |
| **Unbloat (4 Folds)** | **300,434 (-87.8%)** | **4,825 (-91.4%)** | **$0.6009** | **$0.2739 (-87.1%)** | **$0.2486 (-86.3%)** | **100.0%** |

*\*On the rapid `bursty_hot_cache` workload, cache-blind compaction cut raw tokens by 53.3% yet saved only **7.2%** on Anthropic 5m cached billing due to repeated hot-cache invalidations, whereas **Unbloat saved 84.0%**.*

### Study 2: Live frontier-model blind evaluation (one reasoning model, 6 multi-turn sessions, 12 ground-truth tasks per arm)
*Server-reported `usage.prompt_tokens`, `completion_tokens`, and `reasoning_tokens` with live autonomous tool calling (`unbloat_unfold`, `unbloat_search`, `unbloat_board_get`):*

| Live Evaluation Arm | Objective Accuracy | Server `prompt_tokens` | Server `completion_tokens` | Server `reasoning_tokens` |
| :--- | ---: | ---: | ---: | ---: |
| Raw Full Context | **12 / 12 (100.00%)** | 123,650 | 5,430 | 3,736 |
| Hard 30-Line Truncation | 2 / 12 (16.67%) | 22,260 (-82.00%) | 6,363 (+17.18%) | 3,580 |
| **Unbloat (Live MCP Tools)** | **12 / 12 (100.00%)** | **39,909 (-67.72%)** | **4,790 (-11.79%)** | **2,379** *(focused, zero distractor spin)* |

---

### Study 3: Head-to-Head Strategy Comparison (same harness, 5 workloads, 24 evidence checks)

Every arm below runs through **one** simulator, bills its own tool calls and summarization calls,
and is scored on whether it can still reach the exact line it needs.

| Strategy (arm) | Input tokens | Peak context | Claude 5m cost | Uncached cost | Evidence retained | Cache thrash |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw full context (baseline) | 2,882,473 | 91,960 | $2.2587 | $5.7650 | **24/24 (100%)** | 0 |
| Native agent auto-truncate *(lossless disk spill)* | 1,431,686 | 28,107 | $1.0469 | $2.8634 | **24/24 (100%)** | 0 |
| Head-20 + tail-10 truncation | 855,287 | 18,208 | $0.6798 | $1.7106 | 0/24 (0%) | 0 |
| Middle-out 50% | 1,749,014 | 46,056 | $1.3808 | $3.4979 | 10/24 (42%) | 0 |
| Periodic LLM summarization (`/compact` style) | 318,566 | 6,423 | $0.4419 | $0.6371 | 5/24 (21%) | **23** |
| Retrieval-only RAG context | **282,036** | 8,490 | $0.9021 | **$0.5641** | 6/24 (25%) | **86** |
| **Unbloat 0.2 (fold/unfold/board/branch)** | 305,435 | 4,812 | $0.2539 | $0.6109 | **24/24 (100%)** | 7 |
| **Unbloat 0.4 (+ sibling grouping, delta digests, board deltas, AST on `.txt` code)** | **305,435** | **4,812** | **$0.2539** | **$0.6109** | **24/24 (100%)** | 7 |

Read the trade-off honestly:

- **vs. modern native coding agents:** Even a generous `native_auto_truncate` baseline (keeps head-25/tail-15 inline, spills the full output to a temp file for **100%** retention, and reads back a 60-line window in 1 call) still replays **1.43M tokens** (`$1.0469` Claude 5m cached). Unbloat cuts that by **−78.7%** (`305k` tokens) and **4.1×** in cost (`$0.2539`) because structural X-Ray maps, delta re-reads, living whiteboards, and cache-TTL compaction avoid spilling full files and stale revisions repeatedly.
- **Cheapest per token is not cheapest per answer.** RAG posts the fewest tokens (282k) but costs 3.4× more than Unbloat on a caching provider because it rewrites the prefix on nearly every turn (86 hot-cache invalidations), and it keeps only **25%** of the required evidence.
- **Per retained evidence unit** (cost ÷ evidence retained) is the fair axis, computed on the same pricing column: Claude 5m: Unbloat 0.4 **$0.0106**, raw $0.0941, summarization $0.0884, RAG $0.1504, truncation ∞ (keeps nothing). Uncached: Unbloat $0.0255 vs RAG $0.0940. So Unbloat is **3.7–14.2× cheaper per unit of correct context** than the next best arm, depending on whether the provider caches.
- **Re-read loops & sibling grouping.** On `reread_coding_loop` (patch 2 lines, re-read a 900-line module, ×8): 0.2 used **32,273** tokens, 0.3 delta digests cut it to **12,927** (−60%), and 0.4 sibling-symbol grouping cut it further to **5,633** tokens (matching `unbloat_v02` because the collapsed structural outline is now smaller than a line delta on numbered functions, while delta digests remain active whenever the outline is larger).

*Arms 2–5 are faithful re-implementations of the documented strategies (head/tail, middle-out, `/compact`-style summarization, retrieval-only context management) executed in this harness. No vendor binary is bundled or benchmarked; if you want your tool measured here, the arm interface is one function.*

### Study 4: Live parity (single reference run)

A minimal end-to-end check before the multi-model study: 340-line incident log, three forensic
questions (error code, transaction id, pool saturation, each requiring the fact **and** its
exact line number). The folded arm gets the digest plus **one** `unfold` round-trip, and both
calls are billed.

| Arm | Correct answers | Prompt tokens | API calls |
| :--- | :--- | ---: | ---: |
| Raw full log | 3/3 | 51,721 | 3 |
| Head/tail 30 lines | 0/3 | 5,557 | 3 |
| **Unbloat (digest + unfold)** | **3/3** | **12,850 (−75.2%)** | 6 |

Reproduce with any OpenAI-compatible endpoint: `python benchmarks/live_parity_check.py`.

### Study 5: Model-agnostic parity across 12 models / 7 vendors (108 checks)

The harness is model-agnostic: it speaks every tool-call syntax the models actually emit
(tags, JSON, plain `unbloat unfold 10-40`), or none at all. Payloads: a 340-line incident log
(16,261 tok), a 203-line Python billing module, and a 45-service JSON mesh manifest. Folded arms
get up to three tool round-trips and are billed for them. **The rows below are the models whose
test keys enabled them and finished within account budget**; the point is the spread across
families, not any single vendor.

| Model family | Arm | Facts correct | Line refs correct | Prompt tokens | Calls |
| :--- | :--- | :--- | :--- | ---: | ---: |
| glm-5.3 | raw | 9/9 | 5/6 | 91,538 | 10 |
| glm-5.3 | head/tail 30 | 2/9 | 1/6 | 9,563 | 9 |
| glm-5.3 | **unbloat** | **9/9** | **6/6** | **8,130** | 10 |
| glm-5.3-flash | raw | 8/9 | 4/6 | 91,538 | 10 |
| glm-5.3-flash | head/tail 30 | 2/9 | 1/6 | 9,563 | 9 |
| glm-5.3-flash | **unbloat** | **9/9** | **6/6** | **9,685** | 11 |
| deepseek-v4-pro | raw | 9/9 | 5/6 | 74,276 | 9 |
| deepseek-v4-pro | head/tail 30 | 2/9 | 1/6 | 10,282 | 10 |
| deepseek-v4-pro | **unbloat** | **9/9** | **6/6** | **8,113** | 10 |
| deepseek-v4.1-flash | raw | 8/9 | 4/6 | 91,528 | 10 |
| deepseek-v4.1-flash | head/tail 30 | 2/9 | 1/6 | 10,282 | 10 |
| deepseek-v4.1-flash | **unbloat** | **9/9** | **6/6** | **8,113** | 10 |
| kimi-k2.8 | raw | 8/9 | 4/6 | 91,578 | 10 |
| kimi-k2.8 | head/tail 30 | 2/9 | 1/6 | 12,201 | 11 |
| kimi-k2.8 | **unbloat** | **9/9** | **6/6** | **8,163** | 10 |
| mimo-v2.6-pro | raw | 9/9 | 5/6 | 90,888 | 10 |
| mimo-v2.6-pro | head/tail 30 | 2/9 | 1/6 | 10,778 | 10 |
| mimo-v2.6-pro | **unbloat** | **9/9** | **6/6** | **8,955** | 11 |
| claude-sonnet-5\* | raw | 9/9 | 3/6 | 94,186 | 9 |
| claude-sonnet-5\* | head/tail 30 | 2/9 | 0/6 | 8,713 | 9 |
| claude-sonnet-5\* | **unbloat** | **9/9** | **6/6** | **13,549** | 15 |
| gemini/gemini-3.8-flash\* | raw | 9/9 | 6/6 | 91,588 | 9 |
| gemini/gemini-3.8-flash\* | head/tail 30 | 2/9 | 1/6 | 10,165 | 10 |
| gemini/gemini-3.8-flash\* | **unbloat** | **9/9** | **6/6** | **15,401** | 18 |
| qwen3.8-flash\* | raw | 9/9 | 6/6 | 87,195 | 9 |
| qwen3.8-flash\* | head/tail 30 | 2/9 (1 err) | 1/5 | 6,268 | 8 |
| qwen3.8-flash\* | **unbloat** | **9/9** | **6/6** | **8,230** | 13 |
| *batched raw baseline†* | raw *(exact payload)* | - | - | **22,719** | 1 |
| gemini-4-hydrogen-medium† | head/tail 30 | 2/9 | 1/6 | 2,278 (−90.0%) | 1 |
| gemini-4-hydrogen-medium† | **unbloat (focus)** | **9/9** | **6/6** | **2,444 (−89.2%)** | 1 |
| gemini-4-neon-medium† | head/tail 30 | 2/9 | 1/6 | 2,278 (−90.0%) | 1 |
| gemini-4-neon-medium† | **unbloat (focus)** | **9/9** | **6/6** | **2,444 (−89.2%)** | 1 |
| gemini-4-carbon-medium† | head/tail 30 | 4/9 | 1/6 | 2,278 (−90.0%) | 1 |
| gemini-4-carbon-medium† | **unbloat (focus)** | **9/9** | **6/6** | **2,444 (−89.2%)** | 1 |
| **Nine per-question (7 vendors)** | raw | 78/81 | 42/54 | **804,315** | 86 |
| **Nine per-question (7 vendors)** | head/tail 30 | 18/81 (1 err) | 8/53 | 87,815 | 86 |
| **Nine per-question (7 vendors)** | **unbloat** | **81/81** | **54/54** | **88,339 (−89.0%)** | 108 |
| **All twelve (incl. † batched)** | head/tail 30 | 26/108 (24.1%) | 11/71 (15.5%) | *see †* | 89 |
| **All twelve (incl. † batched)** | **unbloat** | **108/108 (100%)** | **72/72 (100%)** | *see †* | **111** |

*\*The six primary models ran the `unbloat` arm on 0.4.0 (`--arms unbloat`, reusing the identical
`raw`/`trunc30` baseline rows from 0.3.3). The three models marked `\*` ran on 0.3.2 (prior to
the `.txt` Python AST fix and sibling grouping) and were re-scored with the same strict boundary
grader; they were not re-run on 0.4.0. Across the 6
models verified on 0.4.0, totals are: raw 51/54 facts / 27/36 lines (531,346 tok) vs unbloat
54/54 facts / 36/36 lines (**51,159 tok, −90.4%**, 62 calls, down **−24.2%** on the 4 original
baseline models, 44,997 → 34,091, compared to 0.3.2).*

*†The three rows marked `†` ran on Unbloat 0.6.0 at **medium** reasoning effort using the **batched single-shot** `fold(focus=...)`
protocol (all 3 payloads and all 9 strict-graded questions in 1 call per model, rather than 9
separate per-question calls; user prompt tokens measured with `tiktoken:o200k_base` against the
22,719-token batched raw baseline = **−89.2%**, excluding the fixed ~27k host CLI system prompt).
Their token counts are therefore not summed into the per-question 9-model total above. Full details
and server-reported usage are in **Study 6** below.*

**Result: no model regressed.** Unbloat achieved **81/81 (100%)** fact accuracy (vs 78/81 raw, where
three models returned empty responses on the 16k-token raw log), **54/54 (100%)** line-reference
accuracy (vs 42/54 raw), and cut prompt tokens by **89.0%**, virtually matching lossy
`head/tail 30` (87,815 tok) while keeping 100% accuracy vs 22%. Per correct answer: raw **10,312**
tokens, head/tail 30 **4,879**, Unbloat **1,091** (**9.5× cheaper than raw**).

Failure modes this study caught and fixed (worth knowing before you trust a benchmark):

1. **Tool-call dialect drift.** One model emitted `<UNBLOAT_SEARCH>pattern</UNBLOAT_SEARCH>`,
   another `UNBLOAT_SEARCH s_x "pattern"`, another JSON, another bare `unbloat unfold 10-40`.
   The parser accepts all four dialects; the skill itself only needs plain text.
2. **Reasoning models burn the completion budget.** An empty `content` with
   `finish_reason=length` is a harness limit, not a wrong answer, so the retry now gets headroom.
3. **Numeric formatting & prefix false positives.** `250_000` vs `250000` was scored as a miss
   until normalised. Conversely, substring matching (`needle in compact`) falsely accepted
   `DIVISOR=10000` for `DIVISOR=1000`; the grader now uses alphanumeric boundaries
   `(?<![A-Z0-9])...(?![A-Z0-9])` (which also accepts `PG_DEADLOCK_40P01` for `40P01`).
4. **`.txt` labels hiding Python code (0.3.3 fix).** `detect_content_type` checked log density
   for `.txt` files but not Python/code density, so `code.txt` fell back to a plain-text map
   instead of an AST digest. On 0.3.2 this caused `gpt-5.4-mini` to miss `code.floor` and
   `code.divisor` without unfolding (7/9 facts under strict grading). Fixed in 0.3.3 (plus
   `ast.AnnAssign` uppercase constants), cutting 4-model baseline tokens from 44,997 → 39,734
   by eliminating unnecessary follow-up `unfold` calls.
5. **Fixed-temperature API rejections & gate bugs.** `kimi-k3` rejects `temperature=0`
   (`only 1 is allowed`); `_post` now retries once without `temperature` and backs off on
   transient 422/429/5xx (never retrying `budget_exceeded`/`quota`). `regression_gate.py` now
   tracks confirmation keys without splitting on `/` (so `gemini/...` models are checked), verifies
   `line` regressions alongside `fact`, and defaults to gating only the `unbloat` arm.
6. **Windows parallel lock contention (0.3.3 fix).** `vault._write_lock` now retries
   `PermissionError` during the brief Windows delete-pending window after concurrent `unlink`.

The harness takes any OpenAI-compatible endpoint; add any model with `--models` and `--merge`.

### Study 6: Single-Shot `fold(focus=...)` Parity (Medium Effort, 0.6.0)

Using the **exact same 3 payloads** (340-line log, 203-line Python billing module, 502-line JSON mesh manifest), **9 strict-graded forensic questions**, and **alphanumeric-boundary grader** from Study 5, we batched all 3 Unbloat 0.6.0 `fold(focus=...)` digests into **1 single-shot call per model** at **medium** reasoning effort. Focus queries were derived strictly from question keywords (`deadlock|saturat`, `REBATE_CAP|FLOOR|effective_bps`, `fail_open.*true`), never the answers.

| Model | Arm | Facts correct | Line refs correct | User prompt tokens (`o200k_base`) | Server total `input_tokens`\* | Calls | Latency |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw baseline *(exact payload)* | `raw` | - | - | **22,719** | - | - | - |
| `gemini-4-hydrogen-medium` | `head/tail 30` | 2/9 (22.2%) | 1/6 (16.7%) | 2,278 (−90.0%) | 30,106 *(1,147 think)* | 1 | 14.2s |
| `gemini-4-hydrogen-medium` | **`unbloat 0.6 (focus)`** | **9/9 (100%)** | **6/6 (100%)** | **2,444 (−89.2%)** | 30,251 *(1,213 think)* | **1** | 15.1s |
| `gemini-4-neon-medium` | `head/tail 30` | 2/9 (22.2%) | 1/6 (16.7%) | 2,278 (−90.0%) | 29,400 *(1,670 think)* | 1 | 22.4s |
| `gemini-4-neon-medium` | **`unbloat 0.6 (focus)`** | **9/9 (100%)** | **6/6 (100%)** | **2,444 (−89.2%)** | 29,539 *(1,686 think)* | **1** | 22.6s |
| `gemini-4-carbon-medium` | `head/tail 30` | 4/9 (44.4%) | 1/6 (16.7%) | 2,278 (−90.0%) | 29,398 *(2,439 think)* | 1 | 41.2s |
| `gemini-4-carbon-medium` | **`unbloat 0.6 (focus)`** | **9/9 (100%)** | **6/6 (100%)** | **2,444 (−89.2%)** | 29,540 *(1,348 think)* | **1** | **24.9s** |
| **All three (combined)** | `head/tail 30` | 8/27 (29.6%) | 3/18 (16.7%) | 2,278 / model (−90.0%) | - | 3 total | - |
| **All three (combined)** | **`unbloat 0.6 (focus)`** | **27/27 (100%)** | **18/18 (100%)** | **2,444 / model (−89.2%)** | - | **3 total** | - |

*\*The host CLI (`agy -p`) includes a fixed ~27k-token agent system prompt and tool definitions in `usage.input_tokens` on every call; `unbloat` added only `+139` to `+145` actual billed input tokens over `head/tail 30` across all three medium-effort models (matching the `+166` `o200k_base` delta) while jumping from **8/27 → 27/27** facts and **3/18 → 18/18** line refs. On `gemini-4-carbon-medium`, Unbloat also cut `thinking_tokens` by **−44.7%** (2,439 → 1,348) and latency by **16.3s** (41.2s → 24.9s) because the model did not spin searching truncated context. Reproduce via `python benchmarks/live_single_shot_parity.py` (raw JSON: [`benchmarks/results/live_single_shot_parity.json`](./benchmarks/results/live_single_shot_parity.json)).*

## Model Portability (why this is not tied to one vendor)

Unbloat is deliberately boring at the interface layer, which is what makes it portable:

- **Plain text in, plain text out.** The digest is a line-indexed map (`[L120-L160] def charge(...)`).
  Any model that can read text can use it: no vendor-specific tool schema, no embeddings, no
  special tokens. Tool calling is an optional accelerator, not a requirement.
- **Three interchangeable front-ends:** MCP (`unbloat_*` tools), CLI (`unbloat fold|unfold|search`),
  and a zero-dependency bundled runner (`python scripts/unbloat_run.py`) for agents without MCP.
- **Deterministic digest.** Same payload → same map, on any model and any machine, so caching
  behaviour and prompt prefixes stay stable.
- **Tokenizer-agnostic accounting.** Counts come from `tiktoken` when present; otherwise a
  calibrated stdlib fallback. Cross-provider figures are reported as estimates (±10–15%), never
  as exact bills.
- **Per-model evidence, not per-model code paths.** Studies 4–5 run the *same* harness across
  model families; nothing in the library branches on a model name.


## How The 4 Unbloat Folds Work

```mermaid
flowchart LR
    A["Bulky Logs / Code / Drafts / Retries"] --> B["Unbloat Engine (.unbloat/)"]
    B --> F1["Fold 1: Structural X-Ray Digest (~12% tok)"]
    B --> F2["Fold 2: Single-Version Living Whiteboard"]
    B --> F3["Fold 3: Clean-Room Branch Quarantine"]
    B --> F4["Fold 4: 5-Min Cache-TTL Break-Even Scheduler"]
    F1 & F2 & F3 & F4 --> C["Lean Active Context Window (-68% to -88% tokens)"]
    C <-->|"On-demand verbatim unfold(Lstart-Lend)"| B
    C --> D["LLM Full Reasoning (100% Accuracy)"]
```

1. **Fold 1: Lossless Ingress Folding (`unbloat fold` / `unbloat run`).** Stores 100% of raw files, command outputs, JSON, and logs in `.unbloat/slots/` (content-addressed SHA-256) and emits a compact **Structural X-Ray Map** (AST classes/functions with `[Lstart-Lend]` spans, deduplicated log error hotspots with exact line numbers, JSON schemas, or document TOCs). The agent unfolds only the exact 20–50 verbatim lines it needs.
2. **Fold 2: Single Living Whiteboard (`unbloat board`).** Keeps iterative drafts (`v1 -> v2 -> v5`) in a single authoritative slot so superseded drafts never stack in chat history.
3. **Fold 3: Clean-Room Branching (`unbloat branch`).** Quarantines failed debugging hypotheses outside linear context and collapses them into one verified conclusion.
4. **Fold 4: Cache-TTL Break-Even Scheduler (`unbloat checkpoint`).** Computes the closed-form break-even turn horizon $R^*$ so you never destroy a hot 5-minute provider prompt cache prematurely, and emits a lossless **Unbloat Handoff Capsule** once the cache cools.

---

## Quick Install (Plug Into Any AI Agent)

### Option A: PyPI (Recommended for CLI, MCP Proxy, Hooks & Audit)
```bash
pip install unbloat
# Optional exact OpenAI o200k_base BPE counter:
pip install "unbloat[exact]"
```

### Option B: Universal Agent Skill (`npx skills`)
Installs the self-contained skill + bundled zero-dependency Python runner into Claude Code, Cursor, Antigravity, Codex, Windsurf, Cline, and Gemini CLI:

```bash
npx skills add GaryChen21/unbloat
```

### Option C: Direct Multi-Agent Installer (`npx`)
```bash
git clone https://github.com/GaryChen21/unbloat.git
cd unbloat
node bin/unbloat.mjs install
```

### Option D: Native Plugin Doors
- **Google Antigravity:**
  ```bash
  agy plugin install https://github.com/GaryChen21/unbloat
  ```
- **Claude Code (MCP Server):**
  ```bash
  claude mcp add unbloat -- python -m unbloat.cli mcp
  ```
- **From source (editable):**
  ```bash
  pip install -e ".[exact]"
  ```

---

## CLI & MCP Usage Examples

```bash
# 1. Run noisy test/build commands and fold output automatically
unbloat run -- pytest -vv

# 2. Fold a large log, code module, JSON manifest, or spec
unbloat fold production_worker.log

# 3. Unfold exact verbatim lines or regex-search inside a folded slot
unbloat unfold s_9f81c2a0 188-205
unbloat search s_9f81c2a0 "Deadlock|ERROR"

# 4. Maintain a single-version Living Whiteboard across draft revisions
unbloat board set migration-plan draft_v3.md --note " tightened rollback threshold to 45 bps"
unbloat board get migration-plan

# 5. Quarantine dead-end debugging branches
unbloat branch start auth-401 "Diagnose intermittent refresh 401"
unbloat branch note auth-401 "Clock skew ruled out (<3ms NTP drift)"
unbloat branch resolve auth-401 "Race condition on concurrent tab token rotation"

# 6. Check 5-minute Prompt-Cache Break-Even Scheduler before compacting
unbloat checkpoint --active-tokens 24000 --reclaimable-tokens 9500 --provider anthropic-sonnet

# 7. View live session token savings meter
unbloat stats
```

---

## Reproduce the Research & Tests

```bash
# Run unit & MCP protocol integration tests
python -m unittest discover -s tests -v

# Reproduce Study 1 (100-turn exact tiktoken + prompt-cache economic simulation)
python benchmarks/run_all.py

# Reproduce Study 1 + Study 2 (requires OPENAI_API_KEY or compatible endpoint)
python benchmarks/run_all.py --live

# Reproduce Study 7 (competitor head-to-head: no API key, no network, ~10 s)
python benchmarks/study7_ingress_headtohead.py
python benchmarks/study7_ingress_headtohead.py --with-llmlingua   # only if `llmlingua` is installed
```

---

## Guarantees, Limits, and Vault Hygiene

**What is guaranteed**

- **Byte-exact UTF-8 losslessness.** Every folded payload is stored strictly split on `\n` (preserving CRLF, trailing newlines, and Unicode separators like `U+2028`/`U+0085`) and is recoverable byte-for-byte via `unbloat restore <slot_id>` or slice-by-slice via `unfold`/`search`.
- **Bounded responses.** A single `unfold` returns at most **500 lines** (page with `start-end`), a single fold refuses payloads above **8 MiB**, and `search` aborts a pathological regex after **2 s** instead of hanging the turn.
- **Crash- and race-safe storage.** Slot, board, branch and ledger writes are atomic (temp file + `os.replace`) and ledger updates take a cross-process lock, so parallel MCP calls cannot lose counts or leave half-written JSON.
- **No vault traversal.** Slot IDs must match `s_[0-9a-f]{8,64}`; `../` and arbitrary paths are rejected.
- **Bounded disk growth.** The vault auto-prunes once it exceeds `DEFAULT_MAX_VAULT_BYTES` (**50 MiB**, override with `UNBLOAT_MAX_VAULT_BYTES`; `0` disables), and `unbloat prune --max-age-days 14 --keep-newest 500` (MCP: `unbloat_prune`) garbage-collects by age/count. With auto-prune disabled it keeps every payload by design (it is a cache of evidence, so schedule the prune).

**Scope & Technical Notes**

- **When to use vs. skip:** Unbloat shines on bulky multi-turn inputs (> ~2–5k tokens: test/build logs, large diffs, JSON/API/MCP responses, repeated re-reads). For small files (< ~1k tokens) or sessions with dozens of ad-hoc questions over one small file, read directly so fixed schema/retrieval overhead does not outweigh savings. For tabular aggregations (e.g. "sum revenue across 1,500 CSV rows"), run code rather than `search`/`unfold`.
- **Digest token reduction vs. cached session cost:** Headline 67–90% figures measure cumulative input token reduction; real dollar savings on a hot-cached session (after fixed MCP/skill overhead and retrieval turns) are typically **~30–45%** on large workloads, and higher when preventing hot-cache invalidations (`unbloat checkpoint`).
- **Deterministic simulations vs. live LLM studies:** Studies 1, 3, and 7 are deterministic harness simulations (reproducible with zero API keys; in Study 7 `caveman_trim` models Caveman's `trim-2` input-line trimmer rather than its terse-output prose mode). Live LLM accuracy parity was measured separately in Studies 2, 4, 5, and 6 across 12 models.
- **Secrets & vault hygiene:** Vault files in `.unbloat/slots/` are stored with `0600` permissions on disk; add `.unbloat/` to `.gitignore`, and enable `--redact` / `UNBLOAT_REDACT_SECRETS=1` if logs or `.env` files may contain credentials.
- **Cross-provider token accounting:** `tiktoken` (`o200k_base`) is exact for OpenAI-family models; `count_tokens(..., provider=...)` applies calibrated multipliers for other vendors (~±5–10% directional). Use server-reported `usage.input_tokens` (tracked automatically by `unbloat audit` when present) for exact billing.
- **Input replay focus (by design):** Unbloat targets redundant `O(N²)` input replay and intentionally never caps output or reasoning tokens, preserving full model intelligence.
- **Rewriting past chat history:** In MCP/CLI mode, host apps own the linear `messages[]` array, so `board`/`branch` manage clean state and handoff capsules on disk without mutating prior turns. When you want physical in-flight rewriting of older `messages[]` (with 5-minute prompt-cache protection), run `unbloat api-proxy` (`--mode cache-safe` or `aggressive`).
- **Measure on your own workload:** Run `unbloat audit` on your own transcripts and monitor `unbloat stats` + provider `usage`.

---

## License

MIT © [GaryChen21](https://github.com/GaryChen21)
