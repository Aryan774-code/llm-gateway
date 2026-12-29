"""The load script is part of what the README reports, so it has to keep working."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "loadtest.py"


@pytest.fixture(scope="module")
def loadtest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("loadtest_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_small_run_passes_every_check(
    loadtest: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    code = loadtest.main(
        [
            "--requests", "300", "--burst", "150", "--concurrency", "16",
            "--stream-requests", "40", "--json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    failed = [
        f"{phase}: {check}"
        for phase, result in report["phases"].items()
        for check, passed in result["checks"].items()
        if not passed
    ]
    assert failed == []
    assert code == 0
    assert set(report["phases"]) == {
        "throughput", "rate_limit", "budget", "failed_logins", "streaming",
    }
    streaming = report["phases"]["streaming"]
    assert streaming["requests"] == 40 and streaming["events_per_reply"] == 13
    first, total = streaming["time_to_first_event_ms"], streaming["total_ms"]
    assert 0 < first["p50"] < total["p50"]
    # Twelve 2 ms pauses separate the first word from the last.
    assert total["p50"] - first["p50"] > 12
    assert report["phases"]["throughput"]["requests"] == 300
    assert 0 < report["phases"]["throughput"]["cache_hit_rate"] < 1


def test_percentile_is_nearest_rank(loadtest: ModuleType) -> None:
    values = [1.0, 2.0, 3.0, 4.0]
    assert loadtest.percentile(values, 0.5) == 2.0
    assert loadtest.percentile(values, 0.99) == 4.0
    assert loadtest.percentile(values, 0.0) == 1.0


def test_prompt_costs_what_the_script_assumes(loadtest: ModuleType) -> None:
    from llm_gateway.providers import MockProvider, ProviderMessage, ProviderRequest

    text = loadtest.prompt(7)["messages"][0]["content"]
    result = MockProvider().complete(ProviderRequest((ProviderMessage("user", text),), 1024))
    assert result.input_tokens + result.output_tokens == loadtest.TOKENS_PER_REQUEST


def test_bad_counts_are_refused(loadtest: ModuleType) -> None:
    assert loadtest.main(["--requests", "0"]) == 2
    assert loadtest.main(["--stream-requests", "0"]) == 2
    assert loadtest.main(["--stream-delay-ms", "-1"]) == 2


def test_only_runs_the_named_phase(
    loadtest: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    code = loadtest.main(
        ["--only", "streaming", "--stream-requests", "8", "--stream-delay-ms", "0",
         "--memory-db", "--json"]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and list(report["phases"]) == ["streaming"]
    assert all(report["phases"]["streaming"]["checks"].values())


def test_the_mock_writes_the_number_of_words_the_script_assumes(loadtest: ModuleType) -> None:
    from llm_gateway.providers import MockProvider, ProviderMessage, ProviderRequest

    text = loadtest.prompt(3)["messages"][0]["content"]
    result = MockProvider().complete(ProviderRequest((ProviderMessage("user", text),), 1024))
    assert len(result.content.split()) == loadtest.WORDS_PER_REPLY
