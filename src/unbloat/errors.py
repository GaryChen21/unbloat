"""Typed exception hierarchy for Unbloat's public Python, CLI, and MCP contracts."""

from __future__ import annotations


class UnbloatError(ValueError):
    """Base error for all Unbloat usage, validation, and storage failures."""


class _LookupUnbloatError(UnbloatError, KeyError):
    """Lookup error inheriting both `UnbloatError` (`ValueError`) and `KeyError`."""

    def __str__(self) -> str:
        return ValueError.__str__(self)


class SlotNotFoundError(_LookupUnbloatError):
    """Raised when a vault slot ID does not exist or is malformed."""


class BoardNotFoundError(_LookupUnbloatError):
    """Raised when a named whiteboard does not exist in the vault."""


class BranchNotFoundError(_LookupUnbloatError):
    """Raised when a named exploratory branch does not exist in the vault."""


class InvalidPatternError(UnbloatError):
    """Raised when a search query or preserve field/pattern fails validation or ReDoS checks."""


class ContentTooLargeError(UnbloatError):
    """Raised when a payload or file exceeds `MAX_FOLD_BYTES`."""


class InvalidConfigError(UnbloatError):
    """Raised when `.unbloat.toml` contains invalid syntax, unknown keys, or unsafe values."""


__all__ = [
    "UnbloatError",
    "SlotNotFoundError",
    "BoardNotFoundError",
    "BranchNotFoundError",
    "InvalidPatternError",
    "ContentTooLargeError",
    "InvalidConfigError",
]
