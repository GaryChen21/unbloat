"""Context Origami: Lossless context-window folding and cache-aware optimization for AI agents."""

__version__ = "0.1.0"

from .tokenizer import count_tokens, tokenizer_backend
from .vault import OrigamiVault
from .scheduler import CacheAwareScheduler, ProviderPricing, PRICING_PRESETS

__all__ = [
    "__version__",
    "count_tokens",
    "tokenizer_backend",
    "OrigamiVault",
    "CacheAwareScheduler",
    "ProviderPricing",
    "PRICING_PRESETS",
]
