# Context Origami

> **Don't cut your AI's context window with scissors. Fold it like origami.**  
> **67.7% – 87.9% fewer input tokens** · **100.0% reasoning & accuracy parity** · **5-minute prompt-cache aware** · **Zero required dependencies**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](./pyproject.toml)
[![MCP Compatible](https://img.shields.io/badge/MCP-Stdio%202025--03--26-00A67E.svg)](./mcp_config.json)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skill-Universal-orange.svg)](./skills/context-origami/SKILL.md)

**Context Origami** is a universal Agent Skill (`SKILL.md`), Model Context Protocol (`MCP`) server, and CLI (`origami`) that attacks the **90% of your AI bill caused by quadratic $O(T^2)$ input context replay**—without restricting `thinking` tokens, dumbing down prose, or losing middle-of-file evidence.

Works with **Claude Code, Google Antigravity, Cursor, Codex, Gemini CLI, Claude Desktop, Windsurf, VS Code Copilot, Cline, and Hermes**.

---

## Why Existing "Token Saver" Skills Fall Short

1. **Output-shortening prompts ("talk terse") target the wrong 10%:** In real multi-turn sessions, ~90% of billed tokens are **accumulated input history re-sent on every turn**, not the assistant's fresh reply. Worse, forcing broken prose can degrade explanation clarity.
2. **Hard line caps (`head -30` / `tail -20`) blind the model:** Truncating a 350-line log or module permanently deletes the middle lines where root-cause stacktraces and bugs live (**16.67% accuracy** in our live LLM evaluation).
3. **Naive periodic `/compact` breaks your 5-minute Prompt Cache:** Rewriting early chat messages while a provider's 75–90% prompt cache is **hot** invalidates the cached prefix and forces expensive full-rate cache re-writes (**The Prefix-Mutation Paradox**).

Context Origami solves all three while leaving the model's internal chain-of-thought (`thinking`) **100% untouched**.

---

## Empirical Benchmark Results

Full methodology, mathematical proofs, datasets, and raw JSON outputs are published in [**`docs/RESEARCH.md`**](./docs/RESEARCH.md) and reproducible via `python benchmarks/run_all.py`.

### Study 1: 100-Turn Exact BPE (`tiktoken:o200k_base`) & Prompt-Cache Simulation
*4 realistic 25-turn workloads (Incident Log Triage, Multi-File Feature Engineering, RFC Spec Synthesis, and Bursty Hot-Cache Coding), charging full token costs for every `origami_unfold` call and returned slice:*

| Strategy | Cumulative Input Tokens | Peak Window | Uncached Cost | OpenAI Cached Cost | Claude 5m Cached Cost | Evidence Retention |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Raw Full Context | 2,468,780 | 56,042 | $4.9376 | $2.1282 | $1.8174 | **100.0%** |
| Hard 30-Line Cap (`head/tail`) | 459,599 (-81.4%) | 10,044 | $0.9192 | $0.4051 (-81.0%) | $0.3546 (-80.5%) | 0.0% *(lossy)* |
| Cache-Blind Compaction (every 3 turns) | 987,448 (-60.0%) | 22,611 | $1.9749 | $1.1952 (-43.8%) | $1.3599 (-25.2%)* | 0.0% *(lossy)* |
| **Context Origami (4 Folds)** | **299,801 (-87.9%)** | **4,819 (-91.4%)** | **$0.5996** | **$0.2743 (-87.1%)** | **$0.2499 (-86.3%)** | **100.0%** |

*\*On the rapid `bursty_hot_cache` workload, cache-blind compaction cut raw tokens by 53.3% yet saved only **7.2%** on Anthropic 5m cached billing due to repeated hot-cache invalidations, whereas **Context Origami saved 84.0%**.*

### Study 2: Live Frontier Reasoning LLM Blind Evaluation (`glm-5.3`, 6 Multi-Turn Sessions, 12 Ground-Truth Tasks/Arm)
*Server-reported `usage.prompt_tokens`, `completion_tokens`, and `reasoning_tokens` with live autonomous tool calling (`origami_unfold`, `origami_search`, `origami_board_get`):*

| Live Evaluation Arm | Objective Accuracy | Server `prompt_tokens` | Server `completion_tokens` | Server `reasoning_tokens` |
| :--- | ---: | ---: | ---: | ---: |
| Raw Full Context | **12 / 12 (100.00%)** | 123,650 | 5,430 | 3,736 |
| Hard 30-Line Truncation | 2 / 12 (16.67%) | 22,260 (-82.00%) | 6,363 (+17.18%) | 3,580 |
| **Context Origami (Live MCP Tools)** | **12 / 12 (100.00%)** | **39,909 (-67.72%)** | **4,790 (-11.79%)** | **2,379** *(focused, zero distractor spin)* |

---

## How The 4 Origami Folds Work

```mermaid
flowchart LR
    A["Bulky Logs / Code / Drafts / Retries"] --> B["Context Origami Engine (.origami/)"]
    B --> F1["Fold 1: Structural X-Ray Digest (~12% tok)"]
    B --> F2["Fold 2: Single-Version Living Whiteboard"]
    B --> F3["Fold 3: Clean-Room Branch Quarantine"]
    B --> F4["Fold 4: 5-Min Cache-TTL Break-Even Scheduler"]
    F1 & F2 & F3 & F4 --> C["Lean Active Context Window (-68% to -88% tokens)"]
    C <-->|"On-demand verbatim unfold(Lstart-Lend)"| B
    C --> D["LLM Full Reasoning (100% Accuracy)"]
```

1. **Fold 1 — Lossless Ingress Folding (`origami fold` / `origami run`):** Stores 100% of raw files, command outputs, JSON, and logs in `.origami/slots/` (content-addressed SHA-256) and emits a compact **Structural X-Ray Map** (AST classes/functions with `[Lstart-Lend]` spans, deduplicated log error hotspots with exact line numbers, JSON schemas, or document TOCs). The agent unfolds only the exact 20–50 verbatim lines it needs.
2. **Fold 2 — Single Living Whiteboard (`origami board`):** Keeps iterative drafts (`v1 -> v2 -> v5`) in a single authoritative slot so superseded drafts never stack in chat history.
3. **Fold 3 — Clean-Room Branching (`origami branch`):** Quarantines failed debugging hypotheses outside linear context and collapses them into one verified conclusion.
4. **Fold 4 — Cache-TTL Break-Even Scheduler (`origami checkpoint`):** Computes the closed-form break-even turn horizon $R^*$ so you never destroy a hot 5-minute provider prompt cache prematurely, and emits a lossless **Origami Handoff Capsule** once the cache cools.

---

## Quick Install (Plug Into Any AI Agent)

### Option A: Universal Agent Skill (`npx skills`)
Installs the self-contained skill + bundled zero-dependency Python runner into Claude Code, Cursor, Antigravity, Codex, Windsurf, Cline, and Gemini CLI:

```bash
npx skills add GaryChen21/context-origami
```

### Option B: Direct Multi-Agent Installer (`npx`)
```bash
git clone https://github.com/GaryChen21/context-origami.git
cd context-origami
node bin/context-origami.mjs install
```

### Option C: Native Plugin Doors
- **Google Antigravity:**
  ```bash
  agy plugin install https://github.com/GaryChen21/context-origami
  ```
- **Claude Code (MCP Server):**
  ```bash
  claude mcp add context-origami -- python -m context_origami.cli mcp
  ```
- **Python CLI (`origami`):**
  ```bash
  pip install .
  # Optional exact OpenAI o200k_base BPE counter:
  pip install ".[exact]"
  ```

---

## CLI & MCP Usage Examples

```bash
# 1. Run noisy test/build commands and fold output automatically
origami run -- pytest -vv

# 2. Fold a large log, code module, JSON manifest, or spec
origami fold production_worker.log

# 3. Unfold exact verbatim lines or regex-search inside a folded slot
origami unfold s_9f81c2a0 188-205
origami search s_9f81c2a0 "Deadlock|ERROR"

# 4. Maintain a single-version Living Whiteboard across draft revisions
origami board set migration-plan draft_v3.md --note " tightened rollback threshold to 45 bps"
origami board get migration-plan

# 5. Quarantine dead-end debugging branches
origami branch start auth-401 "Diagnose intermittent refresh 401"
origami branch note auth-401 "Clock skew ruled out (<3ms NTP drift)"
origami branch resolve auth-401 "Race condition on concurrent tab token rotation"

# 6. Check 5-minute Prompt-Cache Break-Even Scheduler before compacting
origami checkpoint --active-tokens 24000 --reclaimable-tokens 9500 --provider anthropic-sonnet

# 7. View live session token savings meter
origami stats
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
```

---

## License

MIT © [GaryChen21](https://github.com/GaryChen21)
