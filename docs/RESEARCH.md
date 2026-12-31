# Unbloat: Lossless Structural Folding and Cache-TTL-Aware State Management for Multi-Turn AI Agents

**Author:** GaryChen21  
**Version:** 0.1.0 (December 2026)  
**Reproducibility:** All raw datasets, exact tokenizer harnesses, live API evaluation scripts, and raw JSON outputs are archived under [`benchmarks/`](../benchmarks/). Run `python benchmarks/run_all.py` (offline BPE + cache simulation) or `python benchmarks/run_all.py --live` (live LLM evaluation).

---

## Abstract

Multi-turn Large Language Model (LLM) conversations and autonomous coding agents suffer from quadratic input token scaling, $\Theta(T^2 \bar{\ell})$, because stateless inference APIs replay accumulated conversation history on every turn. Existing mitigations fall into three flawed categories: (1) **output-brevity prompts**, which shrink assistant prose (~10% of total tokens) while leaving historical input replay untouched; (2) **hard line truncation** (`head`/`tail` caps), which destroys middle-of-artifact evidence; and (3) **periodic prefix summarization**, which introduces irreversible lossiness and triggers a severe economic anti-pattern under modern provider prompt caching (**the Prefix-Mutation Paradox**).

We present **Unbloat**, a zero-dependency, model-agnostic context-engineering layer packaged simultaneously as a universal Agent Skill (`SKILL.md`), CLI (`unbloat`), and Model Context Protocol (MCP) server. Unbloat leaves internal model reasoning (`thinking` tokens) and output prose 100% unconstrained while attacking input bloat through four lossless primitives: (1) **Ingress Structural Folding** (line-indexed AST/hotspot X-Ray digests backed by a content-addressed local vault with verbatim line-range unfolding), (2) **Single-Version Living Whiteboards** for iterative drafts, (3) **Clean-Room Branch Quarantine** for failed debugging hypotheses, and (4) a closed-form **Prompt-Cache-TTL Break-Even Scheduler**.

Across a 100-turn exact BPE benchmark (`tiktoken:o200k_base`) spanning four realistic engineering and synthesis workloads, Unbloat reduces cumulative input tokens by **87.83%** (`2,468,780` to `300,434` tokens), peak context window size by **91.39%** (`56,042` to `4,825` tokens), and net dollar cost under 5-minute Anthropic Prompt Caching by **86.32%** (`$1.8174` to `$0.2486`) with **100.0% evidence retention**. In a live blind evaluation on a frontier reasoning model (`glm-5.3`, `temperature=0.0`, `max_tokens=4096`) across 6 multi-turn forensic sessions (12 objective ground-truth tasks per arm), Unbloat achieves **12/12 (100.00%) accuracy**—matching full raw context (**12/12, 100.00%**) and outperforming 30-line truncation (**2/12, 16.67%**) by **+83.33 percentage points**—while cutting server-reported `prompt_tokens` by **67.72%** (`123,650` to `39,909`, inclusive of all tool schemas and 14 autonomous `unbloat_unfold`/`unbloat_board` round-trips) and reducing `completion_tokens` by **11.79%** (`5,430` to `4,790`) via distractor elimination.

---

## 1. Problem Formulation: Why Multi-Turn Agent Bills Explode

Let a multi-turn session consist of $T$ turns. At turn $t \in \{1, \dots, T\}$, the client appends delta tokens $\delta_t$ (user message, tool outputs, file reads, or draft revisions), producing an active prompt length $L_t = \sum_{k=1}^{t} \delta_k$. Cumulative uncached input tokens scale quadratically in $T$:

$$C_{\text{uncached}}(T) = \sum_{t=1}^{T} L_t = \sum_{k=1}^{T} (T - k + 1)\,\delta_k$$

An inspection of production coding and analysis transcripts reveals three dominant sources of redundant $\delta_k$:
1. **Read-once bulky payloads:** Full source modules, JSON manifests, and 300-line test/server logs dumped raw into turn $k$ and re-billed $T - k + 1$ times even after the relevant 10-line span has been located.
2. **Superseded revision stacking:** Iterative editing ($v_1, v_2, \dots, v_m$) leaves $m$ near-duplicate copies in linear chat, inflating tokens by $m\times$ and creating version ambiguity.
3. **Dead-end exploratory branches:** Failed hypotheses during debugging remain permanently in the attention window, compounding both cost and *context rot* (distractor-induced reasoning spin).

---

## 2. Theoretical Contribution: The Prefix-Mutation Paradox

