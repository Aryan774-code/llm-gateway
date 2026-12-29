"""In-process metrics, rendered in the Prometheus text exposition format.

Only the small part of the format the gateway needs is implemented: counters
and histograms with labels. Label values come from fixed sets (route
templates, status codes, provider and model names), never from raw request
data, so the number of series stays bounded.
"""

from __future__ import annotations

import threading
from bisect import bisect_left
from collections.abc import Sequence

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

#: Route label for requests that match no endpoint. The raw path is
#: caller-controlled and would create a new series per URL.
UNMATCHED_ROUTE = "unmatched"

#: Upper bounds in seconds; LLM calls range from milliseconds (cache hits) to minutes.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)


def escape_label_value(value: str) -> str:
    """Escape backslash, double quote and newline as the text format requires."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _sample(name: str, labels: Sequence[tuple[str, str]], value: float) -> str:
    body = ",".join(f'{key}="{escape_label_value(val)}"' for key, val in labels)
    return f"{name}{{{body}}} {value}" if body else f"{name} {value}"


class Counter:
    """A thread-safe, monotonically increasing count per label combination."""

    def __init__(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._values: dict[tuple[str, ...], int] = {}
        self._lock = threading.Lock()
        if not self.label_names:
            self._values[()] = 0

    def inc(self, *label_values: str, amount: int = 1) -> None:
        """Add ``amount`` to the series identified by ``label_values``."""
        if len(label_values) != len(self.label_names):
            raise ValueError(f"{self.name} takes labels {self.label_names}")
        with self._lock:
            self._values[label_values] = self._values.get(label_values, 0) + amount

    def render(self) -> list[str]:
        """Return the exposition lines for this metric."""
        with self._lock:
            values = sorted(self._values.items())
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} counter"]
        lines += [
            _sample(self.name, list(zip(self.label_names, key)), value) for key, value in values
        ]
        return lines


class Histogram:
    """A thread-safe histogram with fixed buckets and one label."""

    def __init__(
        self,
        name: str,
        help_text: str,
        label_name: str,
        buckets: Sequence[float] = LATENCY_BUCKETS,
    ) -> None:
        self.name = name
        self.help_text = help_text
        self.label_name = label_name
        self.buckets = tuple(sorted(buckets))
        # Per label value: one count per bucket plus the overflow (+Inf) bucket.
        self._counts: dict[str, list[int]] = {}
        self._sums: dict[str, float] = {}
        self._lock = threading.Lock()

    def observe(self, label_value: str, value: float) -> None:
        """Record one observation."""
        index = bisect_left(self.buckets, value)
        with self._lock:
            counts = self._counts.setdefault(label_value, [0] * (len(self.buckets) + 1))
            counts[index] += 1
            self._sums[label_value] = self._sums.get(label_value, 0.0) + value

    def render(self) -> list[str]:
        """Return the exposition lines for this metric (buckets are cumulative)."""
        with self._lock:
            series = [(k, list(v), self._sums[k]) for k, v in sorted(self._counts.items())]
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} histogram"]
        for label_value, counts, total in series:
            label = (self.label_name, label_value)
            running = 0
            for bound, count in zip([*map(str, self.buckets), "+Inf"], counts):
                running += count
                lines.append(_sample(f"{self.name}_bucket", [label, ("le", bound)], running))
            lines.append(_sample(f"{self.name}_sum", [label], total))
            lines.append(_sample(f"{self.name}_count", [label], running))
        return lines


class GatewayMetrics:
    """Every metric the gateway exports."""

    def __init__(self) -> None:
        self.requests = Counter(
            "gateway_http_requests_total",
            "HTTP requests by route template and status code.",
            ("route", "status"),
        )
        self.latency = Histogram(
            "gateway_http_request_duration_seconds",
            "HTTP request duration in seconds by route template.",
            "route",
        )
        self.cache_lookups = Counter(
            "gateway_cache_requests_total",
            "Response cache lookups by result. Requests that bypass the cache are not counted.",
            ("result",),
        )
        self.rate_limited = Counter(
            "gateway_rate_limited_total",
            "Chat requests refused by the token-bucket rate limiter.",
        )
        self.auth_failures = Counter(
            "gateway_auth_failures_total",
            "Requests refused for a bad or missing key (invalid_key) or because their"
            " source had sent too many bad keys (locked_out).",
            ("result",),
        )
        self.tokens = Counter(
            "gateway_tokens_total",
            "Tokens reported by the provider. Cache hits add nothing.",
            ("provider", "model", "type"),
        )
        self.streams = Counter(
            "gateway_streams_total",
            "Streamed replies by how they ended.",
            ("outcome",),
        )
        for result in ("hit", "miss"):
            self.cache_lookups.inc(result, amount=0)
        for outcome in ("completed", "replayed", "client_disconnected", "upstream_error", "error"):
            self.streams.inc(outcome, amount=0)
        for result in ("invalid_key", "locked_out"):
            self.auth_failures.inc(result, amount=0)

    def render(self) -> str:
        """Return all metrics as one exposition document."""
        lines: list[str] = []
        for metric in (
            self.requests,
            self.latency,
            self.cache_lookups,
            self.rate_limited,
            self.auth_failures,
            self.tokens,
            self.streams,
        ):
            lines += metric.render()
        return "\n".join(lines) + "\n"
