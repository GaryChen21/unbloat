# Changelog

## 0.9.27

- **Shareable Terminal Card for `unbloat audit` (`audit.py`, `cli.py`).**
  - Added `format_audit_card()` (76-column aligned layout with `--card` / `--no-card` and `--no-color`, auto-enabled on interactive TTYs, with pure-ASCII fallback on non-UTF-8 pipes and zero breakage to classic `format_audit_report()` or `--json`).
  - Displays proportional visual bars for **Raw Replay vs With Unbloat**, highlights the **#1 Top Bloat Bomb** with parser-measured fold savings (`folded_tokens` and `saved_replay_tokens` added to `top_bloat_bombs`), and reports clearly labeled offline reference API cost bounds (`Uncached` vs `Cached`) plus live vault savings when present.
- **Streamlined `README.md` opening for zero choice overload.**
  - Leads with a concrete replay hook (`14k tok x 166 turns = 2.35M input tokens`), a 5-second zero-install audit (`uvx unbloat audit --card` / `pipx run unbloat audit --card`), and 1 primary setup command (`pip install unbloat && unbloat setup --client claude-code --apply`), tucking the 10-route install matrix and extra proxy/hook/client snippets inside a collapsible `<details>` block while keeping Studies 1 to 7 intact.

## 0.9.26

- **Per-record minified JSONL and concatenated JSON stream expansion (`parser.py`, `vault.py`).**
  - Added `pretty_json_records_verbatim()` to expand 2-line minified JSONL, concatenated JSON streams, and multi-line JSONL files containing ultra-long minified lines (`>= 1,000` chars) into clean line-indexed blocks before digesting, searching, and unfolding.
  - Preserves exact numeric literals (`19.90`, `1E5`) and repeated keys, leaves mixed non-JSON logs untouched, and keeps `restore()` 100% byte-identical via `raw_content`.
- **Pi Coding Agent package manifest (`package.json`) and Study 8 live multi-turn Claude Sonnet prompt-cache benchmark.**
  - Added `"pi": { "skills": ["./skills"] }` for `pi install git:github.com/GaryChen21/unbloat`.
  - Added `benchmarks/study8_live_claude_cache.py` and raw results (`benchmarks/results/study8_live_claude_cache.json`) with offline `--rescore` verification.

## 0.9.25

- **Official MCP Registry support (`server.json`).**
  - Added validated `server.json` manifest (`io.github.GaryChen21/unbloat`), PyPI ownership marker in `README.md`, and automated GitHub OIDC publishing to `registry.modelcontextprotocol.io` in `.github/workflows/publish-pypi.yml`.

## 0.9.24