Modern LLM APIs cache the longest byte-identical token prefix of a conversation for a Time-To-Live window $\tau_{\text{TTL}}$ (typically $300\text{s} = 5\text{ minutes}$). Let:
- $p > 0$ be the base uncached input price per token,
- $\beta \ge 1.0$ be the cache-write multiplier (e.g., $\beta = 1.25$ on Anthropic Claude 5m cache; $\beta = 1.0$ on OpenAI/Gemini implicit prefix cache),
- $\gamma \in (0, 1)$ be the cached-read multiplier (e.g., $\gamma = 0.10$ for a 90% cache discount, $\gamma = 0.25$ for a 75% discount).

Suppose the active prompt contains $L$ tokens, of which $W$ tokens are reclaimable bloat and $S = L - W$ tokens represent surviving essential state.

### Theorem 1 (Cold-Cache Zero-Penalty Compaction)
When elapsed idle time satisfies $\Delta t \ge \tau_{\text{TTL}}$, the provider's KV prefix cache has already expired. Compacting $L \to S$ prior to turn submission incurs zero invalidation penalty and yields strictly positive savings over $R \ge 1$ subsequent rapid turns:

$$\Delta C_{\text{cold}}(R) = p \cdot W \cdot \big(\beta + (R - 1)\gamma\big) > 0 \quad \forall R \ge 1$$

### Theorem 2 (Hot-Cache Break-Even Horizon $R^*$)
When $\Delta t < \tau_{\text{TTL}}$ (cache is **hot**), keeping the prefix intact bills $R$ upcoming rapid turns at $C_{\text{hold}}(R) = p \cdot R \gamma L$. Rewriting early messages in-place invalidates the prefix cache, billing $\beta S$ on the immediate turn, $\gamma S$ on the remaining $R - 1$ turns, plus any compaction overhead $O$:

$$C_{\text{compact}}(R) = p \cdot \big(\beta S + (R - 1)\gamma S + O\big)$$

Mid-cache prefix mutation reduces net cost if and only if $R \ge R^*$, where:

$$R^* = \left\lceil \frac{(\beta - \gamma)(L - W) + O}{\gamma \cdot W} \right\rceil$$

**Corollary:** Under Anthropic Sonnet parameters ($\beta = 1.25, \gamma = 0.10$), compacting a $20{,}000$-token prompt with $W = 2{,}000$ reclaimable tokens ($10\%$ bloat, $O = 0$) while the cache is hot requires **$R^* = 104$ uninterrupted rapid turns** just to break even. Periodic cache-blind compaction every $k$ turns destroys hot-cache hits and dramatically erodes real dollar savings.

---

## 3. Unbloat Architecture (The Four Folds)

Unbloat avoids prefix mutation during hot bursts by folding payloads *before* they enter linear history and deferring prefix resets to profitable checkpoints:

1. **Fold 1 — Lossless Ingress Folding (`unbloat_fold` / `unbloat_unfold` / `unbloat_search`):** Payloads exceeding `min_fold_tokens` (default 140 tokens) are stored verbatim in `.unbloat/slots/s_<sha256[:8]>.json`. Active chat receives only a deterministic **Structural X-Ray Digest**:
   - *Python/Code:* AST imports, classes, functions, constants, and exact `[Lstart-Lend]` spans.
   - *Logs:* Severity distribution, deduplicated error/exception signatures with `[Lfirst..Llast xCount]` coordinates, and tail exit lines.
   - *JSON:* Root shape, top-level key line anchors, and nested value schemas.
   - *Documents:* Heading hierarchy and exact section line spans.
2. **Fold 2 — Single Living Whiteboard (`unbloat_board`):** Stores iterative drafts under a named state slot (`v1..vk` archived with line-diff telemetry) while emitting only a 1-line revision receipt into chat.
3. **Fold 3 — Clean-Room Branch Quarantine (`unbloat_branch`):** Isolates trial-and-error debugging notes outside primary chat, collapsing $k$ failed hypotheses into one verified conclusion plus a vault archive slot pointer.
4. **Fold 4 — Cache-TTL Break-Even Scheduler (`unbloat_checkpoint`):** Evaluates Theorems 1 and 2 in real time against elapsed turn timestamps and emits a lossless **Unbloat Handoff Capsule** only when `COMPACT_NOW_CACHE_COLD` or `COMPACT_NOW_HIGH_PAYOFF` holds.

---

## 4. Study 1: 100-Turn Exact BPE & Prompt-Cache Economic Benchmark

