"""Fold 4: Exact Prompt-Cache TTL Break-Even Scheduler.

Solves the Prefix-Mutation Paradox:
Mutating or compacting early messages in a conversation while the provider's prompt cache is
HOT (`elapsed < ttl_seconds`) invalidates the cached prefix and forces a full-price cache
re-write on surviving tokens. Conversely, once `elapsed >= ttl_seconds` (e.g., >5 minutes),
the provider cache has ALREADY expired naturally, so compacting before sending the next turn
incurs ZERO cache-invalidation penalty and yields immediate 100% full-rate token savings.
"""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass
from typing import Any

from .errors import UnbloatError
from .vault import UnbloatVault


@dataclass(frozen=True)
class ProviderPricing:
    """Per-million-token pricing and prompt-cache parameters."""

    name: str
    input_per_mtok: float        # Base uncached input $/1M tokens
    cache_write_multiplier: float  # e.g., 1.25 for Anthropic 5m cache, 1.0 for OpenAI/Gemini auto-cache
    cache_read_multiplier: float   # e.g., 0.10 for Anthropic (90% off), 0.25 for 75% off, 0.50 for 50% off
    ttl_seconds: int             # Default prompt cache TTL in seconds (typically 300s = 5 min)


PRICING_PRESETS: dict[str, ProviderPricing] = {
    "anthropic-sonnet": ProviderPricing(
        name="Anthropic Claude Sonnet (5m Cache TTL)",
        input_per_mtok=3.00,
        cache_write_multiplier=1.25,
        cache_read_multiplier=0.10,
        ttl_seconds=300,
    ),
    "anthropic-opus": ProviderPricing(
        name="Anthropic Claude Opus (5m Cache TTL)",
        input_per_mtok=15.00,
        cache_write_multiplier=1.25,
        cache_read_multiplier=0.10,
        ttl_seconds=300,
    ),
    "openai-frontier": ProviderPricing(
        name="OpenAI Frontier (Auto Prefix Cache, ~5-10m TTL)",
        input_per_mtok=2.50,
        cache_write_multiplier=1.00,
        cache_read_multiplier=0.25,
        ttl_seconds=300,
    ),
    "gemini-frontier": ProviderPricing(
        name="Google Gemini Frontier (Implicit/Context Cache, 5m TTL)",
        input_per_mtok=3.00,
        cache_write_multiplier=1.00,
        cache_read_multiplier=0.25,
        ttl_seconds=300,
    ),
    "uncached-generic": ProviderPricing(
        name="Standard Uncached OpenAI-Compatible API",
        input_per_mtok=2.00,
        cache_write_multiplier=1.00,
        cache_read_multiplier=1.00,
        ttl_seconds=0,
    ),
}


@dataclass(frozen=True)
class CheckpointDecision:
    action: str  # "COMPACT_NOW_CACHE_COLD" | "COMPACT_NOW_HIGH_PAYOFF" | "HOLD_PROTECT_HOT_CACHE" | "NO_BLOAT"
    cache_is_hot: bool
    elapsed_seconds: float
    ttl_remaining_seconds: float
    active_context_tokens: int
    reclaimable_tokens: int
    surviving_tokens: int
    expected_remaining_turns: int
    breakeven_turns_required: int | None
    projected_cost_hold_usd: float
    projected_cost_compact_usd: float
    projected_net_savings_usd: float
    reason: str


