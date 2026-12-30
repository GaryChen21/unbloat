"""Unbloat: Lossless context-window folding and cache-aware optimization for AI agents."""

__version__ = "0.9.23"

from .config import BUILTIN_PRESETS, UnbloatConfig, discover_config_path, load_config
from .errors import (
    BoardNotFoundError,
    BranchNotFoundError,
    ContentTooLargeError,
    InvalidConfigError,
    InvalidPatternError,
    SlotNotFoundError,
    UnbloatError,
)
from .scheduler import CacheAwareScheduler, PRICING_PRESETS, ProviderPricing
from .tokenizer import count_tokens, tokenizer_backend
from .vault import FoldResult, UnbloatVault, VAULT_SCHEMA_VERSION

__all__ = [
    "__version__",
    "VAULT_SCHEMA_VERSION",
    "count_tokens",
    "tokenizer_backend",
    "UnbloatVault",
    "FoldResult",
    "UnbloatConfig",
    "load_config",
    "discover_config_path",
    "BUILTIN_PRESETS",
    "CacheAwareScheduler",
    "ProviderPricing",
    "PRICING_PRESETS",
    "UnbloatError",
    "SlotNotFoundError",
    "BoardNotFoundError",
    "BranchNotFoundError",
    "InvalidPatternError",
    "ContentTooLargeError",
    "InvalidConfigError",
]
