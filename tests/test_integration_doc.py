"""``docs/integration.md`` is a contract, so its examples are checked against real output.

Every block marked ``<!-- example: name -->`` in the page is reproduced here by
running the same commands and requests against the mock provider, and has to
match what the page shows once request IDs are blanked out.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import llm_gateway
from llm_gateway import Settings, create_app, read_usage
from llm_gateway.providers import MockProvider, ProviderError, ProviderRequest, StreamEvent
from llm_gateway.schemas import SCHEMA_VERSION

PAGE = Path(__file__).resolve().parent.parent / "docs" / "integration.md"
_EXAMPLE = re.compile(r"<!-- example: ([\w-]+) -->\n```\w*\n(.*?)\n```", re.DOTALL)
_ID = re.compile(r"[0-9a-f]{32}")
ENV = {
    "GATEWAY_API_KEYS": "demo:demo-secret-123",
    "GATEWAY_MODELS": "claude-opus-5-6",
    "GATEWAY_DB_PATH": "cap.db",
}
KEY = {"x-api-key": "demo-secret-123"}


def documented() -> dict[str, str]:
    found = dict(_EXAMPLE.findall(PAGE.read_text(encoding="utf-8")))
    assert len(found) == 11, sorted(found)
    return found


def blank_ids(text: str) -> str:
    return _ID.sub("<id>", text)


def as_json(text: str) -> Any:
    return json.loads(blank_ids(text))


def run_cli(folder: Path, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GATEWAY_", "ANTHROPIC_"))}
    return subprocess.run(
        [sys.executable, "-m", "llm_gateway", *args],
        cwd=folder,
        env={**env, **ENV, **extra_env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


class Overloaded(MockProvider):
    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamEvent]:
        async for event in super().stream(request):
            yield event
            raise ProviderError("The upstream provider is overloaded.", status_code=503)


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """Real output for every example, produced the way the page says."""
    folder = tmp_path_factory.mktemp("integration")
    settings = Settings.from_env({**ENV, "GATEWAY_DB_PATH": str(folder / "cap.db")})
    out: dict[str, Any] = {}
    app = create_app(settings)
    with TestClient(app) as http:
        out["healthz"] = http.get("/healthz").text
        out["chat"] = http.post(
            "/v1/chat",
            content='{"messages":[{"role":"user","content":"What is a token bucket?"}]}',
            headers={"Authorization": "Bearer demo-secret-123"},
        ).text
        message = {
            "model": "claude-opus-5-6",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Hello, gateway"}],
        }
        out["message"] = http.post("/v1/messages", json=message, headers=KEY).text
        streamed = {**message, "stream": True, "messages": [{"role": "user", "content": "Hi"}]}
        out["stream"] = http.post("/v1/messages", json=streamed, headers=KEY).text
        out["usage"] = http.get("/v1/usage", headers=KEY).text
        failed = http.post("/v1/messages", content="{}", headers={"x-api-key": "nope"})
        out["message-error"] = failed.text
        out["message-error-header"] = failed.headers["request-id"]
        out["chat-error"] = http.post("/v1/chat", content="{}").text
    app.state.usage_store.close()
    failing = create_app(Settings.from_env({**ENV, "GATEWAY_DB_PATH": ":memory:"}), provider=Overloaded())
    with TestClient(failing) as http:
        text = http.post("/v1/messages", json={**streamed, "model": "mock-1"}, headers=KEY).text
        out["stream-error"] = text[text.index("event: error") :]
    out["check"] = run_cli(folder, "--port", "8765", "check", "--json")
    out["check-error"] = run_cli(folder, "check", "--json", GATEWAY_LOG_LEVEL="LOUD")
    out["usage-command"] = run_cli(folder, "usage", "--json")
    out["folder"] = folder
    yield out


@pytest.mark.parametrize(
    "name", ["healthz", "chat", "message", "usage", "message-error", "chat-error"]
)
def test_http_answers_match_the_page(real: dict[str, Any], name: str) -> None:
    assert as_json(real[name]) == as_json(documented()[name])
    # Byte for byte too, so key order and spacing are as shown.
    assert blank_ids(real[name]) == blank_ids(documented()[name])


@pytest.mark.parametrize("name", ["stream", "stream-error"])
def test_event_streams_match_the_page(real: dict[str, Any], name: str) -> None:
    assert blank_ids(real[name]).strip() == blank_ids(documented()[name]).strip()


@pytest.mark.parametrize(
    ("name", "code"), [("check", 0), ("check-error", 2), ("usage-command", 0)]
)
def test_commands_print_exactly_the_documented_json(
    real: dict[str, Any], name: str, code: int
) -> None:
    result = real[name]
    assert result.returncode == code, result.stderr
    # stdout is one line of ASCII JSON and nothing else.
    assert result.stdout.endswith("\n") and result.stdout.count("\n") == 1
    assert result.stdout.isascii()
    assert result.stdout.strip() == documented()[name]
    assert (result.stderr == "") == (code == 0)


def test_every_shape_with_a_version_says_one(real: dict[str, Any]) -> None:
    assert SCHEMA_VERSION == 1
    for name in ("healthz", "chat", "usage"):
        assert json.loads(real[name])["schema_version"] == 1, name
    for name in ("check", "check-error", "usage-command"):
        payload = json.loads(real[name].stdout)
        assert next(iter(payload)) == "schema_version" and payload["schema_version"] == 1
    # The Anthropic-shaped answers carry none.
    assert "schema_version" not in real["message"] + real["stream"] + real["message-error"]


def test_the_error_body_names_the_request(real: dict[str, Any]) -> None:
    assert json.loads(real["message-error"])["request_id"] == real["message-error-header"]


def test_exit_codes(real: dict[str, Any], tmp_path: Path) -> None:
    folder: Path = real["folder"]
    # 0: success.
    assert run_cli(folder, "--version").returncode == 0
    assert run_cli(folder, "usage").returncode == 0
    # 1: input error. One line on stderr, nothing on stdout, and no file is created.
    missing = run_cli(tmp_path, "usage", "--json", "--db", "nowhere.db")
    assert (missing.returncode, missing.stdout) == (1, "")
    assert missing.stderr.startswith("llm-gateway: ") and missing.stderr.count("\n") == 1
    assert not (tmp_path / "nowhere.db").exists()
    (tmp_path / "notes.txt").write_text("not a database\n", encoding="utf-8")
    wrong = run_cli(tmp_path, "usage", "--db", "notes.txt")
    assert (wrong.returncode, wrong.stdout) == (1, "")
    assert "Traceback" not in wrong.stderr
    # 2: bad usage.
    for args in (["usage", "--since", "nonsense"], ["explode"], ["--port", "70000", "check"]):
        result = run_cli(folder, *args)
        assert (result.returncode, result.stdout) == (2, ""), args
        assert "Traceback" not in result.stderr


def test_the_usage_command_filters(real: dict[str, Any]) -> None:
    folder: Path = real["folder"]
    nobody = json.loads(run_cli(folder, "usage", "--json", "--client", "nobody").stdout)
    assert nobody["clients"] == []
    assert nobody["totals"] == {
        "requests": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0,
    }
    later = json.loads(run_cli(folder, "usage", "--json", "--since", "2099-01-01").stdout)
    assert later["since"] == "2099-01-01T00:00:00+00:00" and later["clients"] == []
    table = run_cli(folder, "usage").stdout
    assert table.splitlines()[0].split() == ["client", "requests", "cache", "hits", "input", "output"]
    assert table.splitlines()[1].split() == ["demo", "3", "0", "8", "17"]


def test_the_python_entry_point(real: dict[str, Any]) -> None:
    # The names the page promises, importable from the package itself.
    assert {"create_app", "Settings", "MockProvider", "read_usage", "__version__"} <= set(
        llm_gateway.__all__
    )
    assert llm_gateway.MockProvider is MockProvider
    with pytest.raises(AttributeError):
        llm_gateway.no_such_name  # noqa: B018
    totals = read_usage(real["folder"] / "cap.db")
    assert list(totals) == ["demo"]
    assert [(row.model, row.requests) for row in totals["demo"]] == [
        ("claude-opus-5-6", 2),
        ("mock-1", 1),
    ]
    assert read_usage(real["folder"] / "cap.db", client="nobody") == {}
    with pytest.raises(llm_gateway.usage.UsageReadError):
        read_usage(real["folder"] / "absent.db")


def test_keys_are_not_in_any_command_output(real: dict[str, Any]) -> None:
    for name in ("check", "check-error", "usage-command"):
        assert "demo-secret-123" not in real[name].stdout + real[name].stderr
