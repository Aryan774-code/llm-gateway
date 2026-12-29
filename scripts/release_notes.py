"""Print the package version, or its section of CHANGELOG.md, for the release workflow.

    python scripts/release_notes.py --version    # 0.3.0
    python scripts/release_notes.py              # the "## 0.3.0 - ..." section's body

Reads the files directly, so it works before the package is installed. Exits
with status 1 if the changelog has no section for the current version.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def package_version(root: Path = ROOT) -> str:
    """Read ``__version__`` from the package source."""
    source = (root / "src" / "llm_gateway" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', source, flags=re.MULTILINE)
    if match is None:
        raise SystemExit("release_notes: no __version__ in src/llm_gateway/__init__.py")
    return match.group(1)


def changelog_section(changelog: str, version: str) -> str | None:
    """Return the body under ``## <version>``, up to the next ``## `` heading."""
    lines = changelog.replace("\r\n", "\n").split("\n")
    body: list[str] | None = None
    for line in lines:
        if line.startswith("## "):
            if body is not None:
                break
            title = line[3:].strip()
            if title == version or title.startswith(f"{version} "):
                body = []
        elif body is not None:
            body.append(line)
    if body is None:
        return None
    return "\n".join(body).strip() + "\n"


def main(argv: list[str]) -> int:
    version = package_version()
    if argv == ["--version"]:
        print(version)
        return 0
    if argv:
        print("usage: release_notes.py [--version]", file=sys.stderr)
        return 2
    section = changelog_section((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    if not section or not section.strip():
        print(f"release_notes: CHANGELOG.md has no section for {version}", file=sys.stderr)
        return 1
    # The runner's console may not be UTF-8; the notes file must be.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdout.write(section)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