### 4.1 Experimental Setup
- **Tokenizer:** Exact `tiktoken:o200k_base`.
- **Workloads (25 turns each, 100 turns per strategy):**
  1. `incident_triage`: 340-line DB deadlock logs, 45-node service mesh JSON, 3 failed root-cause hypotheses, billing code inspection, 5 runbook revisions, two $>5\text{m}$ pauses.
  2. `feature_engineering`: Multi-module source reads, JSON registry, performance refactor dead-ends, 5 spec revisions, two $>5\text{m}$ pauses.
  3. `spec_synthesis`: Multi-document RFC compliance ingestion, Section 6 SLA lookups, regulatory branch resolution, 5 deliverable revisions.
  4. `bursty_hot_cache` *(adversarial cache test)*: 24 rapid turns ($\Delta t = 38\text{s} \ll 300\text{s}$ TTL) with only a single $>5\text{m}$ pause at Turn 16.
- **Fair Accounting:** In `unbloat`, every `unfold_query` turn bills **two** sequential API calls—first the planning step with the folded digest, then the follow-up turn containing both the assistant's `unbloat_unfold` tool call and the returned verbatim line slice.

### 4.2 Aggregate Results (100 Turns per Strategy)

| Strategy | Cumulative Input Tokens | vs. Raw | Peak Window | Uncached Cost ($2/M) | OpenAI Cache ($2.50/M, 75% off) | Claude 5m Cache ($3/M, 1.25x/0.10x) | Evidence Retention |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `raw_full_context` | 2,468,780 | 0.00% | 56,042 | $4.9376 | $2.1282 (0.00%) | $1.8174 (0.00%) | **100.0%** (16/16) |
| `hard_truncation_30` | 459,599 | -81.38% | 10,044 | $0.9192 | $0.4051 (-80.97%) | $0.3546 (-80.49%) | **0.0%** (0/16) |
| `cache_blind_compaction` | 987,448 | -60.00% | 22,611 | $1.9749 | $1.1952 (-43.84%) | $1.3599 (-25.17%) | **0.0%** (0/16) |
| **`unbloat`** | **300,434** | **-87.83%** | **4,825** | **$0.6009** | **$0.2739 (-87.13%)** | **$0.2486 (-86.32%)** | **100.0%** (16/16) |

### 4.3 Empirical Proof of the Prefix-Mutation Paradox (`bursty_hot_cache` Workload)

On `bursty_hot_cache` (where 24 of 25 turns execute within a hot 5-minute cache window):
- `cache_blind_compaction` reduces raw tokens by **53.26%** (`651,173` $\to$ `304,381`), yet triggers **7 hot-cache invalidations**, **increasing** full-rate uncached write tokens from `61,593` (in `raw_full_context`) up to **`83,224`**. Consequently, its Anthropic Sonnet cached dollar savings collapse from **53.26% down to just 7.21%** (`$0.40785` $\to$ `$0.37844`).
- **`unbloat`** folds payloads at ingress (preserving prefix immutability across rapid turns) and compacts at cold/high-payoff boundaries, slashing uncached write tokens from `61,593` down to **`11,567`** and achieving an **83.98% net dollar reduction** (`$0.40785` $\to$ `$0.06532`) with **100.0% evidence retention**.

---

## 5. Study 2: Live Frontier Reasoning LLM Multi-Turn Blind Evaluation

### 5.1 Experimental Design
To verify that folded X-Ray representations + autonomous tool-calling do not degrade real-world LLM reasoning or inflate hidden tool-call token overhead, we evaluated a live reasoning LLM (**`glm-5.3`**, `temperature=0.0`, `max_tokens=4096`) via OpenAI-compatible chat completions across **6 multi-turn sessions (2 sequential dependent questions per session = 12 scored tasks per arm, 36 live task turns total)**:
- **Arm A (`raw_full_context`):** Full raw artifacts, all 5 draft revisions, and all 3 failed experiment logs placed directly in chat history.
- **Arm B (`hard_truncation_30`):** Standard 30-line head/tail cap (`first 20 + last 10 lines`).
- **Arm C (`unbloat`):** Folded `[UNBLOAT:s_...]` structural digests, `[UNBLOAT:BOARD]` revision receipts, `[UNBLOAT:BRANCH]` verified summaries, and live OpenAI function-calling schemas (`unbloat_unfold`, `unbloat_search`, `unbloat_board_get`). All tool-schema tokens and multi-step tool-calling round-trips are included in server-reported `usage.prompt_tokens`.

### 5.2 Aggregate Live Server Telemetry

| Evaluation Arm | Ground-Truth Accuracy | Server `prompt_tokens` | Input Reduction | Server `completion_tokens` | Server `reasoning_tokens` | Autonomous Tool Calls |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `raw_full_context` | **12 / 12 (100.00%)** | 123,650 | 0.00% | 5,430 | 3,736 | 0 |
| `hard_truncation_30` | 2 / 12 (16.67%) | 22,260 | -82.00% | 6,363 | 3,580 | 0 |
| **`unbloat`** | **12 / 12 (100.00%)** | **39,909** | **-67.72%** | **4,790 (-11.79%)** | **2,379** | **14** |

