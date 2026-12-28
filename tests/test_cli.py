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
    monkeypatch.setattr("llm_gateway.__main__.uvicorn.run", lambda *a, **k: started.append(a))
    monkeypatch.setenv("GATEWAY_LOG_LEVEL", "LOUD")
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("llm-gateway: configuration error: GATEWAY_LOG_LEVEL")
    assert "Traceback" not in err
    assert started == []


def test_good_configuration_starts_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("llm_gateway.__main__.uvicorn.run", lambda *a, **k: calls.append(k))
    for name in ("GATEWAY_LOG_LEVEL", "GATEWAY_PROVIDER", "GATEWAY_HOST", "GATEWAY_PORT"):
        monkeypatch.delenv(name, raising=False)
    main(["--port", "9001"])
    assert calls[0]["port"] == 9001
    assert calls[0]["host"] == "127.0.0.1"
