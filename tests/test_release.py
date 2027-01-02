"""The release workflow's helper and the workflow files themselves."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

import llm_gateway

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "release_notes.py"
WORKFLOWS = ROOT / ".github" / "workflows"


@pytest.fixture(scope="module")
def notes() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_notes_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def test_version_matches_the_package(notes: ModuleType) -> None:
    assert notes.package_version() == llm_gateway.__version__
    result = run("--version")
    assert (result.returncode, result.stdout.strip()) == (0, llm_gateway.__version__)


def test_notes_are_the_current_changelog_section() -> None:
    result = run()
    assert result.returncode == 0
    assert "**A stream is no longer silent for minutes while the model thinks.**" in result.stdout
    assert not result.stdout.startswith("## ")
    # Nothing from the previous release leaks in.
    assert "## 0.4.4" not in result.stdout and "hung up before the first event" not in result.stdout


def test_section_extraction(notes: ModuleType) -> None:
    changelog = "# Changelog\r\n\r\n## 1.2.0 - 2026-01-02\r\n\r\n- new\r\n\r\n## 1.1.0\r\n\r\n- old\r\n"
    assert notes.changelog_section(changelog, "1.2.0") == "- new\n"
    assert notes.changelog_section(changelog, "1.1.0") == "- old\n"
    assert notes.changelog_section(changelog, "1.2") is None
    assert notes.changelog_section(changelog, "9.9.9") is None


def test_unknown_arguments_are_a_usage_error() -> None:
    assert run("--frobnicate").returncode == 2


def test_changelog_section_is_closed_with_a_date() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    pattern = rf"^## {re.escape(llm_gateway.__version__)} - \d{{4}}-\d{{2}}-\d{{2}}$"
    assert re.search(pattern, changelog, flags=re.MULTILINE)


def test_release_workflow_shape() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert 'tags: ["v*"]' in text
    # Read-only by default; write access on the one job that publishes.
    assert text.count("contents: write") == 1
    assert "permissions:\n  contents: read" in text
    for needed in ("python -m build", "twine check dist/*", "gh release create", "--notes-file"):
        assert needed in text
    assert "pypi" not in text.lower().replace("nothing is uploaded to pypi", "")


def test_tests_workflow_keeps_what_round_3_asked_for() -> None:
    text = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")
    assert "pytest-github-actions-annotate-failures" in text
    assert '".[dev,anthropic]"' in text
    assert "if: runner.os == 'Linux'" in text
    for job in ("docker:", "anthropic-sdk:", "lint:", "types:", "build:"):
        assert job in text


def test_a_release_waits_for_the_tests() -> None:
    workflows = ROOT / ".github" / "workflows"
    release = (workflows / "release.yml").read_text(encoding="utf-8")
    tests = (workflows / "tests.yml").read_text(encoding="utf-8")
    assert "  workflow_call:" in tests
    assert "  tests:\n    uses: ./.github/workflows/tests.yml\n" in release
    assert "  release:\n    needs: tests " in release
