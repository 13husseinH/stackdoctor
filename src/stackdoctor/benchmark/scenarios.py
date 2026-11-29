"""Benchmark scenarios: a captured Compose project and its answer key.

A scenario is a fixture directory with ``config.json`` (the captured
``docker compose config --format json``) and ``answer.json``, the answer key:

- ``group``: what the scenario tests (see `Group`);
- ``status``: the right verdict, ``problem_found`` or ``no_problem_found``;
- ``baseline``: what ``validate`` alone gets, checked in CI;
- ``bugs``: each bug, with the services it involves, the config paths that
  show it (``paths``: a citation of one of them, or of a value inside one,
  counts) and, for agents that answer in free text, ``terms``: every group
  must appear, and any one word of a group is enough.

Every path must resolve in the scenario's ``config`` evidence item, the
allowlisted and redacted view an agent sees, so every answer can be found
with the tools (`check_scenario`).
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import EvidenceError, config_item, resolve_path
from stackdoctor.models import ComposeProject

ANSWER_FILE = "answer.json"
CONFIG_FILE = "config.json"
# Where the scenarios live, relative to a clone of the repository.
DEFAULT_ROOT = Path("tests") / "fixtures" / "compose"

# rule: a fault a deterministic rule detects. healthy: a correct project.
# decoy: a correct project that looks wrong. no_rule: a fault no rule detects.
# two_bugs: two faults in one project.
Group = Literal["rule", "healthy", "decoy", "no_rule", "two_bugs"]
Verdict = Literal["problem_found", "no_problem_found"]
# What `validate` alone gets: every bug, some, none; or, for a correct
# project, no finding (clean) or a finding anyway (false_alarm).
Baseline = Literal["found", "partial", "missed", "clean", "false_alarm"]
ConfigPath = tuple[str | int, ...]

_HEALTHY_GROUPS = ("healthy", "decoy")


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Bug(_Strict):
    """One fault in a scenario."""

    id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    services: tuple[str, ...] = Field(min_length=1)
    paths: tuple[ConfigPath, ...] = Field(min_length=1)
    terms: tuple[tuple[str, ...], ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if any(not path for path in self.paths):
            raise ValueError("a path must not be empty")
        if any(not group or not all(group) for group in self.terms):
            raise ValueError("every term group needs at least one non-empty term")
        return self


class AnswerKey(_Strict):
    group: Group
    status: Verdict
    baseline: Baseline
    bugs: tuple[Bug, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> Self:
        healthy = self.group in _HEALTHY_GROUPS
        if healthy != (self.status == "no_problem_found"):
            raise ValueError("healthy and decoy scenarios, and only they, have no problem")
        if healthy != (not self.bugs):
            raise ValueError("a scenario has bugs exactly when it has a problem")
        if self.group == "two_bugs" and len(self.bugs) != 2:
            raise ValueError("a two_bugs scenario has two bugs")
        if self.group in ("rule", "no_rule") and len(self.bugs) != 1:
            raise ValueError("a rule or no_rule scenario has one bug")
        if healthy != (self.baseline in ("clean", "false_alarm")):
            raise ValueError("the baseline must fit the expected status")
        ids = [bug.id for bug in self.bugs]
        if len(ids) != len(set(ids)):
            raise ValueError("bug ids must be unique")
        return self


@dataclass(frozen=True)
class Scenario:
    name: str
    directory: Path
    answer: AnswerKey

    @cached_property
    def project(self) -> ComposeProject:
        config = json.loads((self.directory / CONFIG_FILE).read_text(encoding="utf-8"))
        return parse_compose_config(config)


class ScenarioError(ValueError):
    """A scenario is missing, duplicated or has an invalid answer key."""


def load_scenarios(root: Path = DEFAULT_ROOT, names: Sequence[str] | None = None) -> list[Scenario]:
    """Every scenario under ``root`` (a directory with an answer.json), by name.

    Raises:
        ScenarioError: if two scenarios share a name, an answer key is
            invalid, or a requested name does not exist.
    """
    found: dict[str, Scenario] = {}
    for answer_file in sorted(root.rglob(ANSWER_FILE)):
        directory = answer_file.parent
        if directory.name in found:
            raise ScenarioError(f"two scenarios are named {directory.name!r}")
        try:
            answer = AnswerKey.model_validate_json(answer_file.read_text(encoding="utf-8"))
        except ValueError as error:
            raise ScenarioError(f"{answer_file}: {error}") from None
        found[directory.name] = Scenario(directory.name, directory, answer)
    if names is None:
        return [found[name] for name in sorted(found)]
    unknown = [name for name in names if name not in found]
    if unknown:
        raise ScenarioError(f"unknown scenario(s): {', '.join(unknown)}")
    return [found[name] for name in dict.fromkeys(names)]


def check_scenario(scenario: Scenario) -> list[str]:
    """Problems with an answer key that loading cannot see: what an agent can find."""
    project = scenario.project
    data = config_item(project).data
    services = {service.name for service in project.services}
    problems = []
    for bug in scenario.answer.bugs:
        for service in bug.services:
            if service not in services:
                problems.append(f"bug {bug.id}: no service {service!r}")
        for path in bug.paths:
            try:
                resolve_path(data, path)
            except EvidenceError as error:
                problems.append(f"bug {bug.id}: {error}")
    return problems
