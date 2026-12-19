---
name: unbloat
description: >-
  Lossless context-window folding, single-version whiteboards, clean-room trial-and-error
  quarantine, and prompt-cache-TTL-aware compaction. Activate whenever inspecting large files,
  logs, command outputs, or JSON (>140 tokens), iterating through multiple draft revisions,
  debugging across dead-end hypotheses, or managing long sessions to slash input token bloat
  by 60-85% while keeping reasoning and answer quality at 100%.
license: MIT
metadata:
  author: GaryChen21
  version: "0.7.0"
  tags: "Context Engineering, Token Optimization, Prompt Caching, MCP, Lossless Folding"
---

# Unbloat

Unbloat the context window: shrink cumulative input replay by 60-85% **without tearing a single page**.

## Non-Negotiable Principle: Zero Reasoning Degradation

Unbloat targets **redundant input context replay**, never intelligence:

1. **Full thinking budget:** Think as deeply and thoroughly as the task requires. Never shorten internal reasoning, verification, or mathematical/logical rigor.
2. **Natural, clear prose:** Communicate clearly and completely in the user's language. Never degrade grammar or omit important explanations.
3. **Zero blind guessing:** A folded digest is a **line-indexed X-Ray map**, not a substitute for verbatim code or data. Whenever a decision, edit, or answer depends on specific lines inside a folded slot, **always unfold or search those exact lines first**.

---

## Why Input Tokens (and how caching fits)

The bill is `Σ_turn (tokens_in_prefix × rate)`. Prompt caching only changes `rate`
(≈0.10–0.25× on a hit, 1.0–1.25× on a write, full price after TTL expiry) — it never
changes `tokens_in_prefix`. A cached token is **cheaper, not free**: a 50k prefix
replayed 20 turns at 0.10× still bills 100k cached-token units.

So the two techniques compose, they do not compete:

- **Folding shrinks the volume** that has to be cached or pre-filled at all → it removes
  the `O(N²)` growth term.
- **Caching discounts the rate** on whatever volume survives.
- They meet only at invalidation: rewriting an early prefix while the cache is hot
  throws the discount away, which is exactly what Fold 4 prices before compacting.

Practical consequence: fold **at ingress** (per tool call, per file, per log), so the raw
payload never enters the history at all. Folding later costs one full-price replay of the
bloat and one cache rewrite.

---

## Hard Limits (do not fight them)

- `unfold` returns at most **500 lines** per call — page with `start-end`; the reply tells
  you the next range.
- `fold` refuses payloads above **8 MiB**; split the source instead of retrying.
- `search` aborts a pathological regex after **2 s** and returns partial matches.
- Slot IDs are `s_[0-9a-f]{8,64}`; anything else is rejected (no path traversal).
- The vault keeps evidence forever by design. Run `unbloat_prune` /
  `unbloat prune --max-age-days 14 --keep-newest 500` on long-lived projects.
- Token counts use OpenAI `o200k_base` (exact only for OpenAI-family models; other
  providers differ ~±10–15%) — never quote a saving as if it were provider-exact.

---

## Portability (works with any model)

The digest is plain text: `[L120-L160] def charge(...)`. Any model that reads text can use it —
no vendor tool schema, no embeddings, no special tokens. Tool calling is an **optional
accelerator**: if the host exposes MCP tools use them, else use the CLI, else simply read the
digest and answer from it. Nothing here branches on a model name.

## Tool Resolution (MCP First, CLI Fallback)

Use whichever interface is available in the current host:

1. **MCP Tools (preferred when attached):**
   `unbloat_fold`, `unbloat_unfold`, `unbloat_search`, `unbloat_board`, `unbloat_branch`, `unbloat_checkpoint`, `unbloat_stats`, `unbloat_prune`
2. **CLI Fallback (works in any shell-capable agent):**
   Run `unbloat <subcommand>` if installed on `PATH`, or run the bundled zero-dependency runner directly:
   `python "<skill_dir>/scripts/unbloat_run.py" <subcommand>`

---

## The 4 Unbloat Folds

### Fold 1: Lossless Ingress Folding (Files, Logs, JSON, Command Output)

Raw logs, bulky command outputs, large source files, and big JSON payloads replay on **every subsequent turn** ($O(T^2)$ cumulative cost). Fold them at ingress instead of dumping hundreds of raw lines into chat history:

- **Command execution (>30 lines expected):**
  `python "<skill_dir>/scripts/unbloat_run.py" run -- <command>` (or `unbloat run -- <command>`)
- **Large file or payload (>140 tokens):**
  Call `unbloat_fold(content, label)` or `unbloat fold <path>`.
- **Homogeneous JSON (service lists, manifests):** the digest reports the shared shape and
  names the outlier entries with their line anchors (`OUTLIER [L336] svc_mesh_node_31:
  fail_open=true, ...`) — read that before unfolding 300 lines of identical config.
- **Re-reading a file you already folded:** fold it with the **same `label`**. The digest
  automatically becomes a DELTA view (`Changed vs s_<old>`), which typically costs a third of
  the full outline. Keep the label stable (`billing.py`, not `billing.py (2)`).
- **Iterating on a draft:** prefer `unbloat_board(action="set", name=..., path="<file>")` or
  `unbloat_board(action="patch", name=..., old_text=..., new_text=...)` so full drafts are not
  re-sent in tool-call arguments. When reading, pass `since_version=<v-1>` for a delta.
