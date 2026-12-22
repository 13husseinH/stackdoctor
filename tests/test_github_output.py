"""`stackdoctor validate --github`: annotations, the job summary and their escaping."""

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from stackdoctor import cli, github, rules
from stackdoctor.discovery import RunResult
from stackdoctor.models import Severity
from test_cli_validate import rule_with, use_output

runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"})

# A configuration value that tries to start workflow commands of its own, add
# a link and an image to the summary, and break out of a table cell.
HOSTILE = (
    "x%y\r\n::add-mask::oops\n::set-env name=X::1\n"
    "::stop-commands::guess\n[link](https://evil.example)| ![i](https://evil.example/i.png)"
    "<script>alert(1)</script>"
)


def hostile_config() -> str:
    return json.dumps(
        {"name": "demo", "services": {"api": {"environment": {"DATABASE_URL": HOSTILE}}}}
    )


def invoke(project: Path, *args: str) -> Result:
    return runner.invoke(cli.app, ["validate", str(project), *args])


# --- Escaping -------------------------------------------------------------------------


def test_escape_data_matches_the_actions_toolkit() -> None:
    assert github.escape_data("50%\r\nnext") == "50%25%0D%0Anext"


def test_escape_property_also_escapes_colons_and_commas() -> None:
    assert github.escape_property("a:b,c%\n") == "a%3Ab%2Cc%25%0A"


# --- Annotation file --------------------------------------------------------------------


def test_the_default_compose_file_is_annotated(tmp_path: Path) -> None:
    project = tmp_path / "app"
    project.mkdir()
    (project / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

    assert github.annotation_file(project, [], tmp_path) == "app/compose.yaml"


def test_the_first_given_file_is_annotated(tmp_path: Path) -> None:
    assert (
        github.annotation_file(tmp_path, [Path("ci/compose.ci.yaml"), Path("b.yaml")], tmp_path)
        == "ci/compose.ci.yaml"
    )


def test_no_file_outside_the_workspace_or_when_none_exists(tmp_path: Path) -> None:
    inside = tmp_path / "ws"
    inside.mkdir()
    assert github.annotation_file(tmp_path, [Path("compose.yaml")], inside) is None
    assert github.annotation_file(inside, [], inside) is None


# --- The command --------------------------------------------------------------------------


@pytest.fixture
def in_workspace(monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path) -> Path:
    workspace = basic_compose_dir.parents[2]  # tests/
    monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return workspace


def test_findings_become_annotations(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, in_workspace: Path
) -> None:
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.ERROR, Severity.WARNING),))
    use_output(monkeypatch, RunResult(0, config, ""))

    result = invoke(basic_compose_dir, "--github")

    assert result.exit_code == 1
    lines = result.stdout.splitlines()
    assert lines[0] == (
        "::error file=fixtures/compose/basic/compose.yaml,"
        "title=StackDoctor TEST0 (api)%3A Problem 0::"
        "Something is wrong with api (error).%0AHint: Fix it.%0A"
        "Evidence: services.api.environment.DATABASE_URL = postgres://app:[REDACTED]@db:5432/app"
    )
    assert lines[1].startswith(
        "::warning file=fixtures/compose/basic/compose.yaml,title=StackDoctor TEST1 (api)%3A"
    )
    # Then the text report, with workflow commands turned off around it.
    token = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[2])
    assert token is not None
    assert lines[3] == "Project: stackdoctor-fixture-basic"
    assert lines[-1] == f"::{token.group(1)}::"


def test_a_hostile_value_cannot_start_a_workflow_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.ERROR),))
    use_output(monkeypatch, RunResult(0, hostile_config(), ""))

    result = invoke(tmp_path, "--github")

    lines = result.stdout.splitlines()
    token = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[1])
    assert token is not None
    end = lines.index(f"::{token.group(1)}::")
    # Outside the stopped block, the only workflow commands are StackDoctor's.
    outside = lines[:2] + lines[end:]
    assert [line.split(" ", 1)[0] for line in outside] == [
        "::error",
        "::stop-commands::" + token.group(1),
        f"::{token.group(1)}::",
    ]
    annotation = lines[0]
    assert "\r" not in annotation
    assert "%25y%0D%0A::add-mask::oops%0A::set-env name=X::1" in annotation
    # Even inside the stopped block, the value stays on its own line.
    assert "::add-mask::oops" not in lines
    assert any(r"\n::set-env name=X::1" in line for line in lines[2:end])

    text = summary.read_text(encoding="utf-8")
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    # No link or image: every bracket is escaped.
    assert not re.search(r"(?<!\\)[\[\]]", text)
    assert "\\[link\\](https://evil.example)" in text
    table = [line for line in text.splitlines() if line.startswith("| error")]
    assert len(table) == 1
    assert table[0].count(" | ") == 4  # the "|" in the value did not add a column