### 5.3 Per-Session Breakdown & Key Behavioral Findings

| Session | Task Domain | Raw Acc / Prompt Tok | Trunc-30 Acc / Prompt Tok | Unbloat Acc / Prompt Tok | Unbloat vs. Raw Input |
| :--- | :--- | ---: | ---: | ---: | ---: |
| `S1_log_forensics` | 340-line DB deadlock & pool log | 2/2 (33,763) | 0/2 (3,426) | **2/2 (4,781)** | **-85.84%** |
| `S2_code_bug_math` | 255-line billing bug + tax math | 2/2 (5,160) | 0/2 (1,260) | **2/2 (7,367)** | +42.77% *(see §5.4)* |
| `S3_json_mesh_audit` | 45-service mTLS & quota JSON | 2/2 (8,152) | 0/2 (915) | **2/2 (5,888)** | **-27.77%** |
| `S4_rfc_quorum_spec` | Multi-section RFC-409 SLA math | 2/2 (10,094) | 0/2 (2,155) | **2/2 (2,934)** | **-70.93%** |
| `S5_revisions_and_branches` | 5 runbook drafts + 3 dead branches | 2/2 (25,804) | 2/2 (9,414) | **2/2 (12,860)** | **-50.16%** |
| `S6_cross_artifact_synthesis` | Cross-file Redis log + RFC SLA | 2/2 (40,677) | 0/2 (5,090) | **2/2 (6,079)** | **-85.06%** |

#### Qualitative Observation 1: Protection Against Preview Cutoff Hallucination
In `S1_log_forensics` Q1, the 115-character hotspot preview inside the X-Ray digest clipped `lock_wait_ms=4750` right after `47`. Rather than guessing `47`, `glm-5.3` followed Unbloat's non-guessing rule, invoked `unbloat_unfold` around `L194`, read the verbatim line, explicitly noted in its response that the X-Ray preview had clipped `4750`, and returned the exact integer `4750`.

#### Qualitative Observation 2 (§5.4): Small-Artifact Crossover & Distractor-Induced Reasoning Spin (`S2_code_bug_math`)
We report `S2_code_bug_math` transparently as an informative boundary condition:
- `billing.py` is relatively compact (~1,800 raw tokens), and the evaluation ran only 2 user questions while `glm-5.3` made 3 `unbloat_unfold` calls (each re-sending tool schemas). Thus, 2-turn input tokens were `7,367` vs `5,160` raw (`+2,207` input tokens).
- **However**, inspect the model's server-reported output & reasoning telemetry on `S2`:
  - `raw_full_context` spent **`3,030` reasoning tokens** (`3,916` completion tokens, `35.62s` wall time) scanning through 8 irrelevant `validate_ledger_partition` distractor functions.
  - `unbloat` unfolded **only** the constants header and `compute_tiered_rebate` / `finalize_invoice`, solving the exact `294,548` invoice trace in **`840` reasoning tokens** (`1,910` completion tokens, `22.11s` wall time — **37.9% faster** and **`-2,006` fewer output completion tokens**).
  - Because frontier APIs price output/reasoning tokens at **$5\times$** the rate of input tokens (e.g., `$15/M` output vs `$3/M` input), saving `2,006` output tokens (`-$0.0301`) more than offsets `+2,207` input tokens (`+$0.0066`), making `unbloat` **32.0% cheaper in total session dollar cost (`$0.0508` vs `$0.0742`)** even on a 2-turn small-file task, while breaking even on pure input tokens by Turn 4.

---

## 6. Limitations & Boundary Conditions

1. **Ultra-short 1-turn tasks on small files (<1,500 tokens):** When a payload is needed in its entirety on a 1-turn prompt, folding + unfolding adds one extra tool round-trip. Unbloat mitigates this with `min_fold_tokens` (bypassing inline payloads $\le 140$ tokens) and recommends direct inline reading when 100% of a small file (<120 lines) must be edited at once.
2. **Unstructured dense prose without headings or lexical anchors:** While AST code, logs, JSON, and sectioned documents compress at 85–94% with clear line coordinates, unformatted single-paragraph transcripts rely on chunked window anchors (`[L1-L50]`, `[L51-L100]`) and keyword search (`unbloat_search`).
3. **Local disk persistence:** Vault slots reside in `.unbloat/` on local disk; stateless cloud sandboxes must mount or persist `.unbloat/` across container restarts if resuming long-paused sessions.

