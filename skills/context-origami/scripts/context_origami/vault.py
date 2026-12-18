"""Lossless Content-Addressed Origami Vault, Single-Version Whiteboard, and Clean-Room Branching."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .parser import build_structural_digest
from .tokenizer import count_tokens, tokenizer_backend


@dataclass
class FoldResult:
    slot_id: str
    folded: bool
    content_type: str
    line_count: int
    raw_tokens: int
    emitted_tokens: int
    saved_tokens: int
    deduplicated: bool
    rendered: str


class OrigamiVault:
    """Persistent local store backing Context Origami's 4 lossless context primitives."""

    def __init__(self, root_dir: str | Path | None = None, min_fold_tokens: int = 140) -> None:
        env_dir = os.environ.get("ORIGAMI_DIR")
        base = Path(root_dir) if root_dir else (Path(env_dir) if env_dir else Path.cwd() / ".origami")
        self.root = base.resolve()
        self.slots_dir = self.root / "slots"
        self.boards_dir = self.root / "boards"
        self.branches_dir = self.root / "branches"
        self.ledger_path = self.root / "ledger.json"
        self.min_fold_tokens = min_fold_tokens
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        self.slots_dir.mkdir(parents=True, exist_ok=True)
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        self.branches_dir.mkdir(parents=True, exist_ok=True)
        if not self.ledger_path.exists():
            self._save_ledger(self._default_ledger())

    @staticmethod
    def _default_ledger() -> dict[str, Any]:
        now = time.time()
        return {
            "created_at": now,
            "last_turn_at": now,
            "tokenizer": tokenizer_backend(),
            "folds_count": 0,
            "unfolds_count": 0,
            "searches_count": 0,
            "raw_tokens_ingested": 0,
            "folded_tokens_emitted": 0,
            "unfold_tokens_spent": 0,
            "board_updates": 0,
            "board_tokens_avoided": 0,
            "branches_resolved": 0,
            "branch_tokens_quarantined": 0,
        }

    def _load_ledger(self) -> dict[str, Any]:
        if not self.ledger_path.exists():
            return self._default_ledger()
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except Exception:
            return self._default_ledger()

    def _save_ledger(self, ledger: dict[str, Any]) -> None:
        ledger["tokenizer"] = tokenizer_backend()
        self.ledger_path.write_text(json.dumps(ledger, indent=2), encoding="utf-8")

    def touch_turn(self, timestamp: float | None = None) -> None:
        ledger = self._load_ledger()
        ledger["last_turn_at"] = timestamp if timestamp is not None else time.time()
        self._save_ledger(ledger)

    # -------------------------------------------------------------------------
    # Fold 1: Ingress Lossless Accordion Folding (`fold`, `unfold`, `search`)
    # -------------------------------------------------------------------------

    def fold(
        self,
        content: str,
        label: str = "payload",
        max_outline_items: int = 26,
        timestamp: float | None = None,
    ) -> FoldResult:
        """Fold `content` into a lossless vault slot and return a line-indexed structural map."""
        now = timestamp if timestamp is not None else time.time()
        raw_tokens = count_tokens(content)
        lines = content.splitlines()
        n_lines = len(lines)

        # Small payloads pass through untouched so we never add overhead where none is needed.
        if raw_tokens <= self.min_fold_tokens or n_lines <= 12:
            ledger = self._load_ledger()
            ledger["last_turn_at"] = now
            self._save_ledger(ledger)
            return FoldResult(
                slot_id="inline",
                folded=False,
                content_type="inline",
                line_count=n_lines,
                raw_tokens=raw_tokens,
                emitted_tokens=raw_tokens,
                saved_tokens=0,
                deduplicated=False,
                rendered=content,
            )

        sha = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        slot_id = f"s_{sha[:8]}"
        slot_path = self.slots_dir / f"{slot_id}.json"
        dedup = slot_path.exists()

        digest = build_structural_digest(content, source_hint=label, max_outline_items=max_outline_items)

        if dedup:
            header = (
                f"[ORIGAMI:{slot_id} (cached-ref) | label={label} | type={digest.content_type} "
                f"| {n_lines} lines | {raw_tokens} raw tok]"
            )
            body = (
                f"{header}\n"
                f"Identical payload already vaulted in `{slot_id}`.\n"
                f"Recall exact lines: `origami unfold {slot_id} <start>-<end>` "
                f"or `origami search {slot_id} \"<pattern>\"`"
            )
        else:
            record = {
                "slot_id": slot_id,
                "label": label,
                "sha256": sha,
                "content_type": digest.content_type,
                "created_at": now,
                "line_count": n_lines,
                "raw_tokens": raw_tokens,
                "lines": lines,
            }
            slot_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            outline_block = "\n".join(digest.summary_lines)
            body = (
                f"[ORIGAMI:{slot_id} | label={label} | type={digest.content_type} | {n_lines} lines]\n"
                f"{outline_block}\n"
                f"Recall verbatim lines on demand: `origami unfold {slot_id} <start>-<end>` "
                f"| Search: `origami search {slot_id} \"<query>\"`"
            )

        emitted_tokens = count_tokens(body)
        # Safety check: if structural map is somehow not smaller than raw, return raw inline.
        if emitted_tokens >= raw_tokens:
            return FoldResult(
                slot_id="inline",
                folded=False,
                content_type=digest.content_type,
                line_count=n_lines,
                raw_tokens=raw_tokens,
                emitted_tokens=raw_tokens,
                saved_tokens=0,
                deduplicated=False,
                rendered=content,
            )

        saved = raw_tokens - emitted_tokens
        pct = (saved / raw_tokens) * 100.0 if raw_tokens else 0.0
        final_rendered = body.replace(
            f"| {n_lines} lines]",
            f"| {n_lines} lines | {raw_tokens} -> {emitted_tokens} tok (-{pct:.1f}%)]",
            1,
        )
        emitted_tokens = count_tokens(final_rendered)
        saved = max(0, raw_tokens - emitted_tokens)

        ledger = self._load_ledger()
        ledger["last_turn_at"] = now
        ledger["folds_count"] += 1
        ledger["raw_tokens_ingested"] += raw_tokens
        ledger["folded_tokens_emitted"] += emitted_tokens
        self._save_ledger(ledger)

        return FoldResult(
            slot_id=slot_id,
            folded=True,
            content_type=digest.content_type,
            line_count=n_lines,
            raw_tokens=raw_tokens,
            emitted_tokens=emitted_tokens,
            saved_tokens=saved,
            deduplicated=dedup,
            rendered=final_rendered,
        )

    def unfold(
        self,
        slot_id: str,
        start_line: int = 1,
        end_line: int | None = None,
        timestamp: float | None = None,
    ) -> str:
        """Retrieve exact 1-based verbatim lines from a vaulted slot."""
        slot = self._read_slot(slot_id)
        lines: list[str] = slot["lines"]
        n_lines = len(lines)

        s = max(1, start_line)
        e = min(n_lines, end_line if end_line is not None else min(n_lines, s + 79))
        if s > e:
            s = max(1, min(s, n_lines))
            e = s

        sliced = [f"L{idx}: {lines[idx - 1]}" for idx in range(s, e + 1)]
        out = (
            f"[ORIGAMI:UNFOLD {slot_id} ({slot['label']}) | L{s}-L{e} of {n_lines}]\n"
            + "\n".join(sliced)
        )

        spent = count_tokens(out)
        ledger = self._load_ledger()
        ledger["last_turn_at"] = timestamp if timestamp is not None else time.time()
        ledger["unfolds_count"] += 1
        ledger["unfold_tokens_spent"] += spent
        self._save_ledger(ledger)
        return out

    def search(
        self,
        slot_id: str,
        query: str,
        context_lines: int = 2,
        max_matches: int = 12,
        timestamp: float | None = None,
    ) -> str:
        """Search verbatim content inside a slot (regex or case-insensitive substring)."""
        slot = self._read_slot(slot_id)
        lines: list[str] = slot["lines"]
        n_lines = len(lines)

        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)

        hit_indices = [i for i, ln in enumerate(lines) if pattern.search(ln)]
        if not hit_indices:
            out = f"[ORIGAMI:SEARCH {slot_id} | query={query!r} | 0 matches across {n_lines} lines]"
        else:
            shown = hit_indices[:max_matches]
            windows: list[tuple[int, int]] = []
            for idx in shown:
                ws = max(0, idx - context_lines)
                we = min(n_lines - 1, idx + context_lines)
                if windows and ws <= windows[-1][1] + 1:
                    windows[-1] = (windows[-1][0], max(windows[-1][1], we))
                else:
                    windows.append((ws, we))

            blocks: list[str] = []
            for ws, we in windows:
                chunk = [
                    f"{'>' if pattern.search(lines[k]) else ' '}L{k + 1}: {lines[k]}"
                    for k in range(ws, we + 1)
                ]
                blocks.append("\n".join(chunk))

            more = (
                f"\n... (+{len(hit_indices) - max_matches} additional matches omitted)"
                if len(hit_indices) > max_matches
                else ""
            )
            out = (
                f"[ORIGAMI:SEARCH {slot_id} ({slot['label']}) | query={query!r} "
                f"| {len(hit_indices)} matches]\n"
                + "\n---\n".join(blocks)
                + more
            )

        spent = count_tokens(out)
        ledger = self._load_ledger()
        ledger["last_turn_at"] = timestamp if timestamp is not None else time.time()
        ledger["searches_count"] += 1
        ledger["unfold_tokens_spent"] += spent
        self._save_ledger(ledger)
        return out

    def list_slots(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for p in sorted(self.slots_dir.glob("s_*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                items.append(
                    {
                        "slot_id": data["slot_id"],
                        "label": data["label"],
                        "content_type": data["content_type"],
                        "line_count": data["line_count"],
                        "raw_tokens": data["raw_tokens"],
                    }
                )
            except Exception:
                continue
        return items

    def _read_slot(self, slot_id: str) -> dict[str, Any]:
        clean = slot_id.strip()
        if not clean.startswith("s_"):
            clean = f"s_{clean}"
        path = self.slots_dir / f"{clean}.json"
        if not path.exists():
            raise KeyError(f"Origami vault slot '{clean}' not found in {self.slots_dir}")
        return json.loads(path.read_text(encoding="utf-8"))

    # -------------------------------------------------------------------------
    # Fold 2: Single Living Whiteboard (`board_set`, `board_get`, `board_list`)
    # -------------------------------------------------------------------------

    def board_set(
        self,
        name: str,
        content: str,
        note: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Store or update a single-version living artifact so old drafts don't stack in chat."""
        now = timestamp if timestamp is not None else time.time()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower() or "default"
        path = self.boards_dir / f"{slug}.json"
        new_tokens = count_tokens(content)

        if path.exists():
            board = json.loads(path.read_text(encoding="utf-8"))
            prev_content: str = board["current_content"]
            prev_tokens: int = board["current_tokens"]
            version = int(board["version"]) + 1
            diff_lines = list(
                difflib.unified_diff(
                    prev_content.splitlines(),
                    content.splitlines(),
                    fromfile=f"v{version - 1}",
                    tofile=f"v{version}",
                    lineterm="",
                    n=1,
                )
            )
            added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
            delta_summary = f"+{added}/-{removed} lines vs v{version - 1}"
            avoided_tokens = prev_tokens  # Superseded draft no longer needs to live in linear chat
            history = board.get("history", [])
            history.append(
                {
                    "version": version - 1,
                    "tokens": prev_tokens,
                    "note": board.get("note", ""),
                    "archived_at": now,
                }
            )
        else:
            version = 1
            delta_summary = "initial revision"
            avoided_tokens = 0
            history = []

        record = {
            "name": slug,
            "version": version,
            "updated_at": now,
            "note": note,
            "current_tokens": new_tokens,
            "line_count": len(content.splitlines()),
            "delta_summary": delta_summary,
            "current_content": content,
            "history": history[-15:],
        }
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

        receipt = (
            f"[ORIGAMI:BOARD {slug} v{version} | {record['line_count']} lines "
            f"| {new_tokens} tok | {delta_summary}]"
            + (f"\nNote: {note}" if note else "")
        )

        ledger = self._load_ledger()
        ledger["last_turn_at"] = now
        ledger["board_updates"] += 1
        ledger["board_tokens_avoided"] += avoided_tokens
        self._save_ledger(ledger)

        return {
            "name": slug,
            "version": version,
            "tokens": new_tokens,
            "avoided_tokens": avoided_tokens,
            "delta_summary": delta_summary,
            "receipt": receipt,
        }

    def board_get(self, name: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower() or "default"
        path = self.boards_dir / f"{slug}.json"
        if not path.exists():
            raise KeyError(f"Whiteboard '{slug}' not found.")
        board = json.loads(path.read_text(encoding="utf-8"))
        return (
            f"[ORIGAMI:BOARD {slug} v{board['version']} (latest) | {board['line_count']} lines]\n"
            f"{board['current_content']}"
        )

    def list_boards(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.boards_dir.glob("*.json")):
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
                out.append(
                    {
                        "name": b["name"],
                        "version": b["version"],
                        "line_count": b["line_count"],
                        "current_tokens": b["current_tokens"],
                        "delta_summary": b["delta_summary"],
                        "note": b.get("note", ""),
                    }
                )
            except Exception:
                continue
        return out

    # -------------------------------------------------------------------------
    # Fold 3: Clean-Room Trial-and-Error Quarantine (`branch_*`)
    # -------------------------------------------------------------------------

    def branch_start(self, name: str, goal: str, timestamp: float | None = None) -> str:
        now = timestamp if timestamp is not None else time.time()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower() or "exp"
        path = self.branches_dir / f"{slug}.json"
        record = {
            "name": slug,
            "goal": goal,
            "status": "active",
            "started_at": now,
            "attempts": [],
            "resolution": None,
            "archive_slot_id": None,
        }
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        return f"[ORIGAMI:BRANCH {slug} STARTED | goal={goal}]"

    def branch_note(self, name: str, attempt: str, timestamp: float | None = None) -> str:
        now = timestamp if timestamp is not None else time.time()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower() or "exp"
        path = self.branches_dir / f"{slug}.json"
        if not path.exists():
            self.branch_start(slug, goal="ad-hoc exploration", timestamp=now)
        rec = json.loads(path.read_text(encoding="utf-8"))
        tok = count_tokens(attempt)
        rec["attempts"].append({"step": len(rec["attempts"]) + 1, "text": attempt, "tokens": tok, "at": now})
        path.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
        return f"[ORIGAMI:BRANCH {slug} attempt #{len(rec['attempts'])} logged ({tok} tok quarantined)]"

    def branch_resolve(
        self,
        name: str,
        conclusion: str,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Collapse all failed exploratory attempts into a single verified conclusion."""
        now = timestamp if timestamp is not None else time.time()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower() or "exp"
        path = self.branches_dir / f"{slug}.json"
        if not path.exists():
            self.branch_start(slug, goal="direct resolution", timestamp=now)
        rec = json.loads(path.read_text(encoding="utf-8"))

        attempts_blob = "\n\n".join(
            f"--- Attempt #{a['step']} ---\n{a['text']}" for a in rec.get("attempts", [])
        )
        attempts_tokens = sum(int(a.get("tokens", 0)) for a in rec.get("attempts", []))

        archive_slot = None
        if attempts_blob.strip():
            # Archive raw dead-end attempts in vault without counting them twice as main-context ingest.
            sha = hashlib.sha256(attempts_blob.encode("utf-8", errors="replace")).hexdigest()
            archive_slot = f"s_{sha[:8]}"
            slot_path = self.slots_dir / f"{archive_slot}.json"
            if not slot_path.exists():
                lines = attempts_blob.splitlines()
                slot_path.write_text(
                    json.dumps(
                        {
                            "slot_id": archive_slot,
                            "label": f"branch:{slug}:attempts",
                            "sha256": sha,
                            "content_type": "document",
                            "created_at": now,
                            "line_count": len(lines),
                            "raw_tokens": attempts_tokens,
                            "lines": lines,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

        rec["status"] = "resolved"
        rec["resolved_at"] = now
        rec["resolution"] = conclusion
        rec["archive_slot_id"] = archive_slot
        path.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")

        conclusion_tokens = count_tokens(conclusion)
        quarantined_net = max(0, attempts_tokens - conclusion_tokens)

        ledger = self._load_ledger()
        ledger["last_turn_at"] = now
        ledger["branches_resolved"] += 1
        ledger["branch_tokens_quarantined"] += quarantined_net
        self._save_ledger(ledger)

        ref_note = f" | raw attempts archived in `{archive_slot}`" if archive_slot else ""
        summary = (
            f"[ORIGAMI:BRANCH {slug} RESOLVED | collapsed {len(rec['attempts'])} attempts "
            f"({attempts_tokens} -> {conclusion_tokens} tok){ref_note}]\n"
            f"Verified Conclusion: {conclusion}"
        )
        return {
            "name": slug,
            "attempts_count": len(rec["attempts"]),
            "attempts_tokens": attempts_tokens,
            "conclusion_tokens": conclusion_tokens,
            "quarantined_tokens": quarantined_net,
            "archive_slot_id": archive_slot,
            "summary": summary,
        }

    def list_branches(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.branches_dir.glob("*.json")):
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
                out.append(
                    {
                        "name": b["name"],
                        "goal": b["goal"],
                        "status": b["status"],
                        "attempts": len(b.get("attempts", [])),
                        "resolution": b.get("resolution"),
                        "archive_slot_id": b.get("archive_slot_id"),
                    }
                )
            except Exception:
                continue
        return out

    # -------------------------------------------------------------------------
    # Telemetry & Savings Summary
    # -------------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        ledger = self._load_ledger()
        raw_in = int(ledger["raw_tokens_ingested"])
        emitted = int(ledger["folded_tokens_emitted"])
        unfold_spent = int(ledger["unfold_tokens_spent"])
        board_avoided = int(ledger["board_tokens_avoided"])
        branch_quarantined = int(ledger["branch_tokens_quarantined"])

        fold_net_saved = max(0, raw_in - (emitted + unfold_spent))
        total_baseline_equivalent = raw_in + board_avoided + branch_quarantined
        total_origami_footprint = emitted + unfold_spent
        total_net_saved = fold_net_saved + board_avoided + branch_quarantined
        pct_saved = (
            (total_net_saved / total_baseline_equivalent) * 100.0
            if total_baseline_equivalent > 0
            else 0.0
        )

        return {
            "vault_dir": str(self.root),
            "tokenizer": ledger.get("tokenizer", tokenizer_backend()),
            "seconds_since_last_turn": round(max(0.0, time.time() - float(ledger["last_turn_at"])), 1),
            "last_turn_at": float(ledger["last_turn_at"]),
            "slots_stored": len(list(self.slots_dir.glob("s_*.json"))),
            "active_boards": len(list(self.boards_dir.glob("*.json"))),
            "branches_tracked": len(list(self.branches_dir.glob("*.json"))),
            "folds_count": int(ledger["folds_count"]),
            "unfolds_count": int(ledger["unfolds_count"]),
            "searches_count": int(ledger["searches_count"]),
            "raw_tokens_ingested": raw_in,
            "folded_tokens_emitted": emitted,
            "unfold_tokens_spent": unfold_spent,
            "board_tokens_avoided": board_avoided,
            "branch_tokens_quarantined": branch_quarantined,
            "total_baseline_equivalent_tokens": total_baseline_equivalent,
            "total_origami_footprint_tokens": total_origami_footprint,
            "total_net_tokens_saved": total_net_saved,
            "net_reduction_pct": round(pct_saved, 2),
        }

    def export_handoff_capsule(self) -> str:
        """Build a lossless State Capsule for clean session handoff after cache TTL expiry."""
        boards = self.list_boards()
        branches = self.list_branches()
        slots = self.list_slots()

        parts: list[str] = ["=== CONTEXT ORIGAMI HANDOFF CAPSULE ==="]

        if boards:
            parts.append("\n[1. Active Living Whiteboards (Latest Authoritative State)]")
            for b in boards:
                parts.append(self.board_get(b["name"]))

        resolved = [br for br in branches if br["status"] == "resolved" and br.get("resolution")]
        active_br = [br for br in branches if br["status"] != "resolved"]
        if resolved:
            parts.append("\n[2. Verified Decisions & Resolved Explorations (Dead Ends Stripped)]")
            for br in resolved:
                ref = f" (attempts vault: `{br['archive_slot_id']}`)" if br.get("archive_slot_id") else ""
                parts.append(f"- {br['name']} ({br['goal']}): {br['resolution']}{ref}")
        if active_br:
            parts.append("\n[3. Open Investigations]")
            for br in active_br:
                parts.append(f"- {br['name']}: {br['goal']} ({br['attempts']} attempts logged)")

        if slots:
            parts.append("\n[4. Lossless Vault Index (Unfold Any Line Span On Demand)]")
            for s in slots[:30]:
                parts.append(
                    f"- `{s['slot_id']}`: {s['label']} ({s['content_type']}, "
                    f"{s['line_count']} lines, {s['raw_tokens']} tok)"
                )

        parts.append("\n=== END ORIGAMI CAPSULE ===")
        return "\n".join(parts)
