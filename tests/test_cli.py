"""Tests for the command line: ``llm-gateway`` and ``python -m llm_gateway``."""

from __future__ import annotations

import subprocess
import sys
from importlib import metadata, resources

import pytest

import llm_gateway
from llm_gateway.__main__ import main


def test_python_dash_m_prints_the_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "llm_gateway", "--version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"llm-gateway {llm_gateway.__version__}"


def test_installed_metadata_matches_the_package_version() -> None:
    # pyproject.toml reads the version from the package, so the two cannot drift.
    assert metadata.version("llm-gateway") == llm_gateway.__version__


def test_package_ships_a_py_typed_marker() -> None:
    assert resources.files("llm_gateway").joinpath("py.typed").is_file()


def test_bad_configuration_is_one_line_and_exit_code_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[object] = []
    monkeypatch.setattr("llm_gateway.__main__._run_server", lambda *a, **k: started.append(a))
    monkeypatch.setenv("GATEWAY_LOG_LEVEL", "LOUD")
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("llm-gateway: configuration error: GATEWAY_LOG_LEVEL")
    assert "Traceback" not in err
    assert started == []


def test_good_configuration_starts_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr("llm_gateway.__main__._run_server", lambda *a, **k: calls.append((a, k)))
    for name in ("GATEWAY_LOG_LEVEL", "GATEWAY_PROVIDER", "GATEWAY_HOST", "GATEWAY_PORT"):
        monkeypatch.delenv(name, raising=False)
    main(["--port", "9001"])
    assert calls == [(("127.0.0.1", 9001), {"ready_json": False})]


# --- commands -------------------------------------------------------------------


