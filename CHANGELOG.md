# Changelog

## 0.9.0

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

## 0.8.0

*(Addressing findings from an independent third-party audit on 11 real-world stdlib/git/dmesg/pytest/CSV/minified-JSON files)*

- **Minified JSON & Single-Line Folding Fix:** Removed the `n_lines <= 12` bypass that previously let massive minified JSON (53k+ tokens on 1 line) or 200KB single-line blobs pass through unfolded. Valid minified JSON (`<=3` lines) is now auto-pretty-indexed for structural digests, `unfold`, and `search`, while `unbloat restore` still recovers the exact SHA-256-identical minified bytes.
- **Ultra-Long Line Protection (`char_start`/`char_end`):** `unbloat unfold` caps single lines at 4,000 chars by default and supports `--chars START-END` (MCP: `char_start`, `char_end`) for safe paging on huge non-JSON single-line blobs; `unbloat search` windows around the match on long lines instead of dumping the full line.
- **Kernel `dmesg` & Syslog Parser:** Added `[  0.000000]` kernel and syslog detection with subsystem/facility line-span indexing in `_digest_log`.
- **Optional Secret Redaction (`--redact`):** Pass `--redact` (CLI), `redact_secrets=true` (MCP), or `UNBLOAT_REDACT_SECRETS=1` to mask common API keys / private keys (`sk-ant-...`, `sk-...`, `ghp_...`, `pypi-...`, `AKIA...`, `xox...`, PEM keys, `Bearer ...`) before writing to `.unbloat/slots/`.
- **~50% Lower Fixed Overhead:** Slimmed MCP tool schemas (`1,858 -> 1,218 tok`) and `SKILL.md` (`2,714 -> 1,089 tok`) to improve net cached-session savings on shorter conversations.
- **Honest Benchmark Hygiene:** Replaced Study 1's hardcoded `cache_blind_compaction` evidence check with actual end-of-session line-survival verification (and verified `vault.unfold` retrieval for Unbloat).

## 0.7.0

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
  6/10, 3/10, 1/10 for the lossy arms). See the comparison table in the README.

## 0.6.0

- **Cache-Safe HTTP/API Reverse Proxy (`unbloat api-proxy`):** Sits between *any* agent/client and upstream OpenAI or Anthropic APIs (`/v1/messages`, `/v1/chat/completions`), streaming SSE responses verbatim and never logging API keys. In `cache-safe` mode (default), it only folds brand-new trailing tool results while the 5-minute prompt cache is hot, and rewrites older bulky tool results across the entire `messages[]` array automatically once the cache cools (or immediately in `aggressive` mode; `observe` mode audits without mutating).
- **Byte-Exact UTF-8 Storage & `unbloat restore`:** Splits strictly on `\n` (never on exotic Unicode separators like `U+2028`/`U+0085`), preserving CRLF (`\r\n`) and trailing newlines. Run `unbloat restore <slot_id> [-o file]` to recover the exact SHA-256-identical original text.
- **Provider-Calibrated Tokenizer:** `count_tokens(text, provider=...)` supports optional empirical multipliers for Anthropic/Claude, Gemini, OpenAI, DeepSeek, GLM, Qwen, and Kimi relative to `o200k_base`.
- **Native Coding Agent Benchmark Arm (Study 3):** Added a fair `native_auto_truncate` arm (head-25/tail-15 inline + lossless temp file on disk + `read_file` recall) to prove Unbloat's advantage *on top of* modern agents (**−78.7% tokens, 4.1× lower cached cost**).

## 0.5.0

- **Transparent MCP Folding Proxy (`unbloat proxy -- <cmd>`):** Sits in front of *any* stdio MCP server (GitHub, Sentry, Postgres, Playwright, Jira, Slack, Notion). Any `tools/call` text response over `--threshold` (default 400 tokens) is folded losslessly before it enters context, while `unbloat_unfold`, `unbloat_search`, and `unbloat_stats` are injected inline. Works across every MCP host without modifying the host or server.
- **True Zero-Ingress MCP Tools:** `unbloat_fold` and `unbloat_board(set)` now accept `path` to read files directly from disk (so raw payloads never bloat tool-call arguments in chat history), plus `unbloat_board(action="patch")` for targeted edits.
- **Single-Shot Latency Elimination:** Pass `focus="<regex>"` to `unbloat_fold` / `unbloat fold --focus` to inline matching verbatim snippets in the **same** round-trip, and pass `ranges=[[10,25],[180,210]]` to `unbloat_unfold` (or `unbloat unfold <id> 10-25,180-210`) to pull multiple non-contiguous spans in one call.
- **Zero-Touch Agent Hooks (`unbloat hook`):** `PreToolUse` automatically wraps bulky non-interactive test/build/diff Bash commands (`pytest`, `npm test`, `cargo test`, `git diff`, etc.) with `unbloat run --`; `PostToolUse` folds bulky `mcp__*` outputs via `updatedMCPToolOutput`.
- **Offline Session Bloat Auditor (`unbloat audit`):** Scans local Claude Code or generic JSONL transcripts offline (never prints raw content) and shows exact cumulative replay, top "bloat bombs" (`tokens × remaining_turns`), hot-cache thrash events, and conservative estimated savings.
