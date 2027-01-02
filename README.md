<!-- mcp-name: io.github.GaryChen21/unbloat -->
# Unbloat

> Don't cut your AI's context window with scissors. Unbloat it, losslessly.

Unbloat is a context firewall for AI coding agents. It folds bulky logs, files and tool output
into a short, line-indexed digest, keeps every original UTF-8 byte in a local vault, and lets the
model pull any line back verbatim. It also prices the 5-minute prompt cache before anything is
compacted, so a saving does not turn into a cache-invalidation bill.

**67.7% to 90.4% fewer input tokens. 100% accuracy parity in every study. Zero required
dependencies.** Works as an Agent Skill (`SKILL.md`), an MCP server, a transparent stdio proxy
for any MCP server, an HTTP proxy for the model APIs, a CLI, and hooks for agents that support
tool hooks. Nothing in the folding engine branches on a model name or a provider.

[![PyPI version](https://img.shields.io/pypi/v/unbloat.svg?color=10b981)](https://pypi.org/project/unbloat/)
[![PyPI Downloads](https://static.pepy.tech/badge/unbloat)](https://pepy.tech/projects/unbloat)
[![CI](https://github.com/GaryChen21/unbloat/actions/workflows/ci.yml/badge.svg)](https://github.com/GaryChen21/unbloat/actions/workflows/ci.yml)
[![CodeQL](https://github.com/GaryChen21/unbloat/actions/workflows/codeql.yml/badge.svg)](https://github.com/GaryChen21/unbloat/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](./pyproject.toml)
[![MCP Compatible](https://img.shields.io/badge/MCP-Stdio%202025--06--18-00A67E.svg)](./mcp_config.json)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skill-Universal-orange.svg)](./skills/unbloat/SKILL.md)
[![Glama MCP Server](https://glama.ai/mcp/servers/GaryChen21/unbloat/badges/score.svg)](https://glama.ai/mcp/servers/GaryChen21/unbloat)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/garychen21/unbloat)
[![Security: A - Skills Directory](https://www.skillsdirectory.com/api/skills/garychen21-unbloat/badge)](https://www.skillsdirectory.com/skills/garychen21-unbloat)

Works with any MCP-capable agent and any OpenAI- or Anthropic-compatible endpoint. Setups in
use today include **Claude Code, Google Antigravity, Cursor, Codex, Gemini CLI, Claude Desktop,
Windsurf, VS Code Copilot, Cline, OpenCode, Kilo Code, Kiro, Aider, and Hermes**, and the bundled
runner needs no MCP host at all.

<img src="https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/03_terminal_fold_focus.svg" width="1120" height="690" alt="Editorial measurement plate: 16,261 input tokens from a 340-line incident log fold into 397 digest tokens (-97.6%) with exact line anchors and verbatim unfold" />

*Rendered live from `benchmarks/datasets/workloads.py:make_microservice_log` via `UnbloatVault.fold()` and `unfold()` (`v0.9.26`): 16,261 tokens of worker log fold into a 397-token line-indexed digest (-97.6%) with error and warning coordinates intact, while `unfold` returns exact lines verbatim and `restore()` stays 100% byte-identical.*

## Install and 30-second quickstart

```bash
# 1. Install (zero external dependencies; add "unbloat[exact]" for OpenAI o200k_base BPE)
pip install unbloat

# 2. Wire Unbloat MCP into your editor/agent (safe dry-run without --apply; creates .bak backup)
unbloat setup --client cursor --apply       # or: claude-code | codex | antigravity | windsurf | opencode | claude-desktop

# 3. Verify runtime, vault, .unbloat.toml, and detected clients (100% read-only)
unbloat doctor

# 4. Optional: scaffold project rules (.unbloat.toml) and audit local session transcripts offline
unbloat init --preset web3                  # presets: default | web3 (onchain) | k8s | security
unbloat audit
```

Other zero-touch ways to drop Unbloat in without changing your workflow:

```bash
# Wrap any noisy downstream MCP server and auto-fold bulky tool replies (>400 tokens)
unbloat mcp-proxy --label github -- npx -y @modelcontextprotocol/server-github

# Fold a bulky file or log and inline matching lines in one round-trip
unbloat fold worker.log --focus "deadlock|saturat"

# Print ready-to-paste PreToolUse/PostToolUse hooks for Claude Code
unbloat hook snippet --client claude-code

# Run a cache-TTL-aware HTTP reverse proxy in front of Anthropic or OpenAI APIs
unbloat api-proxy --upstream https://api.anthropic.com --mode cache-safe
# then set ANTHROPIC_BASE_URL=http://127.0.0.1:8787
```

| Surface | Command |
| :--- | :--- |
| PyPI (CLI, MCP server/proxy, hooks, audit) | `pip install unbloat` |
| Exact `o200k_base` tokenizer | `pip install "unbloat[exact]"` |
| 1-command MCP config merge | `unbloat setup --client <name> --apply` (preview first without `--apply`) |
| Universal Agent Skill | `npx skills add GaryChen21/unbloat` |
| Multi-agent installer | `node bin/unbloat.mjs install` after `git clone` |
| Google Antigravity | `agy plugin install https://github.com/GaryChen21/unbloat` |
| Pi Coding Agent | `pi install git:github.com/GaryChen21/unbloat` |
| Any MCP host (stdio server) | `python -m unbloat.cli mcp` (Claude Code: `claude mcp add unbloat -- python -m unbloat.cli mcp`) |
| Anything with a shell | `python skills/unbloat/scripts/unbloat_run.py fold file.log` (no install, no MCP) |
| From source | `pip install -e ".[exact]"` |

The Agent Skill route installs a self-contained skill plus a zero-dependency Python runner into
any skills-aware agent (Claude Code, Cursor, Antigravity, Codex, Windsurf, Cline, OpenCode,
Kilo Code, Kiro, Gemini CLI, Hermes). For hosts that use project-level JSON configs directly:

- **OpenCode** (`opencode.json` or `~/.config/opencode/opencode.json`): run `unbloat setup --client opencode --apply` or add `"unbloat": {"type": "local", "command": ["python", "-m", "unbloat.cli", "mcp"]}` under `"mcp"`.
- **Kilo Code** (`mcp_settings.json` or `.kilocode/mcp.json`): add `"unbloat": {"command": "python", "args": ["-m", "unbloat.cli", "mcp"]}` under `"mcpServers"`.
- **Kiro** (`.kiro/settings/mcp.json` or `~/.kiro/settings/mcp.json`): add `"unbloat": {"command": "python", "args": ["-m", "unbloat.cli", "mcp"]}` under `"mcpServers"`.

## Head-to-head proof (Study 7 and how it compares)

![Tokens cut against questions answered for raw, Caveman trim, RTK filter, Context Mode offload and Unbloat fold](https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/05_study7_headtohead.png)

*Every bar, percentage and `n/10` is read out of
[`benchmarks/results/study7_ingress_headtohead.json`](./benchmarks/results/study7_ingress_headtohead.json).
Bars are square-root scaled so the cheaper arms stay visible; token counts are printed on each
row.*

Five payloads an agent actually receives (a 420-line service log, a 153-line Python module, a
300-record JSON manifest, a pytest run, a 243-line diff), two questions each, 10 in total. Q1 is
the incident question, Q2 a follow-up about a different hidden line. Each arm gets the same
first pass, billed once; every retrieval round-trip is billed at **24 tokens plus the returned
slice**. An arm's retrieval sees only the question text and its own artifact.

| Arm (models the tool below) | Tokens | Cut vs raw | Questions answered | Token per correct answer |
| :--- | ---: | ---: | ---: | ---: |
| Raw full payload (control) | 30,893 | - | **10/10 (100%)** | 3,089 |
| `caveman_trim`: keep lines the ask overlaps (Caveman `trim-2`) | 2,162 | **−93.0%** | 1/10 (10%) | 2,162 |
| `rtk_filter`: error/assert lines + head/tail (RTK) | 1,738 | **−94.4%** | 6/10 (60%) | 290 |
| `context_offload`: store locally, grep top-k on query (Context Mode) | 844 | **−97.3%** | 3/10 (30%) | 281 |
| **`unbloat_fold`: lossless digest + unfold/search** | **3,837** | **−87.6%** | **10/10 (100%)** | **384** |
| `llmlingua` (real package) | - | *not run here* | - | - |

Per payload (tokens / questions answered):

| Payload | Raw | `caveman_trim` | `rtk_filter` | `context_offload` | **Unbloat** |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `service.log` (420 lines) | 10,513 · 2/2 | 1,512 · **0/2** | 276 · 1/2 | 239 · 1/2 | **835 · 2/2** |
| `billing_engine.py` (153 lines) | 2,312 · 2/2 | 130 · 1/2 | 112 · **2/2** | 113 · 1/2 | **393 · 2/2** |
| `cluster_manifest.json` (300 records) | 10,809 · 2/2 | 90 · **0/2** | 1,068 · **0/2** | 284 · **0/2** | **1,589 · 2/2** |
| `pytest_output.txt` (246 lines) | 3,173 · 2/2 | 187 · **0/2** | 139 · 2/2 | 99 · **0/2** | **179 · 2/2** |
| `auth_verify.patch` (243 lines) | 4,086 · 2/2 | 243 · **0/2** | 143 · 1/2 | 109 · 1/2 | **841 · 2/2** |

### How the five tools compare

Five tools are usually put in the same box. They all aim at a smaller bill, but they cut
different parts of it, and four of them cut lossily: the text that answered the second question
is gone. Claims are quoted from each project's own README (retrieved 19 Dec 2026).

| Tool | What it actually cuts | Its own headline claim | Lossless? | The question it cannot answer |
| :--- | :--- | :--- | :--- | :--- |
| [**Caveman**](https://github.com/JuliusBrussee/caveman) (`JuliusBrussee/caveman`) | assistant prose (terse style) + `trim` lines from inputs | "42.9% cheaper" whole Claude Code sessions over 32 tasks; "397 → 76 tokens" for one test run; `trim-2` "keeps only the lines your ask needs" | **No** (trimmed lines are dropped) | "show me line 212 of that log" (after trim, it is gone) |
| [**RTK**](https://github.com/rtk-ai/rtk) (`rtk-ai/rtk`) | command output from 100+ dev commands, via a Rust CLI/hook | "up to 90% less command output"; its own README notes "a 90% cut in command output is not a 90% cut in cost" and that token counts are **estimated as `bytes / 4`** | **No** (filtered to error/summary lines) | any non-error fact: a JSON outlier, a passing test's value, a diff hunk |
| [**Context Mode**](https://github.com/mksglu/context-mode) (`mksglu/context-mode`) | tool/MCP output, moved into a local SQLite sandbox | "median reply is 99.4% smaller" on 36 bench rows ≥10 KB | Storage lossless, **output query-gated** | questions you cannot phrase as a query; there is no verbatim line map to browse |
| [**LLMLingua**](https://github.com/microsoft/LLMLingua) (`microsoft/LLMLingua`) | prompt tokens, pruned by a small LM's perplexity | "up to 20x compression with minimal performance loss" | **No** (by design, it deletes low-information tokens) | anything the perplexity model judged unimportant; needs a local LM |
| [**Claude Token Optimizer**](https://github.com/nadimtuhin/claude-token-optimizer) (`nadimtuhin/claude-token-optimizer`) | session-startup files (`CLAUDE.md`, notes) | "startup drops from ~11,000 tokens to ~800 (93% less)" | No (notes moved to side files) | the whole recurring stream: it is a **one-time** startup saving, not per-turn |

Three problems remain after those tools do their job:

1. **Terse outputs target the wrong 10%.** About 90% of billed tokens are accumulated input
   history, not the assistant's fresh reply. The style half of a terse-output tool attacks the
   small part; its trim half attacks the input lossily.
2. **A percentage cut with no accuracy number is not a result.** A filter that keeps only
   `ERROR` lines can report "94% fewer tokens" and still be wrong for every question that is
   not about an error. Study 7 measures tokens and answered questions in the same run.
3. **Naive periodic `/compact` breaks the 5-minute prompt cache.** This is the
   Prefix-Mutation Paradox, Theorem 2 in [`docs/RESEARCH.md`](./docs/RESEARCH.md).

Unbloat takes the opposite trade: fold losslessly into a line-indexed digest, keep the
retrieval path (`unfold`, `search`), and price the cache before compacting. The saving is large
and the evidence stays reachable.

### Reading Study 7 honestly

- **The lossy tools are not bad, they are narrow.** `rtk_filter` answers 6/10 at 94.4% off and
  beats Unbloat on the two error-shaped payloads (`service.log` 276 vs 835 tokens,
  `pytest_output.txt` 139 vs 179). It is also cheaper per answer it actually gives (290 vs
  384). If every question you ever ask is "which test failed", RTK wins outright.
- **The gap is the follow-up.** Q2 is a non-error fact: a cache metric, `"replicas": 5`, a
  hunk's guard line. Lossy arms answer 1/10, 6/10 and 3/10 because the line no longer exists.
  The digest points at a line number and `unfold` returns it verbatim.
- **Read both columns.** Per question asked, Unbloat spends 384 tokens for 10 answers;
  `context_offload` spends 84 and `rtk_filter` 174 but answers 3 and 6 of the same 10. Per
  answer given, Unbloat 384, context_offload 281, rtk_filter 290, caveman_trim 2,162, raw
  3,089. Unbloat trades about 2x the tokens of the cheapest filter for the 4 questions the
  filters drop.
- **0.7.0 came out of this study.** Before it, a diff was outlined as source code, a pytest run
  was classified as a document, and a 300-record JSON array with one `fail_open: true` produced
  no outlier. 0.7.0 adds `diff` and `testreport` content types, array-of-record outliers, and
  `Notable Anchors` for `raise`/`except`/`assert` sites.
- **0.9.0 re-billed the Unbloat arm honestly** for its own `search` output as well: 2,598
  tokens / −91.6% became 3,837 tokens / −87.6%, still 10/10 answered.
- **Not executed: LLMLingua** (needs a local perplexity LM and torch) and **Claude Token
  Optimizer** (startup-only, no arm on this corpus). Arms 2 to 4 are re-implementations of
  documented mechanisms, not vendor binaries.

```bash
python benchmarks/study7_ingress_headtohead.py                      # reruns all arms, rewrites the JSON
git diff --stat benchmarks/results/study7_ingress_headtohead.json   # empty = byte-identical rerun
python benchmarks/generate_assets.py                                # re-renders every figure from that JSON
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
  byte-identical JSON, so the figure cannot drift from the evidence.
- **Self-checked before writing.** `_self_check()` asserts every needle sits on its declared
  line before any arm runs; the summary is re-derived from the per-case rows and a mismatch
  raises instead of writing a file.
- **No peeking.** The needle is known to the grader alone.
- **Charged for its own work.** Unbloat pays 24 tokens plus the returned slice for every
  unfold and search, per question, and still lands at the lowest cost per 100%-complete answer set.
- **What would invalidate it.** If RTK's real binary recovers a line its filter dropped, or
  LLMLingua at some compression rate keeps the needles it is supposed to drop, the table
  changes. `--with-llmlingua` runs the real package when it is installed.

## Why should I use Unbloat?

- **Most of the bill is not the answer, it is the replay.** In real multi-turn sessions about
  90% of billed tokens are earlier input re-sent on every turn. Study 1 measured 2,468,780
  cumulative input tokens against roughly 5k of completion.
- **Lossless (byte-exact UTF-8), not lossy.** A digest is an index, not a summary: a wrong or filtered-out line is
  still one `unbloat unfold <slot> 194-195` away. Lossy filters cannot answer the second
  question, and Study 3 scores exactly that (0/24, 5/24 and 6/24 evidence kept for the lossy
  arms against 24/24 for Unbloat).
- **It does not touch reasoning.** `thinking` tokens and output length are never capped. Four
  live studies across 12 models show 108/108 facts correct with Unbloat against 78/81 for raw
  context and 26/108 for head/tail truncation.
- **It prices the cache before compacting.** Rewriting an early prefix while the provider's
  5-minute cache is hot throws away a 75-90% discount. `unbloat checkpoint` computes the
  break-even horizon $R^*$ and only then recommends compaction.
- **One mechanism, many doors.** The same digest works through MCP tools, the CLI, the zero
  dependency bundled runner, a stdio proxy in front of any MCP server, and an HTTP proxy in
  front of the model API.

## Why shouldn't I use Unbloat?

- **Small inputs.** Below roughly 1k tokens, or a session of many one-off questions about one
  small file, read it directly. The retrieval hop costs more than it saves.
- **Tabular aggregation.** "Sum revenue across 1,500 CSV rows" is a job for code, not for
  `search` and `unfold`.
- **A single stock event.** If your workload is one large tool result followed by one question,
  head/tail truncation is cheaper per answer and RTK-style filtering wins on error-shaped
  payloads (Study 7: 276 vs 835 tokens on the log, 139 vs 179 on the pytest run). Unbloat is
  for sessions where follow-up questions arrive and the original text must still exist.
- **Savings are not the headline percentage.** The 67-90% figures measure cumulative input
  tokens. Net dollar savings on a hot-cached session, after fixed MCP and skill overhead, are
  typically **30-45%** on large workloads, more when it prevents cache invalidation.

## How the 4 folds work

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

1. **Lossless ingress folding (`unbloat fold`, `unbloat run`).** Stores 100% of raw files,
   command outputs, JSON, JSONL and logs in `.unbloat/slots/` (content-addressed SHA-256) and emits a
   compact Structural X-Ray Map: AST classes and functions with `[Lstart-Lend]` spans,
   deduplicated log error hotspots and stack trace frames with exact line numbers, JSON/JSONL schemas,
   and document TOCs. The agent unfolds only the 20-50 verbatim lines it needs.
2. **Single living whiteboard (`unbloat board`).** Keeps iterative drafts (`v1`, `v2`, `v5`) in
   one authoritative slot so superseded drafts never stack in chat history.
3. **Clean-room branching (`unbloat branch`).** Quarantines failed debugging hypotheses outside
   linear context and collapses them into one verified conclusion.
4. **Cache-TTL break-even scheduler (`unbloat checkpoint`).** Computes the closed-form
   break-even horizon $R^*$ so a hot 5-minute prompt cache is not destroyed early, and emits a
   lossless handoff capsule once the cache cools.

### Why input tokens, when the cache is what costs money?

Your bill is token volume multiplied by rate, summed over every turn:

```
cost_session = Σ_turn  ( tokens_in_prefix(turn) × rate(turn) )
```

Prompt caching changes only `rate`, never `tokens_in_prefix`:

| Provider behaviour | What caching does | What still gets billed |
| :--- | :--- | :--- |
| Cache **miss / write** | multiplier `β` ≈ 1.0-1.25x | the **whole** prefix, at full or 1.25x price |
| Cache **hit / read** | multiplier `γ` ≈ 0.10-0.25x | the **whole** prefix, at 10-25% price |
| Cache **expired (idle > TTL)** | no discount | the **whole** prefix, at full price again |

Two consequences:

1. **A cached token is cheaper, not free.** A 50,000-token prefix replayed for 20 turns at
   `γ = 0.10` still bills 20 × 50,000 × 0.10 = 100,000 cached-token units. Halve the prefix and
   you halve that bill.
2. **Bloat compounds quadratically.** Context of `T` tokens replayed across `N` turns bills
   about `O(N²)`. Cache discards a constant factor; Unbloat removes the growth term. This is
   why the saving holds *on top of* an already-cached baseline ($1.8174 to $0.2486 on Claude 5m
   cache) rather than trading cache hits for misses.

The two compose: folding decides how much needs caching, caching decides the price per token.
The only place they collide is invalidation, which is what `unbloat checkpoint` prices before
you compact.

## CLI, MCP, `.unbloat.toml` presets and stability

```bash
unbloat doctor                                                # read-only check of vault, config & MCP clients
unbloat setup --client claude-code --apply                    # safely merge MCP entry (with backup; dry-run without --apply)
unbloat init --preset web3                                    # optional .unbloat.toml (default, web3, k8s, security)
unbloat run -- pytest -vv                                     # fold noisy command output
unbloat fold production_worker.log                            # fold a log, module, JSON, JSONL or spec
unbloat fold tx_receipt.json --preserve-field txHash --preserve-pattern "0x[0-9a-fA-F]{40}"  # keep exact fields/values verbatim
unbloat unfold s_9f81c2a0 188-205                             # exact verbatim lines
unbloat search s_9f81c2a0 "Deadlock|ERROR"                    # regex inside a folded slot
unbloat board set migration-plan draft_v3.md --note "tightened rollback threshold to 45 bps"
unbloat branch start auth-401 "Diagnose intermittent refresh 401"
unbloat checkpoint --active-tokens 24000 --reclaimable-tokens 9500 --provider openai-frontier
unbloat stats                                                 # session savings meter
```

MCP exposes the same operations as `unbloat_fold`, `unbloat_unfold`, `unbloat_search`,
`unbloat_board`, `unbloat_branch`, `unbloat_checkpoint`, `unbloat_budget`, `unbloat_stats` and
`unbloat_prune`.

**Project configuration (`.unbloat.toml`) and built-in presets**

Run `unbloat init --preset <name>` at the root of a repository to configure project-wide defaults
(auto-discovered upward to `.git`, zero external dependencies):

- **`default`**: standard structural digests with no pre-configured preserved fields.
- **`web3`** (alias **`onchain`**): preserves `txHash`, `transactionHash`, `hash`, `blockNumber`, `blockHash`, `contractAddress`, `from`, `to`, `revertReason`, `error`, plus 66-char tx hashes (`0x[0-9a-fA-F]{64}`) and 42-char addresses (`0x[0-9a-fA-F]{40}`) verbatim with `[L...]` anchors.
- **`k8s`**: preserves `pod`, `namespace`, `container`, `reason`, `exitCode`, `nodeName`, `trace_id`, `request_id`, plus `CrashLoopBackOff|OOMKilled|ImagePullBackOff|ErrImagePull`.
- **`security`**: enables `redact_secrets = true` by default and preserves `cve`, `severity`, `rule_id`, `file`, `line`, plus `CVE-\d{4}-\d{4,7}`.

See [`STABILITY.md`](./STABILITY.md) for the **Stable**, **Experimental**, and **Internal** API, CLI,
MCP, and on-disk `schema_version: 1` compatibility contract (enforced in CI by `tests/test_contract.py`),
and [`SECURITY.md`](./SECURITY.md) for the local-only trust model, redaction order, and DoS bounds.

![Offline transcript audit and the commands that wrap an MCP server](https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/04_audit_and_proxy.png)

*The audit above ran on a synthetic 31-entry incident session, fully offline. `unbloat audit`
never prints raw content and never opens a socket.*

`unbloat audit` takes whatever local session stores exist on the machine, with no config file:

| Agent | What it reads | Prefix size |
| :--- | :--- | :--- |
| Claude Code | `~/.claude/projects/**/*.jsonl` | `message.usage` on assistant entries |
| Google Antigravity | `~/.gemini/antigravity*/brain/*/.system_generated/logs/{chunks/transcript/*.jsonl,transcript.jsonl}` | real `input_tokens` / `cache_read_tokens` per model step |
| Codex CLI | `~/.codex/sessions/**/rollout-*.jsonl` | `token_count` events (last-turn usage) |
| Hermes | `state.db` (`messages` + `sessions` tables) | local count with session-level `input_tokens` / `cache_read_tokens` floor |
| Anything else | any JSONL with `{role, content, timestamp}`, or `unbloat audit <dir>` | counted locally |

Antigravity is the most precise of the four: it records the prompt size of every model step,
so the audit uses the provider's own number instead of a tokenizer estimate. One turn is one API
request. Where the agent records token usage (Claude Code, Codex CLI, Antigravity), every usage
report closes a turn, so parallel tool calls count once and each step of a tool loop counts.
Sessions without usage count one request per user message and one per round of tool results.

## Full benchmarks (Studies 1 to 6 and Study 8) and reproduce the research

Full methodology, proofs, datasets and raw JSON are in [`docs/RESEARCH.md`](./docs/RESEARCH.md);
everything below is reproducible with `python benchmarks/run_all.py`.

### Study 1: 100-turn exact BPE (`tiktoken:o200k_base`) and prompt-cache simulation

*4 realistic 25-turn workloads (Incident Log Triage, Multi-File Feature Engineering, RFC Spec
Synthesis, Bursty Hot-Cache Coding), charging full token cost for every `unbloat_unfold` call
and returned slice:*

| Strategy | Cumulative Input Tokens | Peak Window | Uncached Cost | OpenAI Cached Cost | Claude 5m Cached Cost | Evidence Retention |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw Full Context | 2,468,780 | 56,042 | $4.9376 | $2.1282 | $1.8174 | **100.0%** |
| Hard 30-Line Cap (`head/tail`) | 459,599 (-81.4%) | 10,044 | $0.9192 | $0.4051 (-81.0%) | $0.3546 (-80.5%) | 0.0% *(lossy)* |
| Cache-Blind Compaction (every 3 turns) | 987,448 (-60.0%) | 22,611 | $1.9749 | $1.1952 (-43.8%) | $1.3599 (-25.2%)* | 18.8% *(lossy)* |
| **Unbloat (4 Folds)** | **300,434 (-87.8%)** | **4,825 (-91.4%)** | **$0.6009** | **$0.2739 (-87.1%)** | **$0.2486 (-86.3%)** | **100.0%** |

*\*On the rapid `bursty_hot_cache` workload, cache-blind compaction cut raw tokens by 53.3% yet
saved only **7.2%** on Anthropic 5m cached billing because of repeated hot-cache invalidations,
whereas **Unbloat saved 84.0%**.*

### Study 2: live frontier-model blind evaluation

*One reasoning model, 6 multi-turn sessions, 12 ground-truth tasks per arm. Server-reported
`usage.prompt_tokens`, `completion_tokens` and `reasoning_tokens` with live autonomous tool
calling (`unbloat_unfold`, `unbloat_search`, `unbloat_board_get`):*

| Live Evaluation Arm | Objective Accuracy | Server `prompt_tokens` | Server `completion_tokens` | Server `reasoning_tokens` |
| :--- | ---: | ---: | ---: | ---: |
| Raw Full Context | **12 / 12 (100.00%)** | 123,650 | 5,430 | 3,736 |
| Hard 30-Line Truncation | 2 / 12 (16.67%) | 22,260 (-82.00%) | 6,363 (+17.18%) | 3,580 |
| **Unbloat (Live MCP Tools)** | **12 / 12 (100.00%)** | **39,909 (-67.72%)** | **4,790 (-11.79%)** | **2,379** *(focused, zero distractor spin)* |

### Study 3: head-to-head strategy comparison

*Same harness, 5 workloads, 24 evidence checks. Every arm bills its own tool calls and
summarisation calls, and is scored on whether it can still reach the exact line it needs.*

![Cached cost against evidence kept for seven context strategies](https://raw.githubusercontent.com/GaryChen21/unbloat/main/docs/assets/02_strategy_cost_chart.png)

| Strategy (arm) | Input tokens | Peak context | Claude 5m cost | Uncached cost | Evidence retained | Cache thrash |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw full context (baseline) | 2,882,473 | 91,960 | $2.2587 | $5.7650 | **24/24 (100%)** | 0 |
| Native agent auto-truncate *(lossless disk spill)* | 1,431,686 | 28,107 | $1.0469 | $2.8634 | **24/24 (100%)** | 0 |
| Head-20 + tail-10 truncation | 855,287 | 18,208 | $0.6798 | $1.7106 | 0/24 (0%) | 0 |
| Middle-out 50% | 1,749,014 | 46,056 | $1.3808 | $3.4979 | 10/24 (42%) | 0 |
| Periodic LLM summarization (`/compact` style) | 318,566 | 6,423 | $0.4419 | $0.6371 | 5/24 (21%) | **23** |
| Retrieval-only RAG context | **282,036** | 8,490 | $0.9021 | **$0.5641** | 6/24 (25%) | **86** |
| **Unbloat (fold/unfold/board/branch + deltas & AST)** | **305,435** | **4,812** | **$0.2539** | **$0.6109** | **24/24 (100%)** | 7 |

Read the trade-off honestly:

- **vs. modern native coding agents.** Even a generous `native_auto_truncate` baseline (head-25
  and tail-15 inline, full output spilled to a temp file for 100% retention, a 60-line window
  read back in one call) replays **1.43M tokens** at $1.0469. Unbloat cuts that by **−78.7%**
  and **4.1x** in cost, because structural maps, delta re-reads, living whiteboards and
  cache-TTL compaction avoid re-spilling files and stale revisions.
- **Cheapest per token is not cheapest per answer.** RAG posts the fewest tokens (282k) and
  costs 3.6x more than Unbloat on a caching provider, because it rewrites the prefix 86 times
  and keeps only 25% of the evidence.
- **Cost per retained evidence unit** (cost divided by evidence kept): Claude 5m, Unbloat 0.4
  **$0.0106**, raw $0.0941, summarization $0.0884, RAG $0.1504, truncation ∞. Uncached:
  Unbloat $0.0255 vs RAG $0.0940. Unbloat is **3.7-14.2x cheaper per unit of correct context**
  than the next best arm.
- **Re-read loops and sibling grouping.** On `reread_coding_loop` (patch 2 lines, re-read a
  900-line module, eight times): 0.2 used **32,273** tokens, delta digests cut it to **12,927**
  (−60%), sibling-symbol grouping cut it to **5,633**.

*Arms 2 to 5 are faithful re-implementations of the documented strategies, executed in this
harness. No vendor binary is bundled; if you want your tool measured here, the arm interface
is one function.*

### Study 4: live parity (single reference run)

*A 340-line incident log, three forensic questions (error code, transaction id, pool
saturation), each needing the fact and its exact line number. The folded arm gets the digest
plus one `unfold` round-trip, and both calls are billed.*

| Arm | Correct answers | Prompt tokens | API calls |
| :--- | :--- | ---: | ---: |
| Raw full log | 3/3 | 51,721 | 3 |
| Head/tail 30 lines | 0/3 | 5,557 | 3 |
| **Unbloat (digest + unfold)** | **3/3** | **12,850 (−75.2%)** | 6 |

Reproduce with any OpenAI-compatible endpoint: `python benchmarks/live_parity_check.py`.

### Study 5: model-agnostic parity across 12 models, 7 vendors (108 checks)

*The harness speaks every tool-call syntax the models emit (tags, JSON, plain
`unbloat unfold 10-40`) or none at all. Payloads: a 340-line incident log (16,261 tok), a
203-line Python billing module, a 45-service JSON mesh manifest. Folded arms get up to three
tool round-trips and are billed for them. Rows are the models whose test keys enabled them and
finished within budget.*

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

*\*The six primary models ran the `unbloat` arm on 0.4.0 (`--arms unbloat`, reusing the
identical `raw`/`trunc30` baseline rows from 0.3.3). The three models marked `\*` ran on 0.3.2
(prior to the `.txt` Python AST fix and sibling grouping) and were re-scored with the same
strict boundary grader; they were not re-run on 0.4.0. Across the 6 models verified on 0.4.0,
totals are: raw 51/54 facts / 27/36 lines (531,346 tok) vs unbloat 54/54 facts / 36/36 lines
(**51,159 tok, −90.4%**, 62 calls, down −24.2% on the 4 original baseline models, 44,997 to
34,091, compared to 0.3.2).*

*†The three rows marked `†` ran on Unbloat 0.6.0 at **medium** reasoning effort using the
batched single-shot `fold(focus=...)` protocol (all 3 payloads and all 9 strict-graded questions
in one call per model, rather than 9 per-question calls; user prompt tokens measured with
`tiktoken:o200k_base` against the 22,719-token batched raw baseline = **−89.2%**, excluding the
fixed ~27k host CLI system prompt). Their token counts are not summed into the per-question
9-model total. Full details are in Study 6.*

**Result: no model regressed.** Unbloat reached **81/81 (100%)** fact accuracy (vs 78/81 raw,
where three models returned empty responses on the 16k-token raw log), **54/54 (100%)**
line-reference accuracy (vs 42/54 raw), and cut prompt tokens by **89.0%**, matching lossy
`head/tail 30` (87,815 tok) while keeping 100% accuracy against 22%. Per correct answer: raw
**10,312** tokens, head/tail 30 **4,879**, Unbloat **1,091** (**9.5x cheaper than raw**).

Failure modes this study caught and fixed:

1. **Tool-call dialect drift.** One model emitted `<UNBLOAT_SEARCH>pattern</UNBLOAT_SEARCH>`,
   another `UNBLOAT_SEARCH s_x "pattern"`, another JSON, another bare `unbloat unfold 10-40`.
   The parser accepts all four; the skill itself only needs plain text.
2. **Reasoning models burn the completion budget.** An empty `content` with
   `finish_reason=length` is a harness limit, not a wrong answer, so the retry gets headroom.
3. **Numeric formatting and prefix false positives.** `250_000` vs `250000` was scored as a
   miss until normalised. Substring matching again falsely accepted `DIVISOR=10000` for
   `DIVISOR=1000`; the grader now uses alphanumeric boundaries
   `(?<![A-Z0-9])...(?![A-Z0-9])` (which also accepts `PG_DEADLOCK_40P01` for `40P01`).
4. **`.txt` labels hiding Python code (0.3.3).** `detect_content_type` checked log density for
   `.txt` files but not code density, so `code.txt` fell back to a plain-text map instead of an
   AST digest. Fixed in 0.3.3 (plus `ast.AnnAssign` uppercase constants), cutting 4-model
   baseline tokens from 44,997 to 39,734.
5. **Fixed-temperature rejections and gate bugs.** `kimi-k3` rejects `temperature=0`; `_post`
   retries once without `temperature` and backs off on 422/429/5xx (never on
   `budget_exceeded`/`quota`). `regression_gate.py` tracks confirmation keys without splitting
   on `/`, verifies `line` regressions alongside `fact`, and gates only the `unbloat` arm by
   default.
6. **Windows parallel lock contention (0.3.3).** `vault._write_lock` retries `PermissionError`
   during the delete-pending window after a concurrent unlink.

The harness takes any OpenAI-compatible endpoint; add a model with `--models` and `--merge`.

### Study 6: single-shot `fold(focus=...)` parity (medium effort, 0.6.0)

*Same 3 payloads, 9 strict-graded forensic questions and alphanumeric-boundary grader as
Study 5, with all three `fold(focus=...)` digests batched into **one call per model**. Focus
queries were derived from question keywords (`deadlock|saturat`,
`REBATE_CAP|FLOOR|effective_bps`, `fail_open.*true`), never from the answers.*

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

*\*The host CLI (`agy -p`) adds a fixed ~27k-token agent system prompt and tool definitions to
`usage.input_tokens` on every call; `unbloat` added only +139 to +145 billed input tokens over
`head/tail 30` across the three medium-effort models while going from **8/27 to 27/27** facts
and **3/18 to 18/18** line refs. On `gemini-4-carbon-medium`, Unbloat also cut
`thinking_tokens` by **−44.7%** (2,439 to 1,348) and latency by 16.3s, because the model
stopped hunting through truncated context. Reproduce with
`python benchmarks/live_single_shot_parity.py`.*

### Study 8: live multi-turn Claude Sonnet prompt-cache benchmark (0.9.25)

*Live 5-turn conversation per arm on `claude-sonnet-5-5-low` via `agy --input-format stream-json --output-format stream-json`, feeding the exact 5-payload, 10-question Study 7 corpus (one payload per turn, inside the 5-minute prompt-cache TTL window). Every token count below comes from real provider `usage` objects (per-turn deltas from cumulative stream snapshots); raw data is saved in [`benchmarks/results/study8_live_claude_cache.json`](./benchmarks/results/study8_live_claude_cache.json).*

| Metric (5-turn live Claude Sonnet session) | Raw full payload | **Unbloat (append-only fold + unfold/search)** | Delta |
| :--- | ---: | ---: | ---: |
| Strict verbatim accuracy (Study 7 grader) | **10/10 (100%)** | **10/10 (100%)** | parity |
| Payload message size (`o200k_base` local) | 31,409 | **6,006** | **-80.9%** |
| Real uncached `input_tokens` | 116,535 | **48,985** | **-58.0%** |
| Real `cache_read_input_tokens` | 254,168 | **197,598** | **-22.3%** |
| Real total prompt tokens (incl. ~34k fixed system prompt/turn) | 370,703 | **246,583** | **-33.5%** |
| Real prompt-cache hit rate (whole session) | 68.6% | **80.1%** | **+11.5 pts** |
| Real output tokens (`thinking_tokens`: 0 both arms) | 364 | 333 | -8.5% |
| Estimated API cost, lower bound (1.0x uncached / 0.1x read) | $0.4313 | **$0.2112** | **-51.0%** |
| Estimated API cost, upper bound (1.25x cache write / 0.1x read) | $0.5187 | **$0.2480** | **-52.2%** |

*Notes and caveats: (1) Both arms include ~34k fixed tokens of the host agent's system prompt and tool definitions on every turn, which dilutes percentage reduction vs payload-only (-80.9%) while still yielding **-51.0% to -52.2%** real dollar savings. (2) From turn 2 onward, the Unbloat arm paid only 2.9k to 4.3k uncached input tokens per turn (**91% to 94%** cache hit rate) vs 11k to 20k per turn (**68% to 87%**) for raw. (3) Because `agy` does not report `cache_creation_input_tokens` separately, uncached input cost is reported honestly as a range (1.0x lower bound to 1.25x cache-write upper bound). (4) Retrieval is conservative: the Unbloat arm ran `unfold`/`search` for both Q1 and Q2 on every turn without peeking at answers. Re-verify from saved responses without calling the model: `python benchmarks/study8_live_claude_cache.py --rescore`.*

### Reproduce the research

```bash
python -m unittest discover -s tests -v                 # unit and MCP protocol tests
python benchmarks/run_all.py                            # Study 1 and Study 3 simulations
python benchmarks/run_all.py --live                     # adds Study 2 (needs an API key)
python benchmarks/study7_ingress_headtohead.py          # Study 7, no key, no network, ~10 s
python benchmarks/study7_ingress_headtohead.py --with-llmlingua
python benchmarks/study8_live_claude_cache.py --rescore # re-verify Study 8 live Claude JSON
python benchmarks/generate_assets.py                    # re-render the four README figures
```

## Model portability, guarantees and limits

### Model portability

- **Plain text in, plain text out.** The digest is a line-indexed map
  (`[L120-L160] def charge(...)`). Any model that reads text can use it: no vendor tool schema,
  no embeddings, no special tokens. Tool calling is an optional accelerator.
- **Three interchangeable front-ends:** MCP tools, the CLI, and a zero-dependency bundled runner
  for agents without MCP.
- **Deterministic digest.** Same payload, same map, on any model and any machine, so prompt
  prefixes stay stable.
- **Tokenizer-agnostic accounting.** Counts come from `tiktoken` when present, otherwise a
  calibrated stdlib fallback (a regex estimate: within roughly ±20% on logs and prose, wider on
  dense source code). Cross-provider figures are directional, never exact bills.
- **Per-model evidence, not per-model code paths.** Studies 4 to 6 run the same harness across
  model families; nothing in the folding engine branches on a model name.

### Guaranteed

- **Byte-exact UTF-8 losslessness.** Payloads are split strictly on `\n` (preserving CRLF,
  trailing newlines and Unicode separators like `U+2028`/`U+0085`) and are recoverable
  byte-for-byte via `unbloat restore <slot_id>` or slice-by-slice via `unfold` and `search`.
- **Bounded responses.** One `unfold` returns at most **500 lines**, one fold refuses payloads
  above **8 MiB**, `search` rejects a nested quantifier (`(a+)+`) and enforces a **2 s** budget on
  the rest of the scan.
- **Crash- and race-safe storage.** Slot, board, branch and ledger writes are atomic (temp file
  plus `os.replace`); ledger updates take a cross-process lock.
- **No vault traversal.** Slot IDs must match `s_[0-9a-f]{8,64}`.
- **Bounded disk growth.** The vault auto-prunes above `DEFAULT_MAX_VAULT_BYTES` (**50 MiB**,
  override with `UNBLOAT_MAX_VAULT_BYTES`, `0` disables). `unbloat prune --max-age-days 14
  --keep-newest 500` garbage-collects by age and count.

### Known limits

- **Simulations vs live runs.** Studies 1, 3 and 7 are deterministic harness simulations (no
  API key needed; in Study 7 `caveman_trim` models Caveman's `trim-2` input trimmer, not its
  terse-output prose mode). Live accuracy parity was measured separately in Studies 2, 4, 5
  and 6 across 12 models.
- **Secrets.** On POSIX systems, vault files are written with `0600` permissions (and the vault root with `0700`). Add `.unbloat/` to `.gitignore`
  and enable `--redact` / `UNBLOAT_REDACT_SECRETS=1` if logs may contain credentials (see [`SECURITY.md`](./SECURITY.md)).
- **Cross-provider token accounting.** `tiktoken` (`o200k_base`) is exact for OpenAI-family
  models; `count_tokens(..., provider=...)` applies calibrated multipliers otherwise
  (directional, not measured). Use server-reported `usage.input_tokens`, which `unbloat audit`
  tracks, for exact billing.
- **Input replay only, by design.** Unbloat never caps output or reasoning tokens.
- **Rewriting past messages.** In MCP and CLI mode the host owns the `messages[]` array, so
  `board` and `branch` manage clean state on disk without mutating prior turns. For in-flight
  rewriting of older messages with cache protection, run `unbloat api-proxy`.

## Recent releases

- **0.9.23**: upgrades unified diff (per-file spans & changed symbol definitions), multi-runner test report (`pytest`, `jest`/`vitest`, `cargo test`, `go test`), Rust/Go structural outlines, and `O(n)` CSV/TSV digests; hardens `audit`, `onboarding`, `hooks`, and `scheduler`; locks keyword-only `UnbloatVault` / `FoldResult` signatures; and adds [`SECURITY.md`](./SECURITY.md).
- **0.9.22**: adds AST unbounded-repeat detection (`_has_unbounded_repeat`, `MAX_PRESERVE_UNBOUNDED_LINE_CHARS`) in `_extract_preserved_patterns` so `a.*b` on ultra-long lines runs ~60x faster on CPython 3.10 while bounded patterns (66-char tx hashes, 42-char addresses) still scan up to 64 KiB per line, and restructures `README.md` around a 30-second quickstart and Study 7 proof.
- **0.9.21**: adds `unbloat doctor [--json]` (read-only diagnostics across 7 AI coding clients) and `unbloat setup --client <name>` (dry-run by default; atomic merge with `.unbloat.bak` backup on `--apply`), hardens `.unbloat.toml` (64 KiB cap, symlink escape & credential-dir guards, numeric bounds, Python 3.10 `tomllib` parity), and ships multi-OS / Python 3.10-3.13 GitHub Actions CI.
- **0.9.20**: Pre-1.0 Release Candidate adding `.unbloat.toml` project config & `unbloat init` presets (`default`, `web3`/`onchain`, `k8s`, `security`), dedicated JSONL/NDJSON digests, multi-language stack trace extraction, typed `UnbloatError` hierarchy, `schema_version: 1` vault metadata, and [`STABILITY.md`](./STABILITY.md).

Full release history from `0.5.0` onward is in [`CHANGELOG.md`](./CHANGELOG.md).

## License

MIT © [GaryChen21](https://github.com/GaryChen21)
