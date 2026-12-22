"""Real-world corpus: StackDoctor on captured open-source Compose projects.

The captures in tests/corpus/<source>/<project>/ are sanitized
`docker compose config` output (see tests/corpus/README.md). These tests need
no Docker: they parse each capture, validate it, and require exactly the
reviewed findings in expected.json (docs/corpus-review.md). The live
counterpart, `scripts/corpus.py run`, runs the real CLI on the checkouts.
"""

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from stackdoctor.cli import format_project, format_report
from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.validation import validate_project

CORPUS = Path(__file__).parent / "corpus"
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_CORPUS_\d+")
CAPTURES = sorted(path.parent for path in CORPUS.glob("*/*/config.json"))


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_every_manifest_project_is_captured() -> None:
    manifest = tomllib.loads((CORPUS / "manifest.toml").read_text(encoding="utf-8"))
    listed = {
        (source, project)
        for source, spec in manifest["source"].items()
        for project in spec["projects"]
    }

    assert listed == {(path.parent.name, path.name) for path in CAPTURES}
    assert len(listed) >= 39


@pytest.mark.parametrize("capture", CAPTURES, ids=lambda p: p.name)
def test_capture_yields_the_reviewed_findings(capture: Path) -> None:
    report = validate_project(parse_compose_config(load(capture / "config.json")))
    expected = load(capture / "expected.json")

    check_report(report)
    assert [
        {
            "rule_id": f.rule_id,
            "severity": f.severity.value,
            "service": f.service,
            "evidence": [list(ref.path) for ref in f.evidence],
        }
        for f in report.findings
    ] == expected["findings"]
    assert [
        {"rule_id": u.rule_id, "service": u.service, "variable": u.variable, "reason": u.reason}
        for u in report.unchecked
    ] == expected["unchecked"]


@pytest.mark.parametrize("capture", CAPTURES, ids=lambda p: p.name)
def test_capture_placeholders_never_reach_output(capture: Path) -> None:
    raw = (capture / "config.json").read_text(encoding="utf-8")
    project = parse_compose_config(json.loads(raw))
    report = validate_project(project)
    outputs = (
        project.model_dump_json(),
        report.model_dump_json(),
        format_project(project),
        format_report(report),
    )

    for placeholder in set(SENTINEL.findall(raw)):
        assert not any(placeholder in output for output in outputs), placeholder


def host_paths(config: Any) -> list[str]:
    """Every host-side path in a config: build contexts, bind mounts, file sources."""
    paths: list[str] = []
    for service in config["services"].values():
        build = service.get("build") or {}
        paths += [build["context"]] if "context" in build else []
        paths += [v["source"] for v in service.get("volumes", []) if v.get("type") == "bind"]
    for section in ("secrets", "configs"):
        paths += [spec["file"] for spec in config.get(section, {}).values() if "file" in spec]
    return paths


def test_captures_contain_no_host_paths() -> None:
    found = [path for capture in CAPTURES for path in host_paths(load(capture / "config.json"))]

    assert found, "the corpus should contain host paths to check"
    # Absolute paths written in the project itself (/etc/pihole/) are public;
    # paths from the capturing machine must have been normalized.
    for path in found:
        assert path.startswith("/"), path
        assert not re.match(r"/(Users|home)/(?!user(/|$))", path), path
    assert any(path.startswith("/corpus/") for path in found)
    for capture in CAPTURES:
        assert not re.search(r"[A-Za-z]:\\\\", (capture / "config.json").read_text("utf-8"))