## Study 3 — Strategy head-to-head (5 workloads, 24 evidence checks)

All arms share one simulator (`benchmarks/compare_strategies.py`), bill their own auxiliary calls,
and are scored on reaching an exact line. Headline (full table in README):

| Arm | Tokens | Claude 5m $ | Evidence |
| :--- | ---: | ---: | :--- |
| raw | 2,882,473 | 2.2587 | 24/24 |
| head/tail 30 | 855,287 | 0.6798 | 0/24 |
| middle-out 50% | 1,749,014 | 1.3808 | 10/24 |
| LLM summarization | 318,566 | 0.4419 | 5/24 |
| retrieval-only RAG | 282,036 | 0.9021 | 6/24 |
| unbloat 0.2 | 305,435 | 0.2539 | 24/24 |
| **unbloat 0.4** | **305,435** | **0.2539** | **24/24** |

Interpretation rules we hold ourselves to:
1. Token count alone is not a win — cost per *retained evidence unit* is the metric that matters,
   and on that axis Unbloat beats every lossy arm by 3.6–13.8×.
2. RAG's low token count hides 86 hot-cache invalidations and a 25% retention rate.
3. Delta digests only help re-read workloads; on `reread_coding_loop` they cut tokens 60%
   (32,273 → 12,927) at identical retention. We report that workload separately instead of
   blending it into an average that would flatter us.
4. Arms 2–5 re-implement the documented strategy; they are not vendor binaries.

## Study 4 — Live blind parity (single reference model, server usage)

3 forensic questions on a 340-line log: raw 3/3 at 51,721 prompt tokens; unfolded digest 3/3 at
12,850 tokens (−75.2%, tool calls included); head/tail 30-line cap 0/3. Single model, single
payload: directional evidence for "same answers, fewer tokens", not a proof for every model.

## Study 5 — Model-agnostic live parity (9 models, 7 vendors, 3 payloads, 81 checks)

Arms: raw context / head-tail-30 truncation / Unbloat digest with up to 3 billed tool round-trips.
Payloads: incident log, Python billing module, JSON service-mesh manifest. Harness accepts every
tool-call dialect the models emit (XML-ish tags, JSON arguments, bare `unbloat unfold 10-40`) and
also scores models that never call a tool.

Aggregate across 9 models (`glm-5.3`, `glm-5.3-flash`, `deepseek-v4-pro`, `deepseek-v4.1-flash`,
`kimi-k2.8`, `mimo-v2.6-pro` verified on 0.4.0 via `--arms unbloat` against the same 0.3.3
`raw`/`trunc30` baseline; `claude-sonnet-5`, `gemini/gemini-3.8-flash`, `qwen3.8-flash` on 0.3.2
re-scored with strict boundary grading before that provider key hit its $2.04 budget cap):

| arm | facts | line refs | prompt tokens | calls |
| :--- | :--- | :--- | ---: | ---: |
| raw | 78/81 | 42/54 | 804,315 | 86 |
| head/tail 30 | 18/81 (1 err) | 8/53 | 87,815 | 86 |
| **unbloat** | **81/81** | **54/54** | **88,339 (−89.0%)** | 108 |

Per correct answer: raw 10,312 tokens, truncation 4,879, Unbloat 1,091 (9.5× cheaper). On the 6
models verified on 0.4.0 alone: raw 51/54 facts / 27/36 lines (531,346 tok) vs Unbloat 54/54
facts / 36/36 lines (51,159 tok, −90.4%, 62 calls). Full per-model table is in `README.md` and
raw rows are in `benchmarks/results/live_multi_model.json`.

Product & harness defects found and fixed during this study:
1. Tool dialect drift — three distinct syntaxes, plus one model that answered without tools.
2. Reasoning models returning empty `content` with `finish_reason=length`.
3. Numeric formatting (`250_000` vs `250000`) scored as wrong; substring matching also falsely
   accepted `DIVISOR=10000` for `DIVISOR=1000`, now fixed with `(?<![A-Z0-9])...(?![A-Z0-9])`.
4. JSON digest was too shallow for nested collections; it now reports the majority shape and the
   outlier entry with its line anchor (`OUTLIER [L336] svc_mesh_node_31: fail_open=true, ...`).
5. `.txt` labels containing Python code fell back to a plain-text map instead of an AST digest,
   causing `gpt-5.4-mini` to miss `code.floor` and `code.divisor` on 0.3.2 (7/9 facts under strict
   grading). Fixed in 0.3.3 (along with `ast.AnnAssign` uppercase constants).
6. Fixed-temperature models (`kimi-k3` rejects `temperature=0`), slash-containing model names in
   `regression_gate.py`, and missing `line` confirmation checks.
