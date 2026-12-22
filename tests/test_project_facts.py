"""The version, the description and the limits say the same thing everywhere.

The PyPI page cannot be changed after a release, so a stale example would stay.
"""

import re
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

import stackdoctor
from stackdoctor import cli

ROOT = Path(__file__).parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
SENTENCE = (
    "Finds broken connections between the services of a Docker Compose project. No AI needed."
)
USER_DOCS = [ROOT / "README.md", ROOT / "SECURITY.md", *sorted((ROOT / "docs").glob("*.md"))]
# `stackdoctor@v1.2.3`, `# v1.2.3` after a StackDoctor commit, `stackdoctor-cli[x]==1.2.3`
VERSIONS = re.compile(
    r"13husseinH/stackdoctor@(?:<commit-sha> # )?v(\d[\w.]*\w)"
    r"|stackdoctor-cli(?:\[[\w,]+\])?==(\d[\w.]*\w)"
)


def flat(text: str) -> str:
    return " ".join(text.split())


def test_examples_install_the_current_version() -> None:
    found = {
        (path.name, first or second)
        for path in USER_DOCS
        for first, second in VERSIONS.findall(path.read_text(encoding="utf-8"))
    }

    assert {name for name, _ in found} == {"installation.md", "github-action.md"}
    assert {version for _, version in found} == {PROJECT["version"]}


def test_the_security_policy_names_no_version() -> None:
    assert not re.search(r"\d+\.\d+\.(\d+|x)", (ROOT / "SECURITY.md").read_text(encoding="utf-8"))


def test_one_sentence_describes_the_project() -> None:
    assert PROJECT["description"] == SENTENCE
    assert SENTENCE in (stackdoctor.__doc__ or "")
    help_text = CliRunner().invoke(cli.app, ["--help"], env={"COLUMNS": "300"}).stdout
    assert SENTENCE in flat(help_text)
    assert SENTENCE in (ROOT / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["mcp", "pydantic", "typer"])
def test_dependencies_stop_before_the_next_major_version(name: str) -> None:
    [requirement] = [d for d in PROJECT["dependencies"] if d.startswith(name)]
    assert ",<" in requirement or re.search(r"<\d+,", requirement)


def test_extras_stop_before_the_next_major_version() -> None:
    for extra in PROJECT["optional-dependencies"].values():
        for requirement in extra:
            assert "<" in requirement, requirement


def test_the_help_says_what_live_reads() -> None:
    text = CliRunner().invoke(cli.app, ["validate", "--help"], env={"COLUMNS": "300"}).stdout
    assert "newest log lines of PostgreSQL" in flat(text)


def test_the_mcp_help_names_every_tool() -> None:
    text = CliRunner().invoke(cli.app, ["mcp", "--help"], env={"COLUMNS": "300"}).stdout
    for tool in (
        "discover_compose_project",
        "validate_compose_project",
        "inspect_compose_runtime",
    ):
        assert tool in text
