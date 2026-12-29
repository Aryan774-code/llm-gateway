"""The documentation is checked against the code.

The ``$ curl`` examples in the README and the tutorial are replayed, in order,
against an application built from the ``export`` lines of the same page, and
the answers are compared with what the page shows.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import llm_gateway
from llm_gateway.__main__ import build_parser, subcommand_parsers
from llm_gateway.app import create_app
from llm_gateway.config import VARIABLES, Settings

from .conftest import FakeClock

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
TUTORIAL = ROOT / "docs" / "tutorial.md"
REFERENCE = ROOT / "docs" / "reference.md"
DOCS = [
    README,
    TUTORIAL,
    REFERENCE,
    ROOT / "docs" / "troubleshooting.md",
    ROOT / "docs" / "integration.md",
    ROOT / "docs" / "claude-base-url.md",
    ROOT / "SECURITY.md",
    ROOT / "CONTRIBUTING.md",
]
_HEX_ID = re.compile(r"\b[0-9a-f]{32}\b")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@dataclass
class Example:
    command: str
    output: list[str] = field(default_factory=list)


def examples(text: str) -> list[Example]:
    """Every ``$ curl`` command inside a code fence, with the lines shown under it."""
    found: list[Example] = []
    current: Example | None = None
    in_fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
            current = None
            continue
        if not in_fence:
            continue
        if line.startswith("$ "):
            current = None
            if line.startswith("$ curl "):
                current = Example(line[2:])
                found.append(current)
        elif current is not None:
            current.output.append(line)
    return found


def exports(text: str) -> dict[str, str]:
    """``export NAME="value"`` lines up to the first ``llm-gateway`` start command."""
    env: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("llm-gateway"):
            break
        match = re.match(r"export (\w+)=(.*)$", line)
        if match:
            env[match.group(1)] = shlex.split(match.group(2), comments=True)[0]
    return env


def send(client: TestClient, command: str):  # type: ignore[no-untyped-def]
    """Translate the subset of curl the docs use into a test-client call."""
    command, _, pipe = command.partition(" | ")
    args = shlex.split(command)[1:]
    method, url, data, headers, show_headers = "GET", "", None, {}, False
    while args:
        arg = args.pop(0)
        if arg == "-s":
            continue
        if arg == "-i":
            show_headers = True
        elif arg == "-X":
            method = args.pop(0)
        elif arg == "-H":
            name, _, value = args.pop(0).partition(":")
            headers[name.strip()] = value.strip()
        elif arg == "-d":
            data = args.pop(0)
        elif arg.startswith("-"):
            raise AssertionError(f"the docs test does not understand curl option {arg}")
        else:
            url = arg
    assert url.startswith("http://127.0.0.1:8765/"), url
    path = url.removeprefix("http://127.0.0.1:8765")
    response = client.request(method, path, content=data, headers=headers)
    return response, show_headers, bool(pipe)


def normalise(value: object) -> object:
    return json.loads(_HEX_ID.sub("<id>", json.dumps(value)))


@pytest.mark.parametrize("page", [README, TUTORIAL], ids=["README", "tutorial"])
def test_curl_examples_give_the_output_shown(page: Path) -> None:
    text = read(page)
    env = {**exports(text), "GATEWAY_DB_PATH": ":memory:", "GATEWAY_LOG_LEVEL": "CRITICAL"}
    assert "GATEWAY_API_KEYS" in env
    found = examples(text)
    assert len(found) >= 4
    # Time stands still, so Retry-After and the rate-limit counts are exact.
    wall = datetime(2026, 12, 29, 12, 0, tzinfo=UTC).timestamp()
    app = create_app(Settings.from_env(env), clock=FakeClock(), wall_clock=lambda: wall)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for example in found:
            response, show_headers, filtered = send(client, example.command)
            shown = [line for line in example.output if line.strip()]
            assert shown, f"no output shown for: {example.command}"
            if show_headers:
                status = shown.pop(0)
                assert status.split()[1] == str(response.status_code), example.command
                while ":" in shown[0] and not shown[0].startswith(("{", "[")):
                    name, _, value = shown.pop(0).partition(":")
                    actual = response.headers[name]
                    if name == "x-request-id":
                        assert _HEX_ID.fullmatch(value.strip()) and _HEX_ID.fullmatch(actual)
                    else:
                        assert actual == value.strip(), (example.command, name)
            if filtered:
                # A grep of a text answer: every line shown must be in the answer.
                missing = [line for line in shown if line not in response.text.splitlines()]
                assert missing == [], example.command
            else:
                assert len(shown) == 1, example.command
                assert normalise(response.json()) == normalise(json.loads(shown[0])), (
                    example.command
                )


def test_versions_in_the_docs_are_the_current_one() -> None:
    version = llm_gateway.__version__
    for page in DOCS:
        text = read(page)
        for found in re.findall(r'"version":"([^"]+)"', text):
            assert found == version, page.name
        for found in re.findall(r"llm_gateway-(\d+\.\d+\.\d+)", text):
            assert found == version, page.name
        for found in re.findall(r"^llm-gateway (\d+\.\d+\.\d+)$", text, flags=re.MULTILINE):
            assert found == version, page.name
    assert f"## {version} - " in read(ROOT / "CHANGELOG.md")


def test_readme_links_to_every_document_and_stays_short() -> None:
    text = read(README)
    for target in (
        "docs/tutorial.md",
        "docs/reference.md",
        "docs/troubleshooting.md",
        "docs/integration.md",
        "docs/claude-base-url.md",
        "SECURITY.md",
        "CONTRIBUTING.md",
    ):
        assert f"]({target}" in text, target
        assert (ROOT / target).is_file()
    assert len(text.splitlines()) <= 330
    assert "releases" in text and "Do not `pip install llm-gateway` by name" in text
    assert "## Stability" in text and "0.4.x" in text
    assert "tested against local stubs only" in " ".join(text.split())


def test_relative_links_and_anchors_resolve() -> None:
    def anchors(text: str) -> set[str]:
        found = set()
        for heading in re.findall(r"^#+ (.+)$", text, flags=re.MULTILINE):
            slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
            found.add(slug)
        return found

    for page in DOCS:
        for target in re.findall(r"\]\(([^)]+)\)", read(page)):
            if target.startswith(("http://", "https://")):
                continue
            path, _, anchor = target.partition("#")
            linked = (page.parent / path).resolve() if path else page
            assert linked.is_file(), f"{page.name}: {target}"
            if anchor:
                assert anchor in anchors(read(linked)), f"{page.name}: {target}"


def test_every_command_line_option_is_in_the_reference() -> None:
    reference = read(REFERENCE)
    parser = build_parser()
    commands = subcommand_parsers(parser)
    assert set(commands) == {"check", "usage"}
    for name, command in {"": parser, **commands}.items():
        if name:
            assert f"| `{name}` |" in reference, f"command {name} has no row in the reference"
        for action in command._actions:
            for option in action.option_strings:
                assert f"`{option}" in reference, f"{option} is missing from docs/reference.md"


def test_the_integration_page_covers_every_command_endpoint_and_exit_code() -> None:
    from llm_gateway.__main__ import ENDPOINTS, EXIT_INPUT, EXIT_OK, EXIT_USAGE

    page = read(ROOT / "docs" / "integration.md")
    for name, command in subcommand_parsers(build_parser()).items():
        assert f"llm-gateway {name}" in page, name
        for action in command._actions:
            for option in action.option_strings:
                if option not in ("-h", "--help"):
                    assert option in page, f"{name} {option} is missing from the integration page"
    for endpoint in ENDPOINTS:
        if endpoint != "/metrics":
            assert f"{endpoint}`" in page, endpoint
    for code in (EXIT_OK, EXIT_INPUT, EXIT_USAGE):
        assert f"| `{code}` |" in page


def test_the_base_url_page_names_every_sibling_tool_and_the_setting() -> None:
    page = read(ROOT / "docs" / "claude-base-url.md")
    for tool in ("docuquery-rag", "llm-eval-bench", "mini-agent", "inbox-triage"):
        assert f"| `{tool}` |" in page, tool
    assert page.count("ANTHROPIC_BASE_URL") >= 6
    assert "only been run against local stand-ins" in page


def test_every_load_script_option_is_in_the_reference() -> None:
    spec = importlib.util.spec_from_file_location("loadtest_for_docs", ROOT / "scripts/loadtest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reference = read(REFERENCE)
    for action in module.build_parser()._actions:
        for option in action.option_strings:
            if option not in ("-h", "--help"):
                assert f"`{option}`" in reference, f"{option} is missing from docs/reference.md"


def test_every_setting_is_in_the_reference_and_the_example_file() -> None:
    reference = read(REFERENCE)
    example = read(ROOT / ".env.example")
    for name in (*VARIABLES, "GATEWAY_HOST", "GATEWAY_PORT"):
        assert f"| `{name}` |" in reference, f"{name} has no row in docs/reference.md"
        assert name in example, f"{name} is missing from .env.example"


def test_the_reference_documents_no_setting_that_does_not_exist() -> None:
    known = {*VARIABLES, "GATEWAY_HOST", "GATEWAY_PORT"}
    for page in DOCS:
        for name in re.findall(r"\b(?:GATEWAY_[A-Z_]+[A-Z]|ANTHROPIC_API_KEY)\b", read(page)):
            assert name in known, f"{page.name} mentions unknown setting {name}"


def test_every_variable_the_code_reads_is_declared() -> None:
    # VARIABLES drives the text check in Settings.from_env and the docs tests above.
    source = read(ROOT / "src" / "llm_gateway" / "config.py")
    read_by_code = set(re.findall(r'"((?:GATEWAY|ANTHROPIC)_[A-Z_]+)"', source))
    assert read_by_code == set(VARIABLES)