7. Windows `PermissionError` during concurrent `.lock` unlink in `vault._write_lock`.

The harness is endpoint-agnostic; add any OpenAI-compatible model with `--models --merge`.

---

## Study 6: Batched Single-Shot Parity on Google Antigravity Gemini 4 (`0.5.0`)

To validate Unbloat 0.5.0's single-shot `fold(focus=...)` feature on the Gemini 4 family while
minimizing quota, `benchmarks/live_antigravity_gemini4.py` packs all three Study 5 payloads
(340-line `worker.log`, 203-line `billing.py`, 502-line `mesh.json`) and all 9 strict-graded
questions into **one** batched `agy -p --output-format json` call per model at `-low` effort.
Focus queries are derived strictly from question keywords (`deadlock|saturat`,
`REBATE_CAP|FLOOR|effective_bps`, `fail_open.*true`).

Per-payload token sizes (`tiktoken:o200k_base`):
- `worker.log` (340 lines): 16,261 raw → 1,423 `trunc30` → **1,051** `fold+focus` (−93.5%)
- `billing.py` (203 lines): 2,263 raw → 301 `trunc30` → **664** `fold+focus` (−70.7%)
- `mesh.json` (502 lines): 3,869 raw → 228 `trunc30` → **386** `fold+focus` (−90.0%)
- Full batched prompt (including instructions & 9 questions): **22,719** raw → 2,278 `trunc30` → **2,426** `fold+focus` (**−89.3%**).

Live results (`benchmarks/results/live_single_shot_parity.json`, medium reasoning effort, 0.6.0):
- `gemini-4-hydrogen-medium` (`trunc30`): 2/9 facts, 1/6 lines, 14.23s (30,106 input incl. fixed ~27k host CLI system envelope, 1,147 thinking, 1,324 output).
- `gemini-4-hydrogen-medium` (`unbloat_focus`): **9/9 facts, 6/6 lines**, 15.11s (30,251 input, 1,213 thinking, 1,369 output).
- `gemini-4-neon-medium` (`trunc30`): 2/9 facts, 1/6 lines, 22.42s (29,400 input, 1,670 thinking, 1,756 output).
- `gemini-4-neon-medium` (`unbloat_focus`): **9/9 facts, 6/6 lines**, 22.62s (29,539 input, 1,686 thinking, 1,842 output).
- `gemini-4-carbon-medium` (`trunc30`): 4/9 facts, 1/6 lines, 41.15s (29,398 input, 2,439 thinking, 2,589 output).
- `gemini-4-carbon-medium` (`unbloat_focus`): **9/9 facts, 6/6 lines**, 24.87s (29,540 input, 1,348 thinking, 1,504 output).

---

## Study 7: Ingress Head-to-Head vs the Five Tools Unbloat Is Compared To (`0.7.0`)

`benchmarks/study7_ingress_headtohead.py` (no API key, no network, ~10 s, deterministic).

### 7.1 Why this study exists

Studies 1–6 compare Unbloat against *generic strategies* (truncation, middle-out, periodic
summarization, retrieval-only RAG). Study 7 compares it against the **specific mechanisms of the
five tools people actually name** — Caveman, RTK, Context Mode, LLMLingua and Claude Token
Optimizer — because their published numbers optimise for a different quantity: tokens removed
alone, with no accuracy measured in the same run.

### 7.2 Method

* **Corpus (5 payloads, 10 questions):** 420-line service log, 153-line Python module, 300-record
  JSON manifest (one record `fail_open: true`, one record `replicas: 5`), pytest run
  (1 failed / 283 passed), 243-line unified diff (one `# BUG: signature check bypassed` line in
  hunk 7, one guard line in hunk 12).
* **Two questions per payload.** Q1 = the incident/anomaly question. Q2 = a follow-up about a
  *different* hidden line. This is the axis lossy tools fail: bytes that were filtered are gone,
  so a second question cannot be answered at any price.
* **Arms** (each a faithful re-implementation of the published mechanism; no vendor binary):
  `raw`, `caveman_trim` (keep lines whose tokens overlap the ask + 5-line window),
  `rtk_filter` (keep error/assert lines + head/tail), `context_offload` (store locally, grep
  top-k on query), `unbloat_fold` (lossless digest; unfold the anchors the digest printed, then
  keyword `search`, then the enclosing span if nothing short applied).
* **No peeking.** The only inputs to retrieval are the question text and the arm's own artifact.
  The needle (answer substring) is known only to the grader. `_self_check()` asserts every needle
  is on the declared line before the run.
