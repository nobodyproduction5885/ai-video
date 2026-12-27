"""ai-video package: production imports do not configure the legacy studio."""

from __future__ import annotations

from .composition import __version__ as __version__


__all__ = ["SETTINGS", "setup_logging"]


def __getattr__(name: str):
    """Preserve explicit legacy imports without loading .env/Rich for the engine."""
    if name == "SETTINGS":
        from .config import SETTINGS

        return SETTINGS
    if name == "setup_logging":
        from .logging_utils import setup_logging

        return setup_logging
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