def _run(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    return int(excinfo.value.code or 0)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import os

    for name in list(os.environ):
        if name.startswith(("GATEWAY_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GATEWAY_DB_PATH", str(tmp_path / "usage.db"))
    monkeypatch.setenv("GATEWAY_API_KEYS", "bob:bob-secret-xyz,alice:alice-secret-xyz")
    # Starting the server would be a bug in every test below.
    monkeypatch.setattr("llm_gateway.__main__._run_server", lambda *a, **k: 1 / 0)


def test_check_reports_the_configuration_without_starting(
    clean_env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    assert _run(["--host", "0.0.0.0", "--port", "9", "check", "--json"]) == 0
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["ok"] is True and (report["host"], report["port"]) == ("0.0.0.0", 9)
    assert report["clients"] == ["alice", "bob"]
    assert "/v1/messages" in report["endpoints"]
    assert "secret" not in out.out + out.err

    assert _run(["check"]) == 0
    text = capsys.readouterr().out
    assert "the configuration is usable" in text and "secret" not in text


def test_check_fails_with_exit_code_2_and_json_on_stdout(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    monkeypatch.setenv("GATEWAY_RATE_LIMIT_CAPACITY", "many")
    assert _run(["check", "--json"]) == 2
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["ok"] is False and "GATEWAY_RATE_LIMIT_CAPACITY" in report["error"]
    assert out.err.startswith("llm-gateway: configuration error: ")
    assert _run(["check"]) == 2
    assert capsys.readouterr().out == ""


def test_check_never_prints_a_key_even_in_an_error(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secrets = ("alice-secret-xyz", "bare-secret-value", "metrics-token-secret", "sk-upstream-secret")
    monkeypatch.setenv("GATEWAY_METRICS_TOKEN", "metrics-token-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-upstream-secret")
    # A key list that is wrong in the way most likely to quote a secret, and
    # one that works, with a key that has no name.
    for keys, code in (
        ("alice:alice-secret-xyz,bob:alice-secret-xyz", 2),
        ("alice:alice-secret-xyz,bare-secret-value", 0),
    ):
        monkeypatch.setenv("GATEWAY_API_KEYS", keys)
        for argv in (["check", "--json"], ["check"]):
            assert _run(argv) == code
            out = capsys.readouterr()
            for secret in secrets:
                assert secret not in out.out + out.err, secret


def test_usage_command_reads_what_the_gateway_wrote(
    clean_env: None, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:  # type: ignore[no-untyped-def]
    import json

    from fastapi.testclient import TestClient

    from llm_gateway import Settings, create_app

    app = create_app(Settings.from_env())
    with TestClient(app) as http:
        body = {"messages": [{"role": "user", "content": "hello there"}]}
        for key in ("alice-secret-xyz", "alice-secret-xyz", "bob-secret-xyz"):
            assert http.post("/v1/chat", json=body, headers={"x-api-key": key}).status_code == 200
        # Read while the gateway still has the file open.
        assert _run(["usage", "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
    app.state.usage_store.close()
    assert [c["client"] for c in report["clients"]] == ["alice", "bob"]
    assert report["clients"][0]["requests"] == 2 and report["clients"][0]["cache_hits"] == 1
    assert report["totals"] == {
        "requests": 3, "cache_hits": 1, "input_tokens": 4, "output_tokens": 10,
    }
    assert report["database"] == str(tmp_path / "usage.db")

    assert _run(["usage", "--client", "bob", "--since", "2026-01-01T00:00:00+00:00"]) == 0
    table = capsys.readouterr().out
    assert "bob" in table and "alice" not in table

    assert _run(["usage", "--json", "--since", "2999-01-01"]) == 0
    assert json.loads(capsys.readouterr().out)["clients"] == []
    assert _run(["usage", "--since", "2999-01-01"]) == 0
    assert capsys.readouterr().out.splitlines()[1].split() == ["TOTAL", "0", "0", "0", "0"]
    # An offset is turned into UTC in the report.
    assert _run(["usage", "--json", "--since", "2026-12-01T09:30:00+02:00"]) == 0
    assert json.loads(capsys.readouterr().out)["since"] == "2026-12-01T07:30:00+00:00"


CLIENT = "\u65e5\u672c \u2713"


@pytest.fixture
def run_program(tmp_path):  # type: ignore[no-untyped-def]
    """Run a command in a process of its own, with a client whose name is not in any code page."""
    import os

    from llm_gateway.usage import UsageStore

    store = UsageStore(str(tmp_path / "usage.db"))
    store.record(request_id="r", client=CLIENT, provider="mock", model="mock-1",
                 input_tokens=3, output_tokens=4, cached=False)  # fmt: skip
    store.close()
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("GATEWAY_", "ANTHROPIC_")) and name not in ("PYTHONUTF8", "PYTHONIOENCODING")
    }
    env |= {"GATEWAY_DB_PATH": str(tmp_path / "usage.db"), "GATEWAY_API_KEYS": f"{CLIENT}:a-secret"}

    def run(*argv: str, **variables: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([sys.executable, "-m", "llm_gateway", *argv], env={**env, **variables},
                              capture_output=True, timeout=60, check=False)  # fmt: skip

    return run


@pytest.mark.parametrize("command", ["usage", "check"])
def test_any_client_name_can_be_printed_to_a_file_or_a_pipe(run_program, command: str) -> None:  # type: ignore[no-untyped-def]
    result = run_program(command)
    assert (result.returncode, result.stderr) == (0, b"")
    assert CLIENT in result.stdout.decode("utf-8")


def test_an_encoding_that_was_asked_for_is_used(run_program) -> None:  # type: ignore[no-untyped-def]
    result = run_program("usage", PYTHONIOENCODING="latin-1")
    assert (result.returncode, result.stderr) == (0, b"")
    assert b"?? ?" in result.stdout


def test_usage_command_input_errors_are_exit_code_1(
    clean_env: None, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:  # type: ignore[no-untyped-def]
    assert _run(["usage", "--json"]) == 1  # GATEWAY_DB_PATH names a file that is not there
    out = capsys.readouterr()
    assert out.out == "" and "usage.db" in out.err
    assert not (tmp_path / "usage.db").exists()

    other = tmp_path / "other.db"
    import sqlite3

    with sqlite3.connect(other) as connection:
        connection.execute("CREATE TABLE unrelated (x)")
    connection.close()
    assert _run(["usage", "--db", str(other)]) == 1
    assert "not a usage database" in capsys.readouterr().err

    assert _run(["usage", "--db", str(tmp_path)]) == 1  # a folder
    assert capsys.readouterr().out == ""

    assert _run(["usage", "--since", "soon"]) == 2
    assert _run(["usage", "--db", ":memory:"]) == 1