* **Billing.** First pass billed once per payload. Each retrieval costs `24 + tokens(returned)`.
  Unbloat is charged for *every* unfold/search it performs, per question — a conservative
  accounting, since a real session would reuse a slice already in context.

### 7.3 Aggregate result

| Arm | Tokens | Cut vs raw | Questions answered | Tokens / answer | Tokens / question |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `raw` | 30,893 | — | 10/10 (100%) | 3,089 | 3,089 |
| `caveman_trim` | 2,162 | −93.0% | 1/10 (10%) | 2,162 | 216 |
| `rtk_filter` | 1,738 | −94.4% | 6/10 (60%) | **290** | 174 |
| `context_offload` | 844 | −97.3% | 3/10 (30%) | **281** | 84 |
| **`unbloat_fold`** | **3,837** | **−87.6%** | **10/10 (100%)** | 384 | 384 |

### 7.4 Per-payload detail (tokens · answered)

| Payload | raw | caveman_trim | rtk_filter | context_offload | unbloat_fold |
| :--- | ---: | ---: | ---: | ---: | ---: |
| service.log | 10,513 · 2/2 | 1,512 · 0/2 | 276 · 1/2 | 239 · 1/2 | 835 · 2/2 |
| billing_engine.py | 2,312 · 2/2 | 130 · 1/2 | 112 · 2/2 | 113 · 1/2 | 393 · 2/2 |
| cluster_manifest.json | 10,809 · 2/2 | 90 · 0/2 | 1,068 · 0/2 | 284 · 0/2 | 1,589 · 2/2 |
| pytest_output.txt | 3,173 · 2/2 | 187 · 0/2 | 139 · 2/2 | 99 · 0/2 | 179 · 2/2 |
| auth_verify.patch | 4,086 · 2/2 | 243 · 0/2 | 143 · 1/2 | 109 · 1/2 | 841 · 2/2 |

### 7.5 Findings

1. **Lossy arms are competitive only on error-shaped questions.** `rtk_filter` beats Unbloat on
   `service.log` (276 vs 835 tokens) and `pytest_output.txt` (139 vs 179) because those needles
   *are* error lines. It answers 0/2 on the JSON manifest and 1/2 on the diff, and is cheaper
   per answer it actually gives (290 vs 384 tokens).
2. **The follow-up question is the separator.** Q2 is always a non-error fact; lossy arms answer
   1/10, 6/10, 3/10 in total because the line no longer exists in any reachable form, while
   Unbloat answers 10/10 at −91.6% tokens.
3. **Both cost columns must be read.** Per answer given, Unbloat (384) is more expensive than
   context_offload (281) and rtk_filter (290); per question asked it is cheaper than raw
   (3,089) and buys 4-7 answers those arms drop. Reporting only one column would be marketing
   either way.
4. **Defects found by the benchmark, fixed in 0.7.0** (the reason this study changed the parser):
   * a unified diff was classified as `python` and outlined as 20 identical `def _check` spans —
     the `# BUG` line was not an anchor anywhere. Fix: `diff` content type + hunk index +
     two-tier risky-added-line index with grouped low-signal suppression.
   * a pytest run in a `.txt` file was classified as `document`; the failing assertion never
     appeared in the digest. Fix: `testreport` content type classified by content
     (pytest / go test / jest / cargo markers), surfacing failing tests, assertion detail, verdict.
   * a JSON **array** of 300 records with one `fail_open: true` produced a "Plain Text Map" with
     no outlier. Fix: `_json_records_outliers()` — categorical fields (`1 < distinct ≤ 3`) vote,
     outlier reported as `OUTLIER [L43] svc_041: fail_open=true`.
   * "what can throw inside this class?" required unfolding the whole class. Fix: one-line
     `Notable Anchors` index (`raise` / `except` / `assert` / `TODO`) with line coords, capped so
     existing token budgets hold (regression-tested).

### 7.6 What was not run, and why

* **LLMLingua** — requires a local perplexity LM + torch; `--with-llmlingua` executes the real
  package when installed and prints `skipped: <error>` when it is not. No estimate is substituted.
* **Claude Token Optimizer** — targets session-startup files (`CLAUDE.md`), not tool output. It
  has no arm on this corpus by construction; its published number is a one-time startup saving.
* Arms 2–4 are **re-implementations of documented mechanisms**, not vendor binaries. This is the
  same honesty rule as Study 3: the mechanism is what is being compared, and the arm interface
  is one function if a vendor wants the real binary measured.

### 7.7 Correction (0.9.0): the Unbloat arm was under-billed

