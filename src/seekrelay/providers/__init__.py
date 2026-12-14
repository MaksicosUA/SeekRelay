"""Provider implementations.

``LocalProvider`` needs ``pip install seekrelay[extract]`` and is imported on first use, so the
package works without that extra.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import ProviderUsage, SearchProvider
from .brave import BraveProvider
from .exa import ExaProvider
from .searxng import SearXNGProvider
from .tavily import TavilyProvider

if TYPE_CHECKING:
    from .local import LocalProvider

# LocalProvider is left out on purpose: "import *" must work without the extract extra.
__all__ = [
    "BraveProvider",
    "ExaProvider",
    "ProviderUsage",
    "SearXNGProvider",
    "SearchProvider",
    "TavilyProvider",
]

EXTRACT_EXTRA_HINT = "provider local needs the extract extra: pip install 'seekrelay[extract]'"


def __getattr__(name: str) -> Any:
    if name == "LocalProvider":
        return load_local_provider()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def load_local_provider() -> type[LocalProvider]:
    """Import :class:`LocalProvider`; ``ImportError`` with the install hint without the extra."""
    try:
        from .local import LocalProvider
    except ImportError as exc:
        missing = exc.name or ""
        if missing.split(".")[0] in {"trafilatura", "lxml", "charset_normalizer"}:
            raise ImportError(EXTRACT_EXTRA_HINT, name=exc.name) from None
        raise
    return LocalProvider
