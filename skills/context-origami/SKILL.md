---
name: context-origami
description: >-
  Lossless context-window folding, single-version whiteboards, clean-room trial-and-error
  quarantine, and prompt-cache-TTL-aware compaction. Activate whenever inspecting large files,
  logs, command outputs, or JSON (>140 tokens), iterating through multiple draft revisions,
  debugging across dead-end hypotheses, or managing long sessions to slash input token bloat
  by 60-85% while keeping reasoning and answer quality at 100%.
license: MIT
metadata:
  author: GaryChen21
  version: "0.1.0"
  tags: "Context Engineering, Token Optimization, Prompt Caching, MCP, Lossless Folding"
---

# Context Origami

Fold the context window like origami: shrink cumulative input replay by 60-85% **without tearing a single page**.

## Non-Negotiable Principle: Zero Reasoning Degradation

Context Origami targets **redundant input context replay**, never intelligence:

1. **Full thinking budget:** Think as deeply and thoroughly as the task requires. Never shorten internal reasoning, verification, or mathematical/logical rigor.
2. **Natural, clear prose:** Communicate clearly and completely in the user's language. Never degrade grammar or omit important explanations.
3. **Zero blind guessing:** A folded digest is a **line-indexed X-Ray map**, not a substitute for verbatim code or data. Whenever a decision, edit, or answer depends on specific lines inside a folded slot, **always unfold or search those exact lines first**.

---

## Tool Resolution (MCP First, CLI Fallback)

Use whichever interface is available in the current host:

1. **MCP Tools (preferred when attached):**
   `origami_fold`, `origami_unfold`, `origami_search`, `origami_board`, `origami_branch`, `origami_checkpoint`, `origami_stats`
2. **CLI Fallback (works in any shell-capable agent):**
   Run `origami <subcommand>` if installed on `PATH`, or run the bundled zero-dependency runner directly:
   `python "<skill_dir>/scripts/origami_run.py" <subcommand>`

---

## The 4 Origami Folds

### Fold 1: Lossless Ingress Folding (Files, Logs, JSON, Command Output)

Raw logs, bulky command outputs, large source files, and big JSON payloads replay on **every subsequent turn** ($O(T^2)$ cumulative cost). Fold them at ingress instead of dumping hundreds of raw lines into chat history:

- **Command execution (>30 lines expected):**
  `python "<skill_dir>/scripts/origami_run.py" run -- <command>` (or `origami run -- <command>`)
- **Large file or payload (>140 tokens):**
  Call `origami_fold(content, label)` or `origami fold <path>`.
- **Targeted verbatim recall:**
  Read the `[Lstart-Lend]` structural coordinates in the digest, then call:
  - `origami_unfold(slot_id, start_line, end_line)` / `origami unfold <slot_id> <start>-<end>`
  - `origami_search(slot_id, query)` / `origami search <slot_id> "<pattern>"`

**Rule:** Never run blind `head -30` on a 500-line log and risk missing an error on line 312. Fold the full output losslessly so every error hotspot and symbol span is indexed and retrievable.

### Fold 2: Single Living Whiteboard (Eliminate v1..vk Draft Stacking)

When iterating on a spec, plan, document, schema, or multi-revision artifact across 2+ turns, do not re-paste full superseded drafts repeatedly into linear chat:

- Update the authoritative single state:
  `origami_board(action="set", name="<slug>", content="<full_latest>", note="<what_changed>")`
- Read the single latest revision when needed:
  `origami_board(action="get", name="<slug>")`
- In chat replies, show only the **focused diff or changed section** plus the board receipt unless the user asks for the full text printed inline.

### Fold 3: Clean-Room Branching (Quarantine Dead-End Trial & Error)

Multi-step debugging and open-ended exploration generate failed hypotheses that pollute attention ("context rot") and burn tokens for the rest of the session:

- When testing uncertain hypotheses, either isolate exploration in a subagent returning only the verified conclusion, or track attempts in an Origami branch:
  1. `origami_branch(action="start", name="<slug>", text="<goal>")`
  2. `origami_branch(action="note", name="<slug>", text="<failed_hypothesis_and_why>")`
  3. `origami_branch(action="resolve", name="<slug>", text="<verified_root_cause_and_fix>")`
- Raw dead-end notes remain archived in a vault slot so you never repeat a failed experiment, while active context carries only the clean resolution.

### Fold 4: Prompt-Cache-TTL-Aware Compaction (The 5-Minute Rule)

Mutating or compacting early conversation messages while the provider's 5-minute prompt cache is **HOT** invalidates the 75-90% cached prefix discount and can cost **more** than keeping the prefix untouched.

- Before recommending `/compact` or starting a fresh handoff session, run:
  `origami_checkpoint(active_context_tokens=<est_total>, reclaimable_tokens=<est_bloat>, provider="anthropic-sonnet")`
- Follow the returned economic verdict:
  - `HOLD_PROTECT_HOT_CACHE`: Do **not** mutate early prefix while cache is hot unless bloat exceeds the break-even turn horizon $R^*$.
  - `COMPACT_NOW_CACHE_COLD` or `COMPACT_NOW_HIGH_PAYOFF`: Emit the generated `handoff_capsule` so the session can compact or continue cleanly with zero cache-break penalty and zero amnesia.

See [references/cache-math.md](./references/cache-math.md) for the closed-form break-even proof and provider parameters.

---

## Reporting Savings

When the user asks how many tokens were saved (or at session wrap-up on long tasks), call `origami_stats` / `origami stats` and report the exact measured figures from the ledger, never guessed percentages.
