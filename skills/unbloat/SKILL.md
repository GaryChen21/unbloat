---
name: unbloat
description: >-
  Lossless byte-exact context folding, single-version whiteboards, branch quarantine,
  and 5-minute prompt-cache-aware compaction for large logs, diffs, JSON, test output,
  and MCP payloads (>1k tokens). Preserves 100% reasoning and answer quality.
license: MIT
metadata:
  author: GaryChen21
  version: "0.9.2"
  tags: "Context Engineering, Token Optimization, Prompt Caching, MCP, Lossless Folding"
---

# Unbloat

Shrink `O(N^2)` input context replay on bulky files, logs, diffs, test runs, and JSON without losing a single byte or degrading reasoning.

## Rules

1. **Full thinking & clear prose:** Never shorten internal reasoning or dumb down explanations.
2. **When to use vs skip:** Fold bulky payloads (>1k tokens: logs, diffs, pytest/build output, large code/JSON, minified API blobs). Read tiny files (<1k tokens) directly so tool overhead does not exceed savings.
3. **Zero blind guessing:** A digest is a line-indexed X-Ray map, not the data. Always `unfold` or `search` exact lines before editing or answering.
4. **Zero-ingress MCP:** Always pass `path` (not raw `content`) to `unbloat_fold` and `unbloat_board(set)` when on disk. Pass `focus="<regex>"` to inline matching lines in the same round-trip.
5. **Secrets hygiene:** Add `.unbloat/` to `.gitignore`. Pass `redact_secrets=true` / `--redact` (or `UNBLOAT_REDACT_SECRETS=1`) when folding logs or `.env` files that may contain keys.

## Tool Resolution

- **MCP (preferred when attached):** `unbloat_fold`, `unbloat_unfold`, `unbloat_search`, `unbloat_board`, `unbloat_branch`, `unbloat_checkpoint`, `unbloat_budget`, `unbloat_stats`, `unbloat_prune`.
- **CLI fallback:** `unbloat <cmd>` or `python "<skill_dir>/scripts/unbloat_run.py" <cmd>`.

## The 4 Folds

- **Fold 1 (Ingress Folding):**
  - Commands: `unbloat run -- <cmd>` (add `--focus` or `--redact` as needed).
  - Files: `unbloat_fold(path=..., focus=...)` or `unbloat fold <path> --focus "<regex>"`. Minified JSON is auto-pretty-indexed for browsing while `unbloat restore <slot_id>` recovers exact original bytes.
  - Re-reading a file: reuse the same `label` to emit a smaller delta digest.
  - Recall: `unbloat_unfold(slot_id, start_line, end_line)` (or `ranges=[[10,25],[180,210]]`, or `char_start`/`char_end` on ultra-long lines), `unbloat_search(slot_id, query)`, `unbloat restore <slot_id>`.
- **Fold 2 (Single Living Whiteboard):** `unbloat_board(action="set", name=..., path=...)` or `action="patch"` (`old_text`/`new_text`); read deltas with `action="get", since_version=<v-1>`.
- **Fold 3 (Clean-Room Branching):** `unbloat_branch` (`start` / `note` / `resolve`) archives dead-end attempts for handoff capsules. Note: does not delete prior linear chat turns (use a subagent, `unbloat_checkpoint`, or `unbloat api-proxy` for that).
- **Fold 4 (5-Minute Prompt-Cache Scheduler):** Call `unbloat_checkpoint(active_context_tokens, reclaimable_tokens, provider)` before `/compact`. Hold while cache is hot unless bloat beats break-even $R^*$; emit `handoff_capsule` when cold or high payoff. See [references/cache-math.md](./references/cache-math.md).

## Zero-Touch Modes & Limits

- **MCP Proxy:** `unbloat proxy -- <server-cmd>` auto-folds bulky downstream `tools/call` responses (>400 tok).
- **HTTP API Proxy:** `unbloat api-proxy --upstream https://api.anthropic.com --mode cache-safe` rewrites historical `messages[]` once cache cools (or immediately in `aggressive` mode).
- **Hooks & Audit:** `unbloat hook snippet --client claude-code`; `unbloat audit` (offline transcript bloat report; reads Claude Code, Antigravity, Codex CLI rollouts and Hermes state.db, auto-detected).
- **Hard limits:** `fold` max 8 MiB; `unfold` max 500 lines (4,000 chars/line unless `char_start`/`char_end` passed); `search` rejects a nested quantifier like `(a+)+` and enforces a 2s budget on the scan; prune with `unbloat_prune`.
- **Reporting:** Quote savings only from `unbloat_stats` (state tokenizer; non-OpenAI counts are estimates).

## 0.9.0 Behaviour Notes (do not re-learn these the hard way)

- **Hooks never wrap shell syntax.** A command containing `|`, `>`, `<`, `&`, `;`, backticks or `$(` is left untouched, because `unbloat run -- git diff > fix.patch` would write the digest into your patch file. Already-folded output (`[exit=N]` + digest) is skipped.
- **`unbloat run` keeps argv intact** and resolves Windows `.cmd`/`.bat` shims itself; if folding fails on an oversized output you get the last 200 lines verbatim and the command's own exit code.
- **Digest line numbers match the vault.** Both split on `\n` only, so `[L...]` anchors stay correct on CR progress bars, PDF form feeds and U+2028.
- **`testreport` needs a real verdict** (pytest / go test / jest / cargo). Two stray `FAILED` words in a log are a `log`, not a green test run.
- **`api-proxy` matches the path, not the raw request target**, so `/v1/messages?beta=true` still folds; session keys ignore `cache_control`; chunked bodies, SSE streaming and `/v1` duplication are handled.
- **`unbloat_checkpoint` warmth comes from `last_api_call_at`** (recorded by the proxy and hooks). If no API activity has been recorded it says so instead of pretending the cache is cold.
- **`unbloat audit` counts request boundaries as turns** and keeps full `tool_use_id`s; replay numbers are no longer doubled by assistant lines.
- **Vault writes are locked and redacted** when `--redact`/`UNBLOAT_REDACT_SECRETS=1` is on, `.unbloat/.gitignore` is created automatically, and the vault auto-prunes past **50 MiB** (`UNBLOAT_MAX_VAULT_BYTES`, `0` disables).
