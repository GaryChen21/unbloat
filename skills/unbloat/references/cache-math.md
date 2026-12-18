# Prompt-Cache Break-Even Mathematics (Fold 4 Reference)

## The Prefix-Mutation Paradox

Modern LLM providers (Anthropic Claude, OpenAI Frontier, Google Gemini) cache the longest unchanged token prefix of a multi-turn conversation for a Time-To-Live window $\tau_{\text{TTL}}$ (typically $300\text{s} = 5\text{ minutes}$):

- Base uncached input rate: $p$ ($ / token)
- Cache write multiplier: $\beta \in [1.0, 1.25]$
- Cache read multiplier: $\gamma \in [0.10, 0.25]$

Suppose active context contains $L$ tokens, of which $W$ tokens are stale bloat (superseded drafts, resolved dead-end branches, raw logs) and $S = L - W$ tokens are essential surviving state.

### Case 1: Cold Cache ($\Delta t \ge \tau_{\text{TTL}}$)

The cached prefix has already expired naturally. Sending the next turn uncompacted pays $\beta L$ immediately, whereas compacting before sending pays $\beta S$:

$$\Delta C_{\text{cold}}(R) = p \cdot W \cdot \big(\beta + (R - 1)\gamma\big) > 0 \quad \forall R \ge 1$$

Compacting on a cold cache has **zero invalidation penalty** and breaks even on Turn 1.

### Case 2: Hot Cache ($\Delta t < \tau_{\text{TTL}}$)

If the prefix is untouched, the next $R$ rapid turns pay $R \cdot \gamma L$.
If an in-place compaction rewrites the early prefix now, Turn 1 pays $\beta S$ (plus any compaction call overhead $O$), and the remaining $R - 1$ turns pay $\gamma S$:

$$C_{\text{hold}}(R) = p \cdot R \gamma L$$
$$C_{\text{compact}}(R) = p \cdot \big(\beta S + (R - 1)\gamma S + O\big)$$

Compacting mid-cache is profitable if and only if $C_{\text{compact}}(R) < C_{\text{hold}}(R)$, yielding the exact break-even turn horizon:

$$R^* = \left\lceil \frac{(\beta - \gamma)(L - W) + O}{\gamma \cdot W} \right\rceil$$

### Example (Anthropic Sonnet: $\beta = 1.25, \gamma = 0.10$)

- $L = 20{,}000$, $W = 2{,}000$ ($10\%$ bloat), $S = 18{,}000$, $O = 0$:
  $$R^* = \left\lceil \frac{1.15 \times 18{,}000}{0.10 \times 2{,}000} \right\rceil = \lceil 103.5 \rceil = 104 \text{ turns!}$$
  Compacting a 10%-bloated context while the 5-minute cache is hot loses money unless the burst continues for **104+ uninterrupted rapid turns**. Waiting until the next $>5\text{ min}$ user pause reduces $R^*$ from **104 turns down to 1 turn**.