- **MCP tool schema and annotations upgrade (`mcp_server.py`).**
  - Upgraded all 9 MCP tool descriptions, parameter schemas (`description`, `minimum`, `maximum`), and full MCP `annotations` (`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) for clearer tool routing and Glama TDQS Grade A compliance.
- **Security automation, citation metadata, and CI hygiene.**
  - Added `.github/dependabot.yml` (weekly `pip` and `github-actions` updates) and `.github/workflows/codeql.yml` (Python CodeQL scanning).
  - Added `CITATION.cff` for standard repository citation and Zenodo DOI archival.
  - Added `paths-ignore` for doc/asset-only edits in `.github/workflows/ci.yml`.

## 0.9.23

- **Structural parser upgrades (`parser.py`).**
  - Unified diff / Git patch digest (`_digest_diff`) now surfaces per-file `[Lstart-Lend]` spans with `+added / -removed` counts on multi-file patches and extracts added/removed symbol definitions (`Changed Definitions:`) with `[L...]` anchors while keeping unchanged context lines folded and 1-hunk `diff -u` patches detected.
  - Test runner report digest (`_digest_testreport`) expands `O(n)` bounded detection and failure-first extraction across `pytest`, Python `unittest`, `jest`/`vitest`, `cargo test`, and `go test` (surfacing error/skipped counts, failing test names, and panic/expect/assertion lines with `[L...]` anchors while folding repetitive passing lines).
  - Rust and Go structural code outlines add bounded `O(1)` (`line[:512]`) detection for nested-generic `impl<...>`, `macro_rules!`, `pub const` / `pub static`, and grouped Go `type ( Name struct/interface )` blocks.
  - CSV / TSV structural digest (`_digest_csv` / `_detect_table_kind`) adds quote-aware column counting (supporting 2-column tables and quoted commas), head/tail sample rows with `[L...]` anchors, and linear fallback on oversized (`>64 KiB`) cells without `csv.Error` data loss.
- **Security and reliability audit across `audit.py`, `onboarding.py`, `hooks.py`, `scheduler.py`, and `bin/unbloat.mjs`.**
  - `audit.py`: caps JSONL file/line sizes and SQLite row/byte reads, skips symlinked directories and blocks credential paths (`~/.ssh`, `~/.aws`, `~/.gnupg`), guards `_as_int` / `_parse_timestamp` against `bool`/`NaN`/`Inf` (`OverflowError`), URI-quotes SQLite paths, and redacts/strips secrets and control characters from reported labels, model names, and session IDs.
  - `onboarding.py`: blocks symlink target clobbering and credential/system directory writes in `unbloat setup`, caps config/ledger reads at 4 MiB, and adds a Python 3.10 structural TOML validator so malformed Codex `config.toml` files are never overwritten.
  - `hooks.py` & `cli.py`: caps hook stdin reads at 16 MiB, validates `--runner` against shell metacharacters, guards non-dict/non-string inputs and `Inf` timeouts, and ensures live `pre-tool` / `post-tool` hooks always fail open (`exit 0`) even when a workspace contains an invalid `.unbloat.toml`.
  - `scheduler.py`: rejects `bool`, `NaN`, and `Inf` numeric inputs and invalid `ProviderPricing` instances with `UnbloatError`, clamps negative elapsed times, treats brand-new zero-activity vaults as cold, and formats sub-minute TTL pauses accurately.
  - `bin/unbloat.mjs`: skips symbolic links during skill directory copying.
- **Pre-1.0 keyword-only API lock, `SECURITY.md`, and CI hardening.**
  - Locked `FoldResult` to `@dataclass(kw_only=True)` and added keyword-only `*` separators after primary positional arguments on `UnbloatVault` core methods (`fold`, `fold_file`, `unfold`, `unfold_ranges`, `search`, `board_set`, `board_set_file`, `board_patch`, `board_get`, `prune`), enforced in `tests/test_contract.py` and documented in `STABILITY.md`.
  - Added `SECURITY.md` documenting Unbloat's zero-network/zero-telemetry model, redaction order, DoS bounds, and offline verification commands, and set `timeout-minutes: 25` in `.github/workflows/ci.yml`.

## 0.9.22

- **Python 3.10 regex backtracking fix for `preserve_patterns` (`vault.py`).**
  - Added AST helper `_has_unbounded_repeat()` (`re._parser` / `sre_parse`) and `MAX_PRESERVE_UNBOUNDED_LINE_CHARS = 8192` in `_extract_preserved_patterns()` (plus in-loop deadline checks).
  - Patterns containing unbounded repeats (`.*`, `.+`, `\w+`, `a{1,}`) cap per-line scan width safely so CPython 3.10 never triggers multi-second `O(n^2)` backtracking on 64 KiB+ single lines (fixing `macos-latest / Python 3.10` CI), while fixed/bounded patterns (`0x[0-9a-fA-F]{64}`, `0x[0-9a-fA-F]{40}`, `CVE-\d{4}-\d{4,7}`) continue scanning up to `MAX_REGEX_LINE_CHARS` (65,536 chars) verbatim.
- **Conversion-first `README.md` restructure.**
  - Reordered sections so the 30-second install/setup quickstart (`unbloat setup`, `unbloat doctor`, `unbloat init`, `unbloat mcp-proxy`), Study 7 head-to-head proof, honest trade-offs, 4 Folds architecture, and CLI/MCP/preset reference appear above the full multi-study benchmark tables while keeping 100% of verified benchmark data and figures intact.
  - Added the GitHub Actions CI status badge, clarified UTF-8 byte losslessness and folding-engine model independence, and replaced the duplicated release wall with a concise summary linking to `CHANGELOG.md`.

## 0.9.21

- **Zero-friction onboarding (`onboarding.py`, `cli.py`).**
  - Added `unbloat doctor [--json]`, a 100% read-only diagnostic check for runtime/tokenizer status, vault writability/ledger telemetry, `.unbloat.toml` validity, and MCP setup status across Claude Code (including hooks), Cursor, Windsurf, Codex, Antigravity, OpenCode, and Claude Desktop.
  - Added `unbloat setup --client <name> [--apply] [--uninstall] [--command python|unbloat] [--config-path PATH]` (dry-run preview by default; with `--apply`, creates timestamped `.unbloat.bak.<ts>` backups, preserves all existing JSON/TOML settings and servers, and writes atomically).
- **Adversarial hardening on v0.9.20 (`config.py`, `parser.py`, `vault.py`, `mcp_server.py`).**
  - `.unbloat.toml` enforces a 64 KiB file size ceiling before reading into RAM, blocks symlinks escaping the project/repo boundary or pointing into sensitive credential directories (`~/.ssh`, `~/.aws`, `~/.gnupg`), and enforces safe numeric ranges (`min_fold_tokens` in `50..50_000`, `budget_tokens` in `100..50_000`, `max_vault_bytes` in `0..1 GiB`).
  - Hardened `parse_toml_fallback()` (Python 3.10 stdlib parser) for full `tomllib` parity on `#` inside quoted strings, literal single-quoted strings, Unicode surrogate/control-character rejection, trailing commas in multi-line arrays, CRLF, UTF-8 BOM, and exact per-element error line numbers.
  - Bounded per-line regex probes in `_is_code_definition` and `_extract_log_stack_traces`, tightened JS/Go error headline prefixes, aligned `_looks_like_jsonl` with `\n`-exact `_split_lines`, and capped total JSONL parse bytes and nested anomaly message signatures for linear `O(n)` runtime on 100 KB+ minified lines.
  - Hardened `vault.unfold`, `vault.unfold_ranges`, `vault.search`, and `UnbloatMCPServer` integer parameter parsing to reject boolean values (`True`/`False`) and non-positive limits.
- **Multi-OS and multi-Python CI (`.github/workflows/ci.yml`).**
  - Added automated GitHub Actions matrix across Linux (Python 3.10, 3.11, 3.12, 3.13), Windows (3.10, 3.12), and macOS (3.10, 3.12) running strict `ResourceWarning` unit tests, Study 7 ingress regression gate (`10/10` answered, `<= 3,837` tokens), and release hygiene checks.

## 0.9.20

Pre-1.0 Release Candidate: zero-dependency project configuration, JSONL/stack-trace/TS structural digests, typed error hierarchy, `schema_version: 1` vault metadata, and formal public contract tests.

- **Zero-dependency `.unbloat.toml` configuration and domain presets (`config.py`, `cli.py`).**
  - Auto-discovers `.unbloat.toml` (or `unbloat.toml`) upward to the repository root (overridable via `--config` or `UNBLOAT_CONFIG`), using `tomllib` on Python 3.11+ and a pure-stdlib TOML subset parser on Python 3.10.
  - Supports built-in presets `default`, `web3` (`onchain`), `k8s`, and `security`, merged and deduplicated with user `preserve_fields` and `preserve_patterns` under full ReDoS and input caps.
  - Added `unbloat init [--preset default|web3|k8s|security] [--force]` to scaffold a commented `.unbloat.toml`.
- **Structural parser upgrades (`parser.py`).**
  - Dedicated JSONL / NDJSON digest (`_digest_jsonl`) reporting record counts, schema/top-key distribution, timestamp spans, `[L...]` anomaly/error anchors (`level=error/warn`, `status >= 400`, non-null `error`), and sample head/tail records.
  - Structured stack trace extractor in `_digest_log` surfacing crash headlines and the most relevant application frame with `[L...]` anchors across Python, JavaScript/TypeScript (Node/V8), Go, Rust, and JVM logs.
  - Expanded TypeScript/JavaScript symbol outlining in `_digest_generic_code` for typed/generic arrow functions (`export const fn: T = async <G>(...) =>`), `export default function/class`, `interface`, `type`, `enum`, and `const enum`.
- **Public contract, typed errors, `schema_version: 1`, and CLI/MCP parity (`errors.py`, `vault.py`, `mcp_server.py`, `cli.py`).**
  - Added `UnbloatError`, `SlotNotFoundError`, `BoardNotFoundError`, `BranchNotFoundError` (inheriting both `UnbloatError`/`ValueError` and `KeyError`), `InvalidPatternError`, `ContentTooLargeError`, and `InvalidConfigError`.
  - Stamped `"schema_version": 1` on newly written `ledger.json`, slot, board, and branch JSON files while preserving 100% lossless reads on legacy `0.9.x` vaults.
  - Added `clock=` injection on `UnbloatVault` (deprecating per-call `timestamp=`).
  - Added `--redact` / `--no-redact` (`BooleanOptionalAction`), `--focus-max-lines`, `run --budget` / `--focus-context` / `--focus-max-lines`, primary `unbloat mcp-proxy` subcommand (with `proxy` alias), MCP `unbloat_unfold` `max_lines` + mixed-mode validation, MCP `unbloat_search` `max_matches`, and MCP/CLI `budget` `provider`.
- **Stability policy and contract tests (`STABILITY.md`, `tests/test_contract.py`).**
  - Published `STABILITY.md` defining **Stable**, **Experimental**, and **Internal** surfaces ahead of `1.0.0`, backed by `tests/test_contract.py` (schema/CLI/export locks, legacy `0.9.x` vault compatibility, and seeded property tests).

## 0.9.11

- **CLI hardening (`cli.py`).**
  - `_run_captured()` now closes `proc.stdout` and `proc.stderr` in `finally` only when their reader threads have exited (and joins readers briefly on `BaseException`), preventing a `BufferedReader` close deadlock if a grandchild keeps a pipe open.
  - `unbloat run` pre-validates `--preserve-field` and `--preserve-pattern` before spawning the subprocess and exits with code `2` on invalid input.
- **`preserve_fields` and `preserve_patterns` hardening (`parser.py`, `vault.py`, `mcp_server.py`).**
  - `_extract_preserved_patterns()` caps every scanned line to `MAX_REGEX_LINE_CHARS` regardless of regex degree and runs on post-redaction `digest_text` lines so `--redact` + `--preserve-pattern` cannot leak secrets.
  - `budget_tokens` now trims `Preserved Fields:` and `Preserved Values:` blocks (`max_items` / `max_value_chars`) before shrinking the structural outline.
  - Added caller input caps (max 32 fields/patterns, max 128-char field names), `MAX_SEARCH_SECONDS` time budget on `extract_preserved_fields()`, escaped-quote support in `kv_re`, and per-line JSON parsing for JSONL payloads.
  - MCP `unbloat_fold` accepts a single string for `preserve_fields` / `preserve_patterns` and raises `ValueError` for invalid non-string/non-list types.
- **API proxy hardening (`api_proxy.py`).**
  - `_relay_response()` bounds upstream reads to `MAX_PROXY_BODY_BYTES + 1` and returns `502` if exceeded.
  - `_read_request_body()` rejects malformed `Content-Length` with `400 Bad Request` and closes the keep-alive connection.
  - Strips dynamic hop-by-hop headers nominated in `Connection` (RFC 9110) on both requests and responses.
  - `APIProxyState` tracks active session waiters (`hold_session_lock`) so pruning and eviction never race a waiting thread.
- **MCP proxy hardening (`proxy.py`).**
  - `read_jsonrpc_message()` enforces `0 <= Content-Length <= 64 MiB`.
  - `MCPFoldingProxy.serve()` terminates the full process tree on Windows (`taskkill /T /F`) so `cmd /c` grandchildren are not orphaned.
  - Rejects `bool` JSON-RPC IDs (`True`/`False` no longer collide with `1`/`0`) and decodes frames with strict UTF-8.

## 0.9.10

- **Opt-in `preserve_fields` and `preserve_patterns` for verbatim value preservation.**
  - `preserve_fields` (JSON top-level/nested keys and log `key=value` / `key: value` pairs) extracts requested values verbatim without line-width truncation, complete with `[L...]` line anchors, under a deduplicated `Preserved Fields:` digest section.
  - `preserve_patterns` extracts verbatim regex matches (for example 66-char tx hashes or 42-char addresses even inside ultra-long log lines) with `[L...]` line anchors under `Preserved Values:`, protected by Unbloat's AST ReDoS validator and search time budget.
  - Wired across `UnbloatVault.fold()` / `fold_file()`, `build_structural_digest()`, MCP `unbloat_fold`, and CLI `unbloat fold` / `unbloat run` (`--preserve-field`, `--preserve-pattern`). Both default to `None` with zero change to default output.
- **CLI pipe cleanup.** `_run_captured()` now explicitly closes `proc.stdout` and `proc.stderr` in a `finally` block so timed-out commands never emit `ResourceWarning: unclosed file`.
- **Bug sweep (PR #1).** Regression tests are in `tests/test_bug_sweep.py`.

- **Vault**
  - `search` and `fold(focus=...)` no longer crash on a line above 64 KiB (`UnboundLocalError`), and `$` matches at the end of a CRLF line.
  - The 2 s search budget also stops a regex that is stuck inside one long line. Costly patterns run in a separate process that can be killed; matches found before the deadline are still returned.
  - Folding a large output again under the same label no longer takes quadratic time. The delta digest also says how many changed spans it left out.
  - Board and branch names keep their non-ASCII letters. Names such as `迁移计划` and `回滚计划` used to share one file and overwrite each other. Content saved under such a name by an older version is still in the board `default` or the branch `exp`.
  - Board deltas count and show lines that start with `--` or `++`, and `board patch` matches a multi-line snippet on a CRLF board.
  - Re-indented minified JSON keeps numbers (`19.90`, `1E5`) and repeated keys as written.
  - Lone surrogates no longer break `fold`, boards, or the ledger. The handoff capsule lists the newest slots and says how many it left out.
- **Redaction** covers bearer tokens in quoted and escaped JSON headers, the full token character set, slot labels, board notes, branch goals, and the partial output `unbloat run` prints on a timeout.
- **Digests**
  - A pytest collection error is no longer reported as a pass.
  - Lower-case and structured severities (`level=error`, `"level":"error"`, `error[E0382]`, `error TS2304`) get line anchors.
  - JSON outlier anchors point into the array they describe.
  - Rust `pub` items, Go methods, and Java/C#/Kotlin members appear in the outline.
- **MCP server** answers JSON-RPC batches and returns an error for frames that are not objects instead of exiting. The credential-directory guard also covers `\\?\`, `\\.\`, `\\localhost\C$`, volume GUID, and other-case spellings of the same path.
- **MCP proxy**
  - Stray JSON on the server's stdout (`8080`, `null`), batches, and lone surrogates no longer end the bridge or skip folding.
  - If the server exits, open requests get an error reply and the proxy exits. It used to hang.
  - A server request that reuses a client id no longer cancels folding, and paginated `tools/list` replies add the unbloat tools once.
- **API proxy** returns `502` when the upstream fails on a reused connection. It used to close the socket without a reply.
- **CLI**
  - `fold` from stdin, `run`, and `board set` keep carriage returns.
  - `run --timeout` stops the whole process tree and returns on time.
  - File-system errors print one line instead of a traceback.
- **Hooks** leave `tsc -w`, `--watchAll`, `docker logs -ft`, `--trace`, and background commands unwrapped, and pass on an agent timeout above 300 s.
- **Audit** counts one turn per API request. Parallel tool calls were counted several times and Codex tool loops once, so earlier `unbloat audit` figures can differ. Text that only mentions a compaction marker is no longer treated as a compaction.
- **Tokenizer fallback** (without `tiktoken`) no longer counts upper-case words letter by letter.
- **npm launcher** skips Python installs that do not run or are older than 3.10, prefers the newest version numerically, and exits non-zero when Python cannot start.
- **Benchmarks**: `run_all.py` also runs Study 3, as the README says.

## 0.9.9

- **OpenAI Responses API (`/v1/responses`) support in `api-proxy`.** Intercepts `/responses` alongside `/messages` and `/chat/completions`, folds bulky `function_call_output` items inside `input` while preserving `type`, `call_id`, and sticky prompt-cache digests, and anchors `derive_session_key()` on `instructions` plus the first user item.
- **Stricter SSRF and path-traversal validation in `api-proxy`.** Rejects backslashes (`\`), `@` authority confusion in paths, control characters, and raw or percent-encoded `..` traversal segments (`%2e%2e`, `%252e%252e`) with `400 Bad Request`.
- **Compaction marker fallback in `unbloat audit`.** Detects explicit compaction records (`summary`, `compact_boundary`) and `<CONTEXT_SUMMARY>` tags so transcripts without per-turn `reported_prefix` (such as Hermes and generic JSONL) also bound `remaining_turns` at compaction boundaries.
- **Symlink escape and Windows junction guards.** `_validate_mcp_file_path()` resolves symlinks via `os.path.realpath` and blocks credential directory escapes (`~/.ssh`, `~/.aws`, `~/.gnupg`) even under broad parent `UNBLOAT_ALLOWED_ROOTS`; `_is_system_or_install_dir()` checks both logical and resolved paths so Windows junctions pointing into system/IDE directories fall back safely.
- **Multi-process vault init race fix and stress test.** Guards initial `ledger.json` creation inside `_ensure_dirs()` with double-checked `_write_lock()` so concurrent cold-start workers cannot overwrite each other's first fold, and adds a real 4-worker parallel `fold` + `unfold` + `prune` integration test verifying zero `ledger.json` corruption and zero deadlocks across Windows and POSIX.

## 0.9.8

- **Security hardening across `api-proxy`, `vault`, and MCP.**
  - `api-proxy` rejects non-root request targets (`400`) to prevent SSRF and API key exfiltration, stream-caps `gzip` decompression (`413`) to block gzip bombs, verifies chunked request framing against premature EOF, and never evicts a session whose per-session lock is currently held.
  - `vault` upgrades regex ReDoS defense to a `re._parser` / `sre_parse` AST check for nested quantifiers with a 64 KiB per-line literal search fallback, adds `resolve_vault_dir()` with safe fallback away from system or IDE install directories, retries atomic file replaces on Windows `PermissionError`, and locks slot writes and `prune()` scans.
  - MCP `unbloat_fold(path=...)` adds `UNBLOAT_ALLOWED_ROOTS` allowlisting and blocks `~/.ssh`, `~/.aws`, and `~/.gnupg` by default.
- **Audit and vault accounting honesty.**
  - `unbloat audit` folds only `tool_result:*` items, deduplicates repeated Claude Code `message.id` usage entries, detects compaction prefix resets so pre-compaction items are not counted past compaction, and labels savings explicitly as a pre-recall upper bound.
  - `vault` fixes `fold`, `board`, and `branch` ledger accounting honesty.
- **CLI, hooks, and MCP proxy resilience.** `hooks` and `cli` skip wrapping streaming or watch flags, `unbloat run` adds `--timeout`, and `MCPFoldingProxy` caps pending in-flight requests.

## 0.9.7

- **`unbloat audit` accuracy and live vault stats.**
  - Skips already-folded `[UNBLOAT:` digests so sessions already using Unbloat are not double-counted as foldable bloat.
  - Auto-discovers flat Antigravity `.system_generated/logs/transcript.jsonl` files in addition to `chunks/transcript/` directories.
  - Reads Hermes `sessions.input_tokens`, `cache_read_tokens`, and `cache_write_tokens` conservatively at the session level (once per session, no per-turn multiplication).
  - Appends a compact `Live Unbloat Vault Stats (actual):` block below `unbloat audit` output whenever `.unbloat/ledger.json` exists and has recorded activity.
- **Deeply-nested JSON tree digests.** `_digest_json` adds an iterative, line-anchored `Tree Outline` with sibling collapsing for deeply-nested node trees (such as Figma MCP payloads), caps recursion depth in `_describe_json_value`, and widens `_find_json_key_lines` indentation matching up to 24 spaces.
- **Multi-session `api-proxy` hardening.** Adds per-session locking, TTL-based cleanup of idle sessions, strict LRU eviction on `_sticky_digests` (`max_sessions=128`), OpenAI `system`/`developer` message isolation in `derive_session_key()`, chunked body byte ceilings, and negative `Content-Length` rejection.
- **Docs.** Added concise MCP setup instructions for OpenCode, Kilo Code, and Kiro in `README.md`.

## 0.9.6

- **Real Unbloat parser measurement in `unbloat audit`.** Replaced the fixed 80% savings heuristic with `_measure_real_fold_tokens()`, running the actual structural digest parser in memory (no disk writes) on each eligible payload and counting real token reductions.

## 0.9.5

- **Token-first `unbloat audit` output.** Default audit reports lead with raw replay tokens, folded replay tokens, and saved percentage without printing dollar estimates unless `--provider` is explicitly specified.

## 0.9.4

- **Auto-detected model and pricing in `unbloat audit`.** Extracts model names across Claude Code, Antigravity, Codex CLI, and Hermes transcripts (`--provider auto` by default) to infer provider pricing presets and cache TTLs automatically.

## 0.9.3

- **Antigravity `transcript_full` mirrors are skipped for real.** The filter compared the bare
  string against `Path.parts`, which holds the filename (`transcript_full.jsonl`), so pointing
  `unbloat audit` at an Antigravity root read every conversation twice (7 conversations became
  14 sessions, 108M replay became 218M). Discovery was already unaffected because it adds the
  chunk directories directly.

## 0.9.2

- **`unbloat audit` reads four agents, not one.** Format is auto-detected per record: Claude Code
  JSONL, Google Antigravity step transcripts (`PLANNER_RESPONSE` / `GENERIC`, with the provider's
  own `input_tokens` and `cache_read_tokens` per model step as the prefix baseline), Codex CLI
  rollout JSONL (`response_item` + `token_count` events), and Hermes `state.db` (SQLite `messages`
  table). Generic `{role, content}` JSONL still works. `unbloat audit` with no arguments
  discovers all of them; a directory argument groups multi-file sessions (Antigravity chunk files)
  and skips `transcript_full` mirrors so sessions are never double counted.
- **Turn counting follows the agent's request boundary.** Antigravity closes a turn per model step;
  user-message formats still close one per new user input. Unrecognized records are skipped
  instead of being counted as empty turns.

## 0.9.1

*(23 findings from a third independent audit; every one has a regression test in
`tests/test_unbloat.py::TestUnbloatV091AuditFixes`)*

- **`fold_file` / `board_set_file` are byte-exact again.** `_read_bounded_file` used text mode,
  which translated CRLF and lone CR to LF before the vault ever saw the bytes, so
  `unbloat restore` returned a file the user never had. It now reads bytes and decodes.
  `parser` also falls back to a generic outline when `ast` counts more lines than the vault
  does, instead of crashing with `IndexError` on CR-only payloads.
- **The vault lock cannot be stolen any more.** A stale reclaim used to `unlink` the lock path;
  a second process could then delete the *live* holder's lock and a third process would enter
  the critical section too (POSIX only). Reclaim now renames the stale lock aside and release
  only unlinks the inode this acquisition created.
- **`search` stops hanging on catastrophic regexes.** `(a+)+`, `(.*a){20}` and friends are
  rejected with a clear message instead of blocking for minutes; the 2 s budget is checked
  every 64 lines rather than every 1024, so the documented cap actually applies.
- **`prune` no longer deletes a slot a branch still points at** (it left `list_branches()` and
  the handoff capsule advertising a slot that raised `KeyError`), and it compacts
  `labels.json`, which grew forever.
- **Branch archives are lossless and collision-safe.** The archive slot now uses 12 hex chars
  (8 collided after ~77k blobs and silently restored another branch's text), is verified
  against its SHA-256 before reuse, and keeps CRLF / U+2028 via `_split_lines_exact`.
- **A partial `ledger.json` no longer crashes every command.** Missing counters are filled from
  the defaults on load instead of raising `KeyError` in `fold` and `stats`.
- **`unbloat audit` stops double-counting.** The provider-reported prefix already contains the
  turn's own items; adding them again inflated the estimate (2006 vs 2002 on a two-turn file).
  Claude Code transcripts now carry the assistant entry's `usage` to the next turn, so the
  "trust the reported prefix" path finally fires for that format.
- **`api-proxy` correctness and safety:** the buffered body is read before the status line is
  sent (an upstream that died mid-body used to produce a doubled `HTTP/1.1 200` + `502` in one
  response), 3xx is relayed instead of followed (following it replayed `Authorization` /
  `x-api-key` to a foreign origin), gzip request bodies are decompressed before rewriting,
  `DELETE` sends the body it advertised in `Content-Length`, `Content-Length` above 64 MiB is
  refused with 413 instead of buffered into RAM, a malformed chunk size closes the connection,
  and `observe` mode no longer books fictional savings into the real counters.
- **MCP proxy:** non-string JSON-RPC ids no longer raise `TypeError` and kill the bridge;
  `structuredContent` is only dropped for tools whose `tools/list` entry declared no schema;
  a malformed downstream frame is logged instead of silently ending the reader thread.
- **MCP server answers protocol errors correctly:** non-object `params` returns `-32602` and an
  internal failure on a non-tool method returns a JSON-RPC `error` instead of a tools-shaped
  result, which made clients fail to initialise with an unrelated message.
- **PostToolUse hook passes through instead of crashing** when a payload is above the 8 MiB fold
  ceiling (it exited 1 with a traceback and emitted no JSON).
- **CLI:** stdin and stderr are reconfigured to UTF-8 (piped non-ASCII payloads were stored
  corrupted through the Windows locale codec), usage errors print one line and exit 2 instead of
  raising tracebacks, `--dir` is accepted after the subcommand, and `--chars` with
  comma-separated ranges is rejected instead of silently ignored.
- **`checkpoint`:** the cold-cache path computes a real break-even horizon (it was hardcoded to
  1 regardless of compaction overhead) and an exact break-even tie is reported as a compaction
  rather than "requires 1 turns (> 1 expected turns)".
- **`budget`:** status thresholds compare unrounded ratios, so 91.96% is no longer CRITICAL and
  79.96% is no longer HIGH.
- **Parser:** log density no longer matches `default`/`fault` through `re.IGNORECASE` (prose
  config docs became "logs"), pytest summaries containing `warnings` / `xfailed` classify as a
  test report, log hotspots dedupe on volatile numbers (`tx=NNN`) so 120 identical rollbacks
  are one hotspot instead of 21, long error samples keep their tail (`…DEFINITIVE_CAUSE=...`),
  CSV digests parse quoted fields that contain newlines as one record, and a diff saved as
  `patch.py` is still a diff.
- **Tokenizer:** the stdlib fallback counts a lone newline or tab as a token (it counted single
  whitespace as 0, so `a\nb\nc` read as 3 where o200k_base says 5), and the docstring now states
  the real error band (~±20% on logs and prose, wider on dense code) instead of claiming ±5-10%.
- **Vault telemetry:** `search` output has its own `search_tokens_spent` counter instead of being
  billed into `unfold_tokens_spent`.
- **Housekeeping:** dead code removed (`_SHELL_SYNTAX_RE`, `_read_exact`, `asdict`, `budget_met`,
  an unused `isinstance` guard and an expression-statement pop); the bundled-copy test now
  covers every module instead of a hand-kept list of seven.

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
