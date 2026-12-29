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

    def __init__(self, pricing: ProviderPricing | str = "anthropic-sonnet") -> None:
        if isinstance(pricing, str):
            if pricing not in PRICING_PRESETS:
                raise UnbloatError(f"Unknown pricing preset '{pricing}'. Valid: {list(PRICING_PRESETS)}")
            self.pricing = PRICING_PRESETS[pricing]
        else:
            self.pricing = pricing

    def evaluate(
        self,
        active_context_tokens: int,
        reclaimable_tokens: int,
        elapsed_seconds: float,
        expected_remaining_turns: int = 8,
        compaction_overhead_tokens: int = 0,
    ) -> CheckpointDecision:
        """Evaluate exact dollar cost of compacting now vs keeping the prefix untouched."""
        L = max(0, int(active_context_tokens))
        W = max(0, min(L, int(reclaimable_tokens)))
        S = max(0, L - W)  # Surviving crisp context after folding/stripping dead branches
        R = max(1, int(expected_remaining_turns))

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
            cost_compact = unit * (beta * S + (R - 1) * gamma * S + compaction_overhead_tokens)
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
            if gamma > 0:
                cold_r_star = max(1, math.floor(1 + (compaction_overhead_tokens - beta * W) / (gamma * W)) + 1)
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
        cost_compact = unit * (beta * S + (R - 1) * gamma * S + compaction_overhead_tokens)
        savings = cost_hold - cost_compact

        # Exact closed-form break-even horizon R*:
        # R * gamma * L >= beta * S + (R - 1) * gamma * S + overhead
        # R * gamma * W >= (beta - gamma) * S + overhead
        denom = gamma * W
        numer = (beta - gamma) * S + compaction_overhead_tokens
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
                f"(> {R} expected turns). Keep appending; compact after a >{p.ttl_seconds // 60}m pause."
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
        ts = now if now is not None else clock_fn()
        # Cache warmth is set by the last PROVIDER call. `last_turn_at` only says when the
        # vault was last touched, so a long chat with no fold looked "cold" while the
        # provider cache was still hot.
        last_api = float(st.get("last_api_call_at") or 0.0)
        last_activity = max(float(st["last_turn_at"]), last_api)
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
