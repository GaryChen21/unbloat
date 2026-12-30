# Security Policy and Trust Model

This document describes Unbloat's runtime boundaries, data handling rules, denial-of-service
protections, and local verification commands as of version `0.9.23`.

## 1. Security and Privacy Model

- **Zero external runtime dependencies.** Unbloat runs entirely on the Python 3.10+ standard
  library (`dependencies = []` in `pyproject.toml`). Optional `tiktoken` (`unbloat[exact]`) is used
  solely for local BPE token counting when installed.
- **Zero telemetry and zero outbound network calls.** The folding engine, vault, CLI, MCP server,
  stdio MCP proxy, hooks, onboarding commands, and session auditor open zero outbound network
  connections. The only component that makes network requests is `unbloat api-proxy`, which runs
  only when explicitly started by the user to forward requests to their configured `--upstream` URL.
- **Zero install hooks.** Neither `pyproject.toml` nor `package.json` defines `postinstall` or
  build-time execution hooks, and `bin/unbloat.mjs` skips symbolic links when copying skill files.
- **100% local storage.** All folded slots, living whiteboards, exploratory branches, and token
  ledgers live on the local filesystem under `.unbloat/` (or the OS user cache directory when the
  working directory is read-only or inside an OS/IDE installation path).

## 2. Data and Secret Handling

- **Byte-exact UTF-8 local vault.** When secret redaction is off (`redact_secrets=False`), payloads
  are stored verbatim on disk so `unbloat restore <slot_id>` reconstructs every original UTF-8 byte
  (including CRLF endings, trailing newlines, and minified JSON). On POSIX systems, the vault root
  is created with `0700` permissions and vault files are written with `0600` permissions.
- **Pre-digest secret redaction.** When redaction is enabled (`--redact`, `redact_secrets = true`
  in `.unbloat.toml`, `preset = "security"`, or `UNBLOAT_REDACT_SECRETS=1`), secrets (API keys,
  bearer tokens, private keys, connection credentials) are masked before structural digest
  generation, before `preserve_patterns` scanning, and before writing slot, board, or branch data to
  disk.
- **Redacted offline session audits.** `unbloat audit` reads local agent transcripts read-only
  (SQLite databases are opened with `?mode=ro`), never prints message bodies or tool payloads, and
  passes tool labels, model names, and session identifiers through secret redaction and control-char
  stripping so credentials or ANSI escape sequences in transcripts are never echoed.
- **Credential directory protection.** MCP file readers (`unbloat_fold`, `unbloat_board`),
  `.unbloat.toml` loading, `unbloat setup`, and `unbloat audit` resolve real paths (including
  POSIX symlinks and Windows junctions/local UNC shares) and block access to `~/.ssh`, `~/.aws`,
  and `~/.gnupg` by default. MCP file access can be further restricted to explicit directories via
  `UNBLOAT_ALLOWED_ROOTS`.

## 3. Safe-by-Default Onboarding

- **`unbloat doctor` is 100% read-only.** It inspects runtime state, vault permissions,
  `.unbloat.toml` validity, and detected AI client configurations without creating or modifying any
  file or directory.
- **`unbloat setup` defaults to dry-run preview.** Without `--apply`, `unbloat setup` prints the
  target path and configuration snippet without touching the disk. With `--apply`, it refuses to
  overwrite symlinked configuration files or malformed JSON/TOML files, creates a timestamped
  `<file>.unbloat.bak.<timestamp>` backup when updating an existing file, preserves all existing
  keys/servers/sections, and writes atomically via a same-directory temporary file and `os.replace`.

## 4. Denial-of-Service and Parser Hardening

- **Bounded payload and config sizes.**
  - Vault fold payload ceiling: `8 MiB` (`MAX_FOLD_BYTES`).
  - Project `.unbloat.toml` ceiling: `64 KiB` (`MAX_CONFIG_BYTES`), checked via `stat` before reading
    into memory, with numeric bounds on `min_fold_tokens`, `budget_tokens`, and `max_vault_bytes`.
  - Hook stdin ceiling: `16 MiB` (`MAX_HOOK_STDIN_BYTES`); live `pre-tool` and `post-tool` hooks
    always fail open (exit `0`) so oversized outputs or malformed project configs never block an
    active coding session.
  - Stdio MCP proxy frame ceiling: `64 MiB` with strict UTF-8 decoding and non-boolean JSON-RPC IDs.
  - HTTP `api-proxy`: bounded request/response bodies, streaming gzip decompression cap (`413` on
    oversized streams), strict request-target validation against SSRF/path traversal (`400`), and
    no redirect following.
  - Offline auditor: bounded per-file (`128 MiB`), per-line (`8 Mi` chars), and SQLite (`256 MiB`)
    reads, skipping symlinked directories during recursive discovery.
- **Anti-ReDoS and `O(n)` structural parsing.**
  - User search queries and `preserve_patterns` are parsed with `re._parser` / `sre_parse` to reject
    nested quantifiers (such as `(a+)+` or `(a|aa)+`) before compilation.
  - Structural code, log, stack-trace, diff, test-report, and CSV/TSV scanners slice per-line probes
    to bounded prefixes for linear `O(n)` worst-case runtime on minified multi-megabyte lines.
  - Unbounded-repeat `preserve_patterns` (`.*`, `.+`) cap per-line scan width to `8,192` chars while
    fixed-width patterns scan up to `64 KiB`, under a `2.0s` wall-clock search budget (with
    subprocess worker isolation for high-degree search patterns).
- **Symlink boundary checks.** Auto-discovered `.unbloat.toml` files that resolve outside the
  project/repository root are rejected with `InvalidConfigError`.

## 5. Local Verification

Every claim and safety invariant in this repository can be verified locally offline with zero API
keys:

```bash
python -W error::ResourceWarning -m unittest discover -s tests -v
python benchmarks/study7_ingress_headtohead.py
```

## 6. Reporting a Vulnerability

Please do not report security vulnerabilities in public GitHub issues. Report them privately
through [GitHub Security Advisories](https://github.com/GaryChen21/unbloat/security/advisories/new)
with the affected version, environment details, and a minimal reproduction. We aim to acknowledge
reports within 72 hours and ship a tested fix promptly.
