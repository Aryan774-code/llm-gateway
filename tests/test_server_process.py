"""The real command as a child process: how it says it is ready and how it exits.

Every server here binds ``127.0.0.1``, uses the mock provider and is started on
a port the operating system picks. ``docs/integration.md`` promises exit code 0
for a server that was asked to stop; 0.4.0 ended "killed by SIGTERM" instead.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest

from llm_gateway.__main__ import _run_server, _Server

WINDOWS = sys.platform == "win32"
PAGE = Path(__file__).resolve().parent.parent / "docs" / "integration.md"
posix_only = pytest.mark.skipif(WINDOWS, reason="Windows cannot deliver this signal to a child")


@contextmanager
def gateway(folder: Path, *args: str) -> Iterator[subprocess.Popen[str]]:
    """``llm-gateway --host 127.0.0.1 ARGS`` as a child; killed if the test leaves it running."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GATEWAY_", "ANTHROPIC_"))}
    env |= {"GATEWAY_API_KEYS": "demo:demo-secret-123", "GATEWAY_DB_PATH": str(folder / "u.db")}
    process = subprocess.Popen(
        [sys.executable, "-m", "llm_gateway", "--host", "127.0.0.1", *args],
        cwd=folder,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        # Windows: its own process group, so that Ctrl+Break reaches it and not pytest.
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    # Nothing below can wait for ever: a server that hangs is killed, and the test fails.
    watchdog = threading.Timer(60, process.kill)
    watchdog.start()
    try:
        yield process
    finally:
        watchdog.cancel()
        process.kill()
        process.wait()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def ready_line(process: subprocess.Popen[str]) -> dict[str, Any]:
    """Read stdout up to the ready line, the way the integration page says to."""
    assert process.stdout is not None
    for line in process.stdout:
        payload = json.loads(line)
        if payload.get("ready") is True:
            assert line.isascii() and line.endswith("\n")
            return dict(payload)
    raise AssertionError(f"no ready line; stderr was: {process.communicate()[1]}")


def stop(process: subprocess.Popen[str], how: int) -> tuple[int, str, str]:
    process.send_signal(how)
    out, err = process.communicate(timeout=45)
    return process.returncode, out, err


def test_json_prints_one_ready_line_with_the_port_the_system_chose(tmp_path: Path) -> None:
    with gateway(tmp_path, "--port", "0", "--json") as process:
        ready = ready_line(process)
        assert list(ready) == ["schema_version", "ready", "url", "host", "port", "pid"]
        assert ready["schema_version"] == 1
        assert ready["host"] == "127.0.0.1" and ready["pid"] == process.pid
        assert isinstance(ready["port"], int) and ready["port"] > 0
        assert ready["url"] == f"http://127.0.0.1:{ready['port']}"
        # Listening already: the first request is answered, no polling needed.
        assert httpx2.get(ready["url"] + "/healthz", timeout=10).status_code == 200
        code, out, _ = stop(process, signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)
    assert code == 0
    assert '"ready"' not in out, "the ready line is printed once"


def test_the_ready_line_has_the_documented_shape(tmp_path: Path) -> None:
    documented = json.loads(
        PAGE.read_text(encoding="utf-8").split("<!-- ready-line -->\n```json\n")[1].split("\n```")[0]
    )
    with gateway(tmp_path, "--port", "0", "--json") as process:
        ready = ready_line(process)
    assert list(ready) == list(documented)
    assert {k: type(v) for k, v in ready.items()} == {k: type(v) for k, v in documented.items()}
    assert documented["url"] == f"http://{documented['host']}:{documented['port']}"


@posix_only
@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
def test_a_signal_stops_the_server_cleanly_with_exit_code_0(tmp_path: Path, name: str) -> None:
    with gateway(tmp_path, "--port", "0", "--json") as process:
        ready = ready_line(process)
        answer = httpx2.post(
            ready["url"] + "/v1/chat",
            json={"messages": [{"role": "user", "content": "Hello"}]},
            headers={"Authorization": "Bearer demo-secret-123"},
            timeout=10,
        )
        assert answer.status_code == 200
        code, _, err = stop(process, getattr(signal, name))
    assert "Application shutdown complete" in err
    assert "Traceback" not in err
    # 0.4.0 gave -15 for SIGTERM here: the process was ended by the signal after shutting down.
    assert code == 0
    usage = subprocess.run(
        [sys.executable, "-m", "llm_gateway", "usage", "--json", "--db", str(tmp_path / "u.db")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert json.loads(usage.stdout)["totals"]["requests"] == 1


@pytest.mark.skipif(not WINDOWS, reason="Ctrl+Break exists only on Windows")
def test_ctrl_break_stops_the_server_cleanly_with_exit_code_0(tmp_path: Path) -> None:
    with gateway(tmp_path, "--port", "0", "--json") as process:
        ready_line(process)
        code, _, err = stop(process, signal.CTRL_BREAK_EVENT)
    assert "Application shutdown complete" in err
    assert code == 0


def test_without_json_the_server_prints_no_ready_line(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    with gateway(tmp_path, "--port", str(port)) as process:
        assert process.stderr is not None
        for line in process.stderr:  # uvicorn's own start-up lines
            if "Uvicorn running on" in line:
                break
        else:
            raise AssertionError("the server did not start")
        code, out, _ = stop(process, signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)
    assert code == 0
    assert '"ready"' not in out


def test_a_port_in_use_is_still_uvicorns_exit_code_and_prints_no_ready_line(
    tmp_path: Path,
) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with gateway(tmp_path, "--port", str(taken.getsockname()[1]), "--json") as process:
            out, err = process.communicate(timeout=45)
    assert process.returncode == 3, err
    assert '"ready"' not in out
    assert "Traceback" not in err


def test_json_before_a_command_means_the_same_as_after_it(tmp_path: Path) -> None:
    with gateway(tmp_path, "--json", "check") as process:
        out, _ = process.communicate(timeout=45)
    assert process.returncode == 0
    assert json.loads(out)["ok"] is True and "ready" not in json.loads(out)


def test_outside_the_main_thread_the_server_runs_without_touching_signal_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[bool] = []
    monkeypatch.setattr("llm_gateway.__main__._Server.run", lambda self: ran.append(True))
    before = signal.getsignal(signal.SIGTERM)
    thread = threading.Thread(target=_run_server, args=("127.0.0.1", 0))
    thread.start()
    thread.join(10)
    assert ran == [True]
    # And in the main thread the handler is put back afterwards.
    _run_server("127.0.0.1", 0)
    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.parametrize("when", ["while serving", "before uvicorn has taken over"])
def test_sigterm_in_this_process_ends_the_server_and_returns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], when: str
) -> None:
    # The same path as the child-process tests, but in this process, so that it also
    # runs on Windows, where SIGTERM can be raised inside a process though not sent to one.
    for name in list(os.environ):
        if name.startswith(("GATEWAY_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GATEWAY_DB_PATH", ":memory:")
    servers: list[_Server] = []
    gave_up: list[bool] = []
    real_run = _Server.run

    def give_up() -> None:
        gave_up.append(True)
        servers[0].should_exit = True

    def run(self: _Server) -> None:
        servers.append(self)
        if when == "while serving":
            timers.append(threading.Timer(0.01, wait_then_raise))
            timers[-1].start()
        else:
            signal.raise_signal(signal.SIGTERM)
        real_run(self)

    def wait_then_raise() -> None:
        while not servers[0].started and not gave_up:
            time.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)

    timers = [threading.Timer(30, give_up)]
    timers[0].start()
    monkeypatch.setattr(_Server, "run", run)
    before = signal.getsignal(signal.SIGTERM)
    try:
        _run_server("127.0.0.1", 0, ready_json=True)  # returns: the signal does not end us
    finally:
        for timer in timers:
            timer.cancel()
    assert not gave_up, "the signal did not stop the server"
    assert servers[0].started
    assert signal.getsignal(signal.SIGTERM) is before
    ready = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"ready"' in line]
    assert len(ready) == 1 and ready[0]["pid"] == os.getpid() and ready[0]["port"] > 0
