"""Command-line entry point: ``llm-gateway`` or ``python -m llm_gateway``.

Without a command the gateway is started. ``check`` validates the
configuration and ``usage`` reports what is in the usage database; both can
print JSON for other programs, and so can the server once it is listening.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import sqlite3
import sys
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from types import FrameType
from typing import Any

import uvicorn

from . import __version__
from .config import ConfigError, Settings
from .providers import build_provider
from .schemas import SCHEMA_VERSION
from .usage import UsageReadError, UsageStore, read_usage

#: Exit codes. ``1`` is for input that is missing or unreadable, ``2`` for a
#: command line or a configuration that cannot be used.
EXIT_OK, EXIT_INPUT, EXIT_USAGE = 0, 1, 2
ENDPOINTS = ("/healthz", "/metrics", "/v1/chat", "/v1/messages", "/v1/usage")


def _port(text: str) -> int:
    """An argparse type: a TCP port number."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 0 to 65535, got {port}")
    return port


def _since(text: str) -> datetime:
    """An argparse type: an ISO 8601 date or time, UTC unless it carries an offset."""
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid date or time: {text!r} (use 2026-12-01 or 2026-12-01T09:30:00Z)"
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.astimezone(UTC)
    except OverflowError:
        raise argparse.ArgumentTypeError(f"date out of range: {text!r}") from None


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
    parser.add_argument(
        "--json",
        dest="ready_json",
        action="store_true",
        help="Print one JSON line on stdout once the server is listening.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="{check,usage}")
    check = commands.add_parser(
        "check",
        help="Validate the configuration and exit without starting the server.",
        description="Validate the configuration the way start-up does, then exit.",
    )
    check.add_argument("--json", action="store_true", help="Print one JSON object.")
    usage = commands.add_parser(
        "usage",
        help="Print usage totals per client from the usage database.",
        description="Read usage totals per client from the usage database, read-only.",
    )
    usage.add_argument("--json", action="store_true", help="Print one JSON object.")
    usage.add_argument(
        "--db", metavar="PATH", help="Database file (default: GATEWAY_DB_PATH or gateway_usage.db)."
    )
    usage.add_argument("--client", metavar="NAME", help="Only this client.")
    usage.add_argument(
        "--since", type=_since, metavar="WHEN", help="Only usage from this ISO 8601 date or time on."
    )
    return parser


def subcommand_parsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """The parser of each command, by name. The documentation tests use this."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _validated_settings() -> Settings:
    """Read the settings and check everything start-up depends on, or raise ConfigError."""
    settings = Settings.from_env()
    # Builds the client object only; nothing is sent upstream.
    build_provider(settings)
    try:
        UsageStore(settings.db_path).close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise ConfigError(
            f"GATEWAY_DB_PATH: cannot open the usage database {settings.db_path!r}: {exc}"
        ) from None
    return settings


def _print_json(payload: dict[str, Any]) -> None:
    # ASCII-only, so the bytes are the same whatever the console's encoding is.
    print(json.dumps({"schema_version": SCHEMA_VERSION, **payload}))


def _check(args: argparse.Namespace) -> int:
    # --json is accepted on either side of the command name.
    as_json = args.json or args.ready_json
    try:
        settings = _validated_settings()
        provider = build_provider(settings)
    except ConfigError as exc:
        print(f"llm-gateway: configuration error: {exc}", file=sys.stderr)
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        return EXIT_USAGE
    report: dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "provider": provider.name,
        "model": provider.model,
        "models": sorted({provider.model, *settings.models}),
        "host": args.host,
        "port": args.port,
        "clients": sorted(settings.api_keys),
        "database": settings.db_path,
        "endpoints": list(ENDPOINTS),
    }
    if as_json:
        _print_json(report)
    else:
        print(f"llm-gateway {__version__}: the configuration is usable")
        for key in ("provider", "model", "host", "port", "database"):
            print(f"  {key:<9} {report[key]}")
        print(f"  clients   {', '.join(report['clients']) or '(none: every /v1 request gets 401)'}")
    return EXIT_OK


def _usage(args: argparse.Namespace) -> int:
    path = args.db or os.environ.get("GATEWAY_DB_PATH", "").strip() or "gateway_usage.db"
    since: datetime | None = args.since
    try:
        totals = read_usage(
            path, since=None if since is None else since.timestamp(), client=args.client
        )
    except UsageReadError as exc:
        print(f"llm-gateway: {exc}", file=sys.stderr)
        return EXIT_INPUT
    fields = ("requests", "cache_hits", "input_tokens", "output_tokens")
    clients: list[dict[str, Any]] = [
        {
            "client": name,
            **{field: sum(getattr(row, field) for row in rows) for field in fields},
            "by_model": [vars(row) for row in rows],
        }
        for name, rows in totals.items()
    ]
    grand: dict[str, int] = {
        field: sum(int(entry[field]) for entry in clients) for field in fields
    }
    if args.json or args.ready_json:
        _print_json(
            {
                "database": path,
                "since": None if since is None else since.isoformat(),
                "clients": clients,
                "totals": grand,
            }
        )
        return EXIT_OK
    print(f"{'client':<24} {'requests':>9} {'cache hits':>10} {'input':>10} {'output':>10}")
    for entry in [*clients, {"client": "TOTAL", **grand}]:
        print(
            f"{entry['client']:<24} {entry['requests']:>9} {entry['cache_hits']:>10}"
            f" {entry['input_tokens']:>10} {entry['output_tokens']:>10}"
        )
    return EXIT_OK


def server_config(host: str, port: int) -> uvicorn.Config:
    """How uvicorn is set up to serve the gateway."""
    return uvicorn.Config(
        "llm_gateway.app:create_app",
        factory=True,
        host=host,
        port=port,
        # The gateway writes its own JSON access log, so uvicorn's is turned off.
        access_log=False,
        # uvicorn would otherwise rewrite the caller's address from X-Forwarded-For
        # by its own rules. GATEWAY_TRUSTED_PROXIES is the one place that decides.
        proxy_headers=False,
    )


class _Server(uvicorn.Server):
    """uvicorn's server, which can also say on stdout where it is listening."""

    def __init__(self, config: uvicorn.Config, *, ready_json: bool = False) -> None:
        super().__init__(config)
        self._ready_json = ready_json

    async def startup(self, sockets: list[Any] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self._ready_json and self.started:
            # The address actually bound: with --port 0 the system chose the port.
            host, port = self.servers[0].sockets[0].getsockname()[:2]
            in_url = f"[{host}]" if ":" in host else host
            _print_json(
                {
                    "ready": True,
                    "url": f"http://{in_url}:{port}",
                    "host": host,
                    "port": port,
                    "pid": os.getpid(),
                }
            )
            sys.stdout.flush()


def _run_server(host: str, port: int, *, ready_json: bool = False) -> None:
    """Serve until asked to stop; return normally when the shutdown was a clean one."""
    server = _Server(server_config(host, port), ready_json=ready_json)

    def stop(signum: int, frame: FrameType | None) -> None:
        server.should_exit = True

    # While it serves, uvicorn handles these signals itself: it shuts down cleanly,
    # puts the previous handler back and raises the signal again. With the default
    # handler that second delivery ends the process "killed by SIGTERM" although
    # nothing went wrong. With this one in place it is a no-op and the exit code is 0.
    # Outside that window (before uvicorn has taken over) it asks for the same stop.
    # Ctrl+Break on Windows arrives as SIGBREAK and is treated the same way.
    names = ("SIGTERM", "SIGBREAK") if sys.platform == "win32" else ("SIGTERM",)
    previous: dict[int, Any] = {}
    # Signal handlers can only be set from the main thread; uvicorn has the same rule.
    if threading.current_thread() is threading.main_thread():
        previous = {number: signal.signal(number, stop) for number in _signals(names)}
    try:
        server.run()
    except KeyboardInterrupt:
        # Ctrl+C (SIGINT) is raised again by uvicorn in the same way, after the shutdown.
        pass
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _signals(names: Sequence[str]) -> list[int]:
    return [int(getattr(signal, name)) for name in names]


def _prepare_output() -> None:
    """Make sure that any client name can be printed.

    A console shows what it can. On Windows a file or a pipe gets the code page
    of the system by default, which lacks most characters, so it gets UTF-8
    unless ``PYTHONIOENCODING`` asks for something else.
    """
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        if os.name == "nt" and not stream.isatty() and not os.environ.get("PYTHONIOENCODING"):
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> None:
    """Run a command, or start the server with the application factory."""
    _prepare_output()
    args = build_parser().parse_args(argv)
    if args.command == "check":
        raise SystemExit(_check(args))
    if args.command == "usage":
        raise SystemExit(_usage(args))
    try:
        # Checked here so a bad setting is one clear line, not a server traceback.
        _validated_settings()
    except ConfigError as exc:
        print(f"llm-gateway: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE) from None
    _run_server(args.host, args.port, ready_json=args.ready_json)


if __name__ == "__main__":
    main()