- **Tight budget:** pass `budget_tokens` to `unbloat_fold`; the outline shrinks to fit.
- **Zero-ingress & single-shot folding:** always pass `path` (not raw `content`) to `unbloat_fold`
  when the file is on disk so raw bytes never enter tool-call arguments. When you already know
  what to inspect, pass `focus="<regex>"` to inline matching verbatim snippets in the **same**
  round-trip (eliminating a second unfold call).
- **Targeted verbatim recall:**
  Read the `[Lstart-Lend]` structural coordinates in the digest, then call:
  - `unbloat_unfold(slot_id, start_line, end_line)` or `ranges=[[10,25],[180,210]]` (single-turn multi-slice) / `unbloat unfold <slot_id> 10-25,180-210`
  - `unbloat_search(slot_id, query)` / `unbloat search <slot_id> "<pattern>"`

**Rule:** Never run blind `head -30` on a 500-line log and risk missing an error on line 312. Fold the full output losslessly so every error hotspot and symbol span is indexed and retrievable.

### Fold 2: Single Living Whiteboard (Eliminate v1..vk Draft Stacking)

When iterating on a spec, plan, document, schema, or multi-revision artifact across 2+ turns, do not re-paste full superseded drafts repeatedly into linear chat:

- Update the authoritative single state without dumping full text into chat:
  `unbloat_board(action="set", name="<slug>", path="<file>", note="<what_changed>")` (or `action="patch"` with `old_text`/`new_text` for small edits; use `content` only when no file exists on disk).
- Read the single latest revision when needed:
  `unbloat_board(action="get", name="<slug>")`
- In chat replies, show only the **focused diff or changed section** plus the board receipt unless the user asks for the full text printed inline.

### Fold 3: Clean-Room Branching (Quarantine Dead-End Trial & Error)

Multi-step debugging and open-ended exploration generate failed hypotheses that pollute attention ("context rot") and burn tokens for the rest of the session:

- When testing uncertain hypotheses, either isolate exploration in a subagent returning only the verified conclusion, or track attempts in an Unbloat branch:
  1. `unbloat_branch(action="start", name="<slug>", text="<goal>")`
  2. `unbloat_branch(action="note", name="<slug>", text="<failed_hypothesis_and_why>")`
  3. `unbloat_branch(action="resolve", name="<slug>", text="<verified_root_cause_and_fix>")`
- Raw dead-end notes remain archived in a vault slot for handoff capsules and preventing repeated experiments. **Note:** logging to a branch does not retroactively delete earlier tool calls from linear chat history — use a subagent or `unbloat_checkpoint` handoff when you need to physically drop dead turns.

### Fold 4: Prompt-Cache-TTL-Aware Compaction (The 5-Minute Rule)

Mutating or compacting early conversation messages while the provider's 5-minute prompt cache is **HOT** invalidates the 75-90% cached prefix discount and can cost **more** than keeping the prefix untouched.

- Before recommending `/compact` or starting a fresh handoff session, run:
  `unbloat_checkpoint(active_context_tokens=<est_total>, reclaimable_tokens=<est_bloat>, provider="anthropic-sonnet")`
- Follow the returned economic verdict:
  - `HOLD_PROTECT_HOT_CACHE`: Do **not** mutate early prefix while cache is hot unless bloat exceeds the break-even turn horizon $R^*$.
  - `COMPACT_NOW_CACHE_COLD` or `COMPACT_NOW_HIGH_PAYOFF`: Emit the generated `handoff_capsule` so the session can compact or continue cleanly with zero cache-break penalty and zero amnesia.

See [references/cache-math.md](./references/cache-math.md) for the closed-form break-even proof and provider parameters.

---

## Zero-Touch Mode, API Proxy & Auditing (0.6.0)

- **Wrap any noisy MCP server transparently:** `unbloat proxy -- <server-cmd>` intercepts bulky `tools/call` responses above `--threshold` (default 400 tok) before they reach context, and injects `unbloat_unfold`/`unbloat_search`/`unbloat_stats` inline.
- **Cache-safe HTTP/API reverse proxy (rewrites past `messages[]`):** `unbloat api-proxy --upstream https://api.anthropic.com --mode cache-safe` (then point `ANTHROPIC_BASE_URL` or `OPENAI_BASE_URL` to `http://127.0.0.1:8787`). Protects hot 5-minute prompt caches by folding only trailing new tool results while hot, and rewrites older bulky tool results once cold (or immediately with `--mode aggressive`).
- **Byte-exact restore:** `unbloat restore <slot_id> [-o file]` reconstructs the exact original UTF-8 text (preserving CRLF, trailing newline, and Unicode separators `U+2028`/`U+0085`).
- **Claude Code hooks:** run `unbloat hook snippet --client claude-code` (or `--client mcp-proxy`) for ready-to-paste `PreToolUse` (auto-wraps bulky test/build Bash commands) and `PostToolUse` (auto-folds `mcp__*` outputs) config.
- **Audit real past sessions offline:** `unbloat audit [path-to-jsonl]` (defaults to `~/.claude/projects`) reports cumulative `O(N²)` replay, top bloat bombs, hot-cache thrash events, and estimated dollar savings without sending data over the network.

## Reporting Savings

When the user asks how many tokens were saved (or at session wrap-up on long tasks), call `unbloat_stats` / `unbloat stats` and report the exact measured figures from the ledger, never guessed percentages. State the tokenizer alongside the number and label cross-provider figures as estimates.
