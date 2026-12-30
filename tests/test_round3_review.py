"""Regression tests for the bugs found when round 2 was reviewed."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.__main__ import main, server_config
from llm_gateway.auth import KeyAuthenticator
from llm_gateway.config import ConfigError, Settings

from .conftest import ALICE, chat_body

# --- body size limit ----------------------------------------------------------------------


def test_absurdly_long_content_length_is_413_not_500(make_app: Callable[..., FastAPI]) -> None:
    # Failing input: 5,000 digits. ``int()`` refuses more than 4,300, which was a 500.
    with TestClient(make_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/v1/chat",
            content=b"{}",
            headers={**ALICE, "Content-Length": "9" * 5000},
        )
    assert response.status_code == 413


def test_zero_padded_content_length_under_the_limit_is_accepted(
    make_app: Callable[..., FastAPI],
) -> None:
    body = b'{"messages":[{"role":"user","content":"hi"}]}'
    with TestClient(make_app(max_body_bytes=100)) as client:
        response = client.post(
            "/v1/chat",
            content=body,
            headers={**ALICE, "Content-Length": str(len(body)).zfill(40)},
        )
    assert response.status_code == 200


# --- settings that are not valid text ------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["GATEWAY_METRICS_TOKEN", "GATEWAY_MODEL", "GATEWAY_MODELS", "GATEWAY_DB_PATH"],
)
@pytest.mark.parametrize("value", ["bad\udcff", "bad\x00byte"])
def test_undecodable_setting_is_a_configuration_error(name: str, value: str) -> None:
    # A lone surrogate is what a non-UTF-8 byte in the environment turns into.
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({"GATEWAY_API_KEYS": "alice:secret", name: value})
    assert name in str(excinfo.value)
    # The value may be a secret, so it is not repeated.
    assert "bad" not in str(excinfo.value)


# --- failed-login limit under concurrency -------------------------------------------------


def test_concurrent_bad_keys_cannot_exceed_the_failed_login_limit(
    make_app: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_at: list[str | None] = []
    real = KeyAuthenticator.authenticate

    def slow(self: KeyAuthenticator, presented: str | None) -> str | None:
        looked_at.append(presented)
        time.sleep(0.02)  # widen the gap between "allowed to try" and "counted as failed"
        return real(self, presented)

    monkeypatch.setattr(KeyAuthenticator, "authenticate", slow)
    codes: list[int] = []
    with TestClient(make_app(auth_failure_limit=3)) as client:

        def guess(number: int) -> None:
            response = client.get(
                "/v1/usage", headers={"Authorization": f"Bearer guess-{number}"}
            )
            codes.append(response.status_code)

        threads = [threading.Thread(target=guess, args=(n,)) for n in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    # Before the fix all 20 guesses were checked: each passed the "any allowance left?"
    # test before any of the others had been counted.
    assert len(looked_at) == 3
    assert sorted(codes) == [401] * 3 + [429] * 17


# --- command line -------------------------------------------------------------------------


@pytest.fixture
def no_server(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("llm_gateway.__main__._run_server", lambda *a, **k: calls.append(k))
    for name in (
        "GATEWAY_LOG_LEVEL",
        "GATEWAY_PROVIDER",
        "GATEWAY_HOST",
        "GATEWAY_PORT",
        "GATEWAY_DB_PATH",
        "GATEWAY_TRUSTED_PROXIES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GATEWAY_DB_PATH", ":memory:")
    return calls


@pytest.mark.parametrize("port", ["99999", "-1", "65536"])
def test_port_out_of_range_is_a_usage_error(
    port: str, no_server: list[dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([f"--port={port}"])
    assert excinfo.value.code == 2
    assert "0 to 65535" in capsys.readouterr().err
    assert no_server == []


def test_port_out_of_range_in_the_environment_is_a_usage_error(
    no_server: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GATEWAY_PORT", "70000")
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    assert "0 to 65535" in capsys.readouterr().err


def test_unusable_database_path_is_one_line_and_exit_code_2(
    no_server: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: object,
) -> None:
    monkeypatch.setenv("GATEWAY_DB_PATH", f"{tmp_path}/no-such-folder/usage.db")
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("llm-gateway: configuration error: GATEWAY_DB_PATH")
    assert "Traceback" not in err
    assert no_server == []


def test_missing_anthropic_package_is_one_line_and_exit_code_2(
    no_server: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sys

    monkeypatch.setenv("GATEWAY_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)  # makes ``import anthropic`` fail
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("llm-gateway: configuration error: The 'anthropic' package")
    assert no_server == []


def test_the_server_does_not_let_uvicorn_rewrite_the_client_address(
    no_server: list[dict[str, object]],
) -> None:
    # uvicorn would otherwise believe X-Forwarded-For from 127.0.0.1 on its own,
    # bypassing GATEWAY_TRUSTED_PROXIES.
    main([])
    assert no_server == [{"ready_json": False}]
    assert server_config("127.0.0.1", 0).proxy_headers is False


def test_chat_still_works_after_the_review_fixes(client: TestClient) -> None:
    assert client.post("/v1/chat", json=chat_body(), headers=ALICE).status_code == 200
