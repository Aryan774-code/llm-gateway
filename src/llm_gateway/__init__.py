"""llm-gateway: one internal chat API in front of LLM providers.

For programs that would rather import than run the command::

    from llm_gateway import Settings, create_app

    app = create_app(Settings(api_keys={"demo": "demo-secret-123"}))

``app`` is an ASGI application; serve it with ``uvicorn.run(app, ...)`` or call
it in-process. The names below are loaded on first use, so importing the
package stays cheap.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__version__ = "0.4.1"

__all__ = ["MockProvider", "Settings", "__version__", "create_app", "read_usage"]

if TYPE_CHECKING:
    from .app import create_app
    from .config import Settings
    from .providers import MockProvider
    from .usage import read_usage

_LAZY = {
    "create_app": "app",
    "Settings": "config",
    "MockProvider": "providers",
    "read_usage": "usage",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        from importlib import import_module

        return getattr(import_module(f".{_LAZY[name]}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