def test_the_job_summary_is_written_only_in_actions(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, tmp_path: Path, in_workspace: Path
) -> None:
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    monkeypatch.setattr(rules, "ALL_RULES", ())
    use_output(monkeypatch, RunResult(0, config, ""))

    result = invoke(basic_compose_dir, "--github")

    assert result.exit_code == 0
    assert "::error" not in result.stdout

    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    invoke(basic_compose_dir, "--github")
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("earlier step\n## StackDoctor: `stackdoctor")
    assert text.endswith("No problems found.\n")


def test_summary_lists_each_finding(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, tmp_path: Path, in_workspace: Path
) -> None:
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.ERROR, Severity.WARNING),))
    use_output(monkeypatch, RunResult(0, config, ""))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    invoke(basic_compose_dir, "--github")

    text = summary.read_text(encoding="utf-8")
    assert "Findings: 1 error, 1 warning." in text
    assert (
        "| error | TEST0 | api | **Problem 0**<br>Something is wrong with api (error)."
        "<br>Hint: Fix it. |"
    ) in text
    assert "| warning | TEST1 | api |" in text
    assert "SD_FAKE_SENTINEL" not in text


def test_json_file_is_written_alongside_any_output(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, tmp_path: Path, in_workspace: Path
) -> None:
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.WARNING),))
    use_output(monkeypatch, RunResult(0, config, ""))
    report = tmp_path / "report.json"

    result = invoke(basic_compose_dir, "--github", "--json-file", str(report))

    assert result.exit_code == 0
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert saved["warning_count"] == 1
    assert saved["findings"][0]["rule_id"] == "TEST0"


def test_github_and_json_together_are_refused(basic_compose_dir: Path) -> None:
    result = invoke(basic_compose_dir, "--github", "--json")

    assert result.exit_code == 2
    assert "--json-file" in result.stderr


# --- Connections that couldn't be checked ----------------------------------------------


def write_summary_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environment: dict[str, str]
) -> tuple[Result, str]:
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    services = {"api": {"environment": environment}, "postgres": {}}
    use_output(monkeypatch, RunResult(0, json.dumps({"name": "demo", "services": services}), ""))
    result = invoke(tmp_path, "--github", "--fail-on", "warning")
    return result, summary.read_text(encoding="utf-8")


def test_unchecked_connections_get_one_notice_and_a_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, text = write_summary_for(
        monkeypatch, tmp_path, {"DB_HOST": "postgress", "PUBLIC_URL": "http://localhost:8000"}
    )

    assert result.exit_code == 0
    assert result.stdout.splitlines()[0] == (
        "::notice file=compose.yaml,title=StackDoctor::"
        "2 connections couldn't be checked. See the job summary for the reasons."
    )
    assert result.stdout.count("::notice") == 1
    assert (
        "No problems found in what could be checked. 2 connections couldn't be checked.\n" in text
    )
    assert "| Service | Connection | Why | Evidence |" in text
    assert (
        "| api | DB\\_HOST -&gt; postgress | DB\\_HOST may not be a connection: it has no matching "
        "user or password setting.<br>Hint: Did you mean &quot;postgres&quot;? | "
        "services.api.environment.DB\\_HOST = postgress |" in text
    )


def test_findings_come_before_unchecked_connections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, text = write_summary_for(
        monkeypatch, tmp_path, {"A_URL": "redis://zzzz", "DB_HOST": "postgress"}
    )

    assert result.exit_code == 1
    commands = [line.split(" ")[0] for line in result.stdout.splitlines()[:2]]
    assert commands == ["::error", "::notice"]
    assert "Findings: 1 error, 0 warnings.\n" in text
    assert "1 connection couldn't be checked.\n" in text
    assert text.index("| Severity |") < text.index("| Service | Connection |")


def test_no_notice_when_everything_was_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, text = write_summary_for(monkeypatch, tmp_path, {})

    assert "::notice" not in result.stdout
    assert "Connection |" not in text


def test_a_hostile_unchecked_value_stays_plain_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "SD_FAKE_SENTINEL_UNCHECKED_0802"
    url = f"http://u:{secret}@localhost:3000/|[link](https://evil.example)<script>\n::add-mask::x"

    result, text = write_summary_for(monkeypatch, tmp_path, {"PUBLIC_URL": url})

    lines = result.stdout.splitlines()
    stop = next(i for i, line in enumerate(lines) if line.startswith("::stop-commands::"))
    assert stop == 1  # only the notice comes before the stopped block
    assert lines[0].startswith("::notice ")
    assert "<script>" not in text
    assert not re.search(r"(?<!\\)[\[\]]", text)
    (row,) = [line for line in text.splitlines() if line.startswith("| api")]
    assert row.count(" | ") == 3
    assert secret not in result.output + text
