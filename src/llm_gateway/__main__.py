"""Command-line entry point: ``llm-gateway`` or ``python -m llm_gateway``."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

import uvicorn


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
        type=int,
        # Left as a string: argparse applies ``type`` and reports bad values cleanly.
        default=os.environ.get("GATEWAY_PORT", "").strip() or "8000",
        help="Port to bind (default: GATEWAY_PORT or 8000).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Start uvicorn with the application factory."""
    args = build_parser().parse_args(argv)
    # The gateway writes its own JSON access log, so uvicorn's is turned off.
    uvicorn.run(
        "llm_gateway.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