The first published version of this study charged the Unbloat arm for the `unfold` slice but
not for the `search` output the resolver consumed to find the line. An audit caught it; 0.9.0
bills every tool result, including a zero-match search. Effect on the aggregate: Unbloat
**2,598 -> 3,837 tokens** (−91.6% -> −87.6%), still **10/10** answered. The competitor arms were
re-run unchanged in the same pass (`context_offload` 813 -> 844 tokens, because question
keywords now keep short/numeric tokens). Conclusion quality is unchanged; the cost gap in
Unbloat's favour narrowed, and the per-answer comparison now favours the cheap filters, which
is stated in the table rather than hidden.

---

## 8. Study 8: Live Multi-Turn Claude Sonnet Prompt-Cache Benchmark (0.9.25)

`python benchmarks/study8_live_claude_cache.py` -> [`benchmarks/results/study8_live_claude_cache.json`](../benchmarks/results/study8_live_claude_cache.json)

### 8.1 Motivation

Study 1 and Study 3 simulate Anthropic 5-minute prompt-cache billing deterministically, and Study 7 compares ingress mechanisms offline. Study 8 validates the prompt-cache and cost thesis **live** on a real multi-turn Claude Sonnet session (`claude-sonnet-5-5-low`), using real provider `usage` counters (`input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking_tokens`) inside the 5-minute cache TTL window.

### 8.2 Method

* **Corpus and grader:** Reuses the exact 5 payloads and 10 strict verbatim needle checks from Study 7 (`service.log`, `billing_engine.py`, `cluster_manifest.json`, `pytest_output.txt`, `auth_verify.patch`).
* **Multi-turn protocol:** Each arm runs as one continuous 5-turn conversation (one payload + its Q1/Q2 per turn) via `agy --input-format stream-json --output-format stream-json`, keeping prior turns append-only so prompt caching stays hot across turns.
* **Arms:** `raw` passes raw payloads directly; `unbloat` folds each payload with `UnbloatVault` and retrieves exact slices via `unfold`/`search` for both Q1 and Q2 on every turn without peeking at answers.
* **Accounting:** Because `agy` stream-json usage snapshots are cumulative per conversation and `input_tokens` excludes cache reads, per-turn counts are computed as exact deltas between consecutive snapshots (`prompt_tokens_total = input_tokens + cache_read_input_tokens`). Because `cache_creation_input_tokens` is not exposed separately by the runner, cost is reported honestly as a range using Claude Sonnet pricing ($3/MTok input, $15/MTok output): lower bound bills uncached input at 1.0x, upper bound at 1.25x (cache write), with cache reads at 0.10x.

### 8.3 Aggregate result (5 turns each)

| Metric | `raw` | `unbloat` | Delta |
| :--- | ---: | ---: | ---: |
| Accuracy (Study 7 strict needle match) | **10/10 (100%)** | **10/10 (100%)** | parity |
| Payload message size (`o200k_base` local) | 31,409 | **6,006** | **-80.9%** |
| Real uncached `input_tokens` | 116,535 | **48,985** | **-58.0%** |
| Real `cache_read_input_tokens` | 254,168 | **197,598** | **-22.3%** |
| Real total prompt tokens | 370,703 | **246,583** | **-33.5%** |
| Prompt-cache hit rate (whole session) | 68.6% | **80.1%** | **+11.5 pts** |
| Real `output_tokens` (`thinking_tokens`: 0) | 364 | 333 | -8.5% |
| Estimated API cost (1.0x uncached lower bound) | $0.4313 | **$0.2112** | **-51.0%** |
| Estimated API cost (1.25x write upper bound) | $0.5187 | **$0.2480** | **-52.2%** |

### 8.4 Per-turn behavior and caveats

* **Turns 2 to 5 cache efficiency:** From turn 2 onward, `raw` paid 11k to 20k uncached input tokens per turn (68% to 87% cache hit rate), while `unbloat` paid only 2.9k to 4.3k uncached input tokens per turn (**91% to 94%** cache hit rate).
* **Fixed agent overhead:** Every turn in both arms carries roughly 34k tokens of the host agent's system prompt and tool definitions. This shared fixed cost is included in all provider totals above, which makes total prompt reduction (-33.5%) more conservative than payload-only reduction (-80.9%), yet real dollar savings still land at **-51.0% to -52.2%**.
* **Run order and latency:** `raw` ran first; both arms started turn 1 with the same 11,593 cached tokens of host system prompt. Total wall time was 14.7s (`raw`) vs 16.5s (`unbloat`); per-turn reported latencies are recorded in `latency_ms_reported`.
* **Reproducibility:** Run `python benchmarks/study8_live_claude_cache.py --rescore` to re-verify all deltas, grades, and cost bounds offline from the saved JSON without spending quota.
