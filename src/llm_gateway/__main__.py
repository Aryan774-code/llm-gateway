"""Command-line entry point: ``llm-gateway`` or ``python -m llm_gateway``."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Sequence

import uvicorn

from . import __version__
from .config import ConfigError, Settings
from .providers import build_provider
from .usage import UsageStore


def _port(text: str) -> int:
    """An argparse type: a TCP port number."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 0 to 65535, got {port}")
    return port


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the ``llm-gateway`` command."""
    parser = argparse.ArgumentParser(
        prog="llm-gateway",
        description="Run the LLM gateway. All other settings come from GATEWAY_* variables.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GATEWAY_HOST", "").strip() or "127.0.0.1",
        help="Interface to bind (default: GATEWAY_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=_port,
        # Left as a string: argparse applies ``type`` and reports bad values cleanly.
        default=os.environ.get("GATEWAY_PORT", "").strip() or "8000",
        help="Port to bind (default: GATEWAY_PORT or 8000).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Start uvicorn with the application factory."""
    args = build_parser().parse_args(argv)
    try:
        # Checked here so a bad setting is one clear line, not a server traceback.
        settings = Settings.from_env()
        # Builds the client object only; nothing is sent upstream.
        build_provider(settings)
        try:
            UsageStore(settings.db_path).close()
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise ConfigError(
                f"GATEWAY_DB_PATH: cannot open the usage database {settings.db_path!r}: {exc}"
            ) from None
    except ConfigError as exc:
        print(f"llm-gateway: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    # The gateway writes its own JSON access log, so uvicorn's is turned off.
    uvicorn.run(
        "llm_gateway.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        access_log=False,
        # uvicorn would otherwise rewrite the caller's address from X-Forwarded-For
        # by its own rules. GATEWAY_TRUSTED_PROXIES is the one place that decides.
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