class CacheAwareScheduler:
    """Economic decision engine determining WHEN to compact or hand off linear chat context."""

    @staticmethod
    def _checked_int(val: Any, name: str, *, min_val: int = 0) -> int:
        if isinstance(val, bool):
            raise UnbloatError(f"`{name}` must be an integer, got boolean.")
        if isinstance(val, float) and not math.isfinite(val):
            raise UnbloatError(f"`{name}` must be finite, got {val!r}.")
        try:
            iv = int(val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UnbloatError(f"`{name}` must be an integer, got {val!r}.") from exc
        return max(min_val, iv)

    @staticmethod
    def _checked_nonneg_float(val: Any, name: str) -> float:
        if isinstance(val, bool):
            raise UnbloatError(f"`{name}` must be a number, got boolean.")
        try:
            fv = float(val)
        except (TypeError, ValueError) as exc:
            raise UnbloatError(f"`{name}` must be a number, got {val!r}.") from exc
        if not math.isfinite(fv):
            raise UnbloatError(f"`{name}` must be finite, got {val!r}.")
        return max(0.0, fv)

    @staticmethod
    def _format_pause_ttl(ttl_seconds: int) -> str:
        if ttl_seconds >= 60 and ttl_seconds % 60 == 0:
            return f"{ttl_seconds // 60}m"
        return f"{ttl_seconds}s"

    def __init__(self, pricing: ProviderPricing | str = "anthropic-sonnet") -> None:
        if isinstance(pricing, str):
            if pricing not in PRICING_PRESETS:
                raise UnbloatError(f"Unknown pricing preset '{pricing}'. Valid: {list(PRICING_PRESETS)}")
            self.pricing = PRICING_PRESETS[pricing]
        elif isinstance(pricing, ProviderPricing):
            if (
                isinstance(pricing.ttl_seconds, bool)
                or not isinstance(pricing.ttl_seconds, int)
                or pricing.ttl_seconds < 0
                or not math.isfinite(pricing.input_per_mtok)
                or pricing.input_per_mtok < 0
                or not math.isfinite(pricing.cache_write_multiplier)
                or pricing.cache_write_multiplier < 0
                or not math.isfinite(pricing.cache_read_multiplier)
                or pricing.cache_read_multiplier < 0
            ):
                raise UnbloatError("Invalid ProviderPricing parameters: rates, multipliers, and TTL must be finite and >= 0.")
            self.pricing = pricing
        else:
            raise UnbloatError(
                f"`pricing` must be a preset name or ProviderPricing instance, got {type(pricing).__name__}."
            )

    def evaluate(
        self,
        active_context_tokens: int,
        reclaimable_tokens: int,
        elapsed_seconds: float,
        expected_remaining_turns: int = 8,
        compaction_overhead_tokens: int = 0,
    ) -> CheckpointDecision:
        """Evaluate exact dollar cost of compacting now vs keeping the prefix untouched."""
        L = self._checked_int(active_context_tokens, "active_context_tokens", min_val=0)
        W = min(L, self._checked_int(reclaimable_tokens, "reclaimable_tokens", min_val=0))
        S = max(0, L - W)  # Surviving crisp context after folding/stripping dead branches
        R = self._checked_int(expected_remaining_turns, "expected_remaining_turns", min_val=1)
        overhead = self._checked_int(compaction_overhead_tokens, "compaction_overhead_tokens", min_val=0)
        elapsed_seconds = self._checked_nonneg_float(elapsed_seconds, "elapsed_seconds")

        p = self.pricing
        unit = p.input_per_mtok / 1_000_000.0
        beta = p.cache_write_multiplier
        gamma = p.cache_read_multiplier

        if W < 250:
            return CheckpointDecision(
                action="NO_BLOAT",
                cache_is_hot=(p.ttl_seconds > 0 and elapsed_seconds < p.ttl_seconds),
                elapsed_seconds=round(elapsed_seconds, 1),
                ttl_remaining_seconds=round(max(0.0, p.ttl_seconds - elapsed_seconds), 1),
                active_context_tokens=L,
                reclaimable_tokens=W,
                surviving_tokens=S,
                expected_remaining_turns=R,
                breakeven_turns_required=None,
                projected_cost_hold_usd=0.0,
                projected_cost_compact_usd=0.0,
                projected_net_savings_usd=0.0,
                reason="Reclaimable bloat is minimal (<250 tokens); keep chatting normally.",
            )

        cache_is_hot = p.ttl_seconds > 0 and elapsed_seconds < p.ttl_seconds and gamma < 1.0
        ttl_rem = max(0.0, p.ttl_seconds - elapsed_seconds) if cache_is_hot else 0.0

        if not cache_is_hot:
            # Either provider has no cache OR cache TTL already expired!
            # Next turn MUST pay full cache-write/prefill rate `beta` on whatever prefix is sent.
            # Hold: Turn 1 pays beta*L, remaining (R-1) rapid turns pay gamma*L.
            cost_hold = unit * (beta * L + (R - 1) * gamma * L)
            # Compact now: Turn 1 pays beta*S (+ optional overhead), remaining (R-1) turns pay gamma*S.
            cost_compact = unit * (beta * S + (R - 1) * gamma * S + overhead)
            savings = cost_hold - cost_compact

            if savings <= 0:
                return CheckpointDecision(
                    action="NO_BLOAT",
                    cache_is_hot=False,
                    elapsed_seconds=round(elapsed_seconds, 1),
                    ttl_remaining_seconds=0.0,
                    active_context_tokens=L,
                    reclaimable_tokens=W,
                    surviving_tokens=S,
                    expected_remaining_turns=R,
                    breakeven_turns_required=None,
                    projected_cost_hold_usd=round(cost_hold, 6),
                    projected_cost_compact_usd=round(cost_compact, 6),
                    projected_net_savings_usd=round(savings, 6),
                    reason=(
                        "Cache is cold, but compaction overhead exceeds the reclaimable bloat "
                        f"({W:,} tok) — compacting now would cost money. Keep chatting."
                    ),
                )

            # Cold path break-even is not always 1: with a large compaction overhead the
            # saving only appears after R turns of beta-paid prefill on the smaller prefix.
            #   beta*W + (R-1)*gamma*W > overhead  ->  R > 1 + (overhead - beta*W)/(gamma*W)
            if gamma > 0 and W > 0:
                cold_r_star = max(1, math.floor(1 + (overhead - beta * W) / (gamma * W)) + 1)
            else:
                cold_r_star = 1

            return CheckpointDecision(
                action="COMPACT_NOW_CACHE_COLD",
                cache_is_hot=False,
                elapsed_seconds=round(elapsed_seconds, 1),
                ttl_remaining_seconds=0.0,
                active_context_tokens=L,
                reclaimable_tokens=W,
                surviving_tokens=S,
                expected_remaining_turns=R,
                breakeven_turns_required=cold_r_star,
                projected_cost_hold_usd=round(cost_hold, 6),
                projected_cost_compact_usd=round(cost_compact, 6),
                projected_net_savings_usd=round(savings, 6),
                reason=(
                    f"Prompt cache is COLD (idle {elapsed_seconds:.0f}s >= {p.ttl_seconds}s TTL). "
                    f"Compacting now has ZERO cache-break penalty and immediately saves {W:,} full-rate tokens."
                ),
            )

        # Cache IS HOT: prefix L is currently cached!
        # If we HOLD: all R upcoming rapid turns read L at discounted `gamma`.
        cost_hold = unit * (R * gamma * L)
        # If we COMPACT NOW: we invalidate the prefix, paying `beta * S` on the immediate turn
        # and `gamma * S` on the following (R - 1) turns, plus any compaction overhead.
        cost_compact = unit * (beta * S + (R - 1) * gamma * S + overhead)
        savings = cost_hold - cost_compact

        # Exact closed-form break-even horizon R*:
        # R * gamma * L >= beta * S + (R - 1) * gamma * S + overhead
        # R * gamma * W >= (beta - gamma) * S + overhead
        denom = gamma * W
        numer = (beta - gamma) * S + overhead
        r_star = max(1, math.ceil(numer / denom)) if denom > 0 else 999999

        if savings >= 0 and R >= r_star:
            return CheckpointDecision(
                action="COMPACT_NOW_HIGH_PAYOFF",
                cache_is_hot=True,
                elapsed_seconds=round(elapsed_seconds, 1),
                ttl_remaining_seconds=round(ttl_rem, 1),
                active_context_tokens=L,
                reclaimable_tokens=W,
                surviving_tokens=S,
                expected_remaining_turns=R,
                breakeven_turns_required=r_star,
                projected_cost_hold_usd=round(cost_hold, 6),
                projected_cost_compact_usd=round(cost_compact, 6),
                projected_net_savings_usd=round(savings, 6),
                reason=(
                    f"Cache is hot ({ttl_rem:.0f}s left), but bloat is heavy ({W:,}/{L:,} tok). "
                    f"Cache-rewrite pays back in {r_star} turns (<= {R} expected turns)."
                ),
            )

        return CheckpointDecision(
            action="HOLD_PROTECT_HOT_CACHE",
            cache_is_hot=True,
            elapsed_seconds=round(elapsed_seconds, 1),
            ttl_remaining_seconds=round(ttl_rem, 1),
            active_context_tokens=L,
            reclaimable_tokens=W,
            surviving_tokens=S,
            expected_remaining_turns=R,
            breakeven_turns_required=r_star,
            projected_cost_hold_usd=round(cost_hold, 6),
            projected_cost_compact_usd=round(cost_compact, 6),
            projected_net_savings_usd=round(savings, 6),
            reason=(
                f"PROTECT HOT CACHE ({ttl_rem:.0f}s TTL left): mutating prefix right now breaks the "
                f"{int((1 - gamma) * 100)}% cache discount and requires {r_star} turns to break even "
                f"(> {R} expected turns). Keep appending; compact after a >{self._format_pause_ttl(p.ttl_seconds)} pause."
            ),
        )

    def evaluate_from_vault(
        self,
        vault: UnbloatVault,
        active_context_tokens: int,
        reclaimable_tokens: int,
        expected_remaining_turns: int = 8,
        now: float | None = None,
    ) -> dict[str, Any]:
        st = vault.stats()
        clock_fn = getattr(vault, "_clock", time.time)
        if now is not None:
            if isinstance(now, bool):
                raise UnbloatError("`now` must be a timestamp number, got boolean.")
            raw_ts = float(now)
            if not math.isfinite(raw_ts):
                raise UnbloatError(f"`now` must be finite, got {now!r}.")
            ts = raw_ts
        else:
            ts = float(clock_fn())
            if not math.isfinite(ts):
                ts = time.time()
        # Cache warmth is set by the last PROVIDER call. `last_turn_at` only says when the
        # vault was last touched, so a long chat with no fold looked "cold" while the
        # provider cache was still hot.
        raw_api = st.get("last_api_call_at") or 0.0
        raw_turn = st.get("last_turn_at") or 0.0
        last_api = float(raw_api) if not isinstance(raw_api, bool) else 0.0
        last_turn = float(raw_turn) if not isinstance(raw_turn, bool) else 0.0
        if not math.isfinite(last_api) or last_api < 0:
            last_api = 0.0
        if not math.isfinite(last_turn) or last_turn < 0:
            last_turn = 0.0
        has_vault_ops = any(
            int(st.get(k, 0)) > 0
            for k in ("folds_count", "unfolds_count", "searches_count", "active_boards", "branches_tracked")
        )
        effective_turn = last_turn if has_vault_ops else 0.0
        last_activity = max(effective_turn, last_api)
        if last_activity <= 0.0:
            # Brand-new vault with zero recorded activity has no warm provider prefix yet.
            elapsed = float(max(self.pricing.ttl_seconds, 0))
        else:
            elapsed = max(0.0, ts - last_activity)
        decision = self.evaluate(
            active_context_tokens=active_context_tokens,
            reclaimable_tokens=reclaimable_tokens,
            elapsed_seconds=elapsed,
            expected_remaining_turns=expected_remaining_turns,
        )
        result = asdict(decision)
        result["provider_preset"] = self.pricing.name
        result["cache_warmth_signal"] = (
            "api-call" if last_api > 0 else "vault-only (no API activity recorded yet — may read warmer than reality)"
        )
        if decision.action.startswith("COMPACT_NOW"):
            result["handoff_capsule"] = vault.export_handoff_capsule()
        return result
