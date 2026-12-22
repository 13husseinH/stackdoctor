"""Run StackDoctor over a corpus of real open-source Compose projects.

The corpus is listed in tests/corpus/manifest.toml: a source repository pinned
to a commit, and the projects inside it. Three commands:

    uv run python scripts/corpus.py fetch     # check out the pinned commit
    uv run python scripts/corpus.py run       # scan + validate every project
    uv run python scripts/corpus.py capture   # refresh the committed captures

``fetch`` clones into .corpus-cache/ (gitignored). ``run`` calls the real CLI
on each checkout and classifies the outcome: ``ok``, ``discovery_failed``
(exit 3) or ``crash`` (a traceback or an exit code StackDoctor does not
define). It also reports findings and unchecked connections that differ from the
committed expected.json. It exits 1 unless every project is ``ok``: a project
that can no longer be read was not checked. ``capture`` writes, per project, a sanitized config.json
and its expected.json into tests/corpus/<source>/<project>/, which the
Docker-free unit tests use.

Sanitizing (see tests/corpus/README.md): absolute paths become
``/corpus/<project>/...``; every value under a sensitive environment key, and
every password in a connection URL, is replaced by an ``SD_FAKE_SENTINEL_CORPUS_``
placeholder (the same value always gets the same placeholder, so equality is
kept); free text StackDoctor does not read (command, entrypoint, healthcheck
test, labels) is passed through `redact_text`. Capture refuses to write a file
that still contains a replaced value, the checkout path or the user's home
directory.

The checkouts are untrusted data: they are only read by `docker compose
config`, which neither builds nor starts anything.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stackdoctor.discovery import parse_compose_config
from stackdoctor.redaction import is_sensitive_key, redact_text
from stackdoctor.validation import validate_project

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "tests" / "corpus" / "manifest.toml"
CAPTURES = REPO_ROOT / "tests" / "corpus"
CACHE = REPO_ROOT / ".corpus-cache"
TIMEOUT_SECONDS = 60
EXIT_DISCOVERY_FAILED = 3

_URL_PASSWORD = re.compile(
    r"(?P<head>\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s/?#:@]*:)(?P<pw>[^\s/?#@]+)@"
)
_FREE_TEXT_FIELDS = ("command", "entrypoint", "labels")


@dataclass(frozen=True)
class Project:
    source: str
    name: str
    path: str
    checkout: Path

    @property
    def directory(self) -> Path:
        return self.checkout / self.path

    @property
    def capture_dir(self) -> Path:
        return CAPTURES / self.source / self.name


@dataclass(frozen=True)
class Source:
    name: str
    repository: str
    commit: str
    license: str
    projects: tuple[Project, ...]


def load_manifest(path: Path = MANIFEST) -> list[Source]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    sources = []
    for name, spec in sorted(data["source"].items()):
        checkout = CACHE / name
        projects = tuple(
            Project(source=name, name=project, path=project, checkout=checkout)
            for project in spec["projects"]
        )
        sources.append(Source(name, spec["repository"], spec["commit"], spec["license"], projects))
    return sources


# --- fetch ---------------------------------------------------------------------------


def fetch(source: Source) -> None:
    checkout = CACHE / source.name
    checkout.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(checkout)]
    if not (checkout / ".git").exists():
        _run([*git, "init", "-q"])
        _run([*git, "remote", "add", "origin", source.repository])
    _run([*git, "fetch", "-q", "--depth", "1", "origin", source.commit])
    _run([*git, "checkout", "-q", "--detach", source.commit])
    head = _run([*git, "rev-parse", "HEAD"]).strip()
    if head != source.commit:
        raise SystemExit(f"{source.name}: checked out {head}, expected {source.commit}")
    print(f"{source.name}: {source.commit}")


# --- capture -------------------------------------------------------------------------


class Sanitizer:
    """Replace secrets and host paths in one project's `docker compose config` JSON."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.replaced: dict[str, str] = {}
        root = str(project.directory.resolve())
        home = str(Path.home())
        # Compose prints native paths; JSON escaping is undone by json.loads.
        # The project directory is checked first: it may be inside the home
        # directory (bind mounts such as ~/data resolve to the home directory).
        self.prefixes = [
            (root, f"/corpus/{project.name}"),
            (root.replace("\\", "/"), f"/corpus/{project.name}"),
            (home, "/home/user"),
            (home.replace("\\", "/"), "/home/user"),
        ]

    def placeholder(self, value: str) -> str:
        if value not in self.replaced:
            self.replaced[value] = f"SD_FAKE_SENTINEL_CORPUS_{len(self.replaced) + 1:03d}"
        return self.replaced[value]

    def path(self, text: str) -> str:
        for prefix, replacement in self.prefixes:
            if prefix in text:
                head, _, tail = text.partition(prefix)
                return head + replacement + tail.replace("\\", "/")
        return text

    def environment_value(self, key: str, value: str) -> str:
        # `*_FILE` variables (POSTGRES_PASSWORD_FILE=/run/secrets/db), and any
        # /run/secrets/ value, hold a path to the secret, not the secret.
        is_path = value.startswith("/run/secrets/") or (
            key.upper().endswith("_FILE") and value.startswith("/")
        )
        if value and is_sensitive_key(key) and not is_path:
            return self.placeholder(value)
        return _URL_PASSWORD.sub(lambda m: m["head"] + self.placeholder(m["pw"]) + "@", value)

    def free_text(self, text: str) -> str:
        # Secrets already known from the environment are replaced literally
        # (pattern matching misses forms such as `sqlcmd -P <password>`).
        for value in sorted(self.replaced, key=len, reverse=True):
            if len(value) >= 4:
                text = text.replace(value, self.replaced[value])
        return redact_text(text)

    def sanitize(self, data: Any) -> Any:
        data = _map_strings(data, self.path)
        services = data.get("services", {}).values()
        for service in services:
            environment = service.get("environment") or {}
            for key, value in environment.items():
                if isinstance(value, str):
                    environment[key] = self.environment_value(key, value)
        for service in services:
            for field in _FREE_TEXT_FIELDS:
                if field in service:
                    service[field] = _map_strings(service[field], self.free_text)
            if isinstance(service.get("healthcheck"), dict) and "test" in service["healthcheck"]:
                service["healthcheck"]["test"] = _map_strings(
                    service["healthcheck"]["test"], self.free_text
                )
        return data

    def check(self, data: Any) -> None:
        # A sample password that equals a non-secret identifier in the same
        # project (gitea-postgres uses "gitea" as user, database and password)
        # cannot be removed without changing that identifier; it is kept.
        identifiers = _identifiers(data)
        strings = list(_strings(data))
        leftovers = [
            value
            for value in self.replaced
            if len(value) >= 4
            and value not in identifiers
            and any(value in string for string in strings)
        ]
        if leftovers:
            raise SystemExit(f"{self.project.name}: a replaced value survived sanitizing")
        markers = [prefix for prefix, _ in self.prefixes] + [str(CACHE)]
        if any(marker in string for marker in markers for string in strings):
            raise SystemExit(f"{self.project.name}: a host path survived sanitizing")


def capture(project: Project) -> None:
    result = _compose_config(project)
    if result.returncode != 0:
        print(f"{project.name}: docker compose config failed; not captured")
        return
    sanitizer = Sanitizer(project)
    data = sanitizer.sanitize(json.loads(result.stdout))
    text = json.dumps(data, indent=2) + "\n"
    sanitizer.check(data)
    project.capture_dir.mkdir(parents=True, exist_ok=True)
    (project.capture_dir / "config.json").write_text(text, encoding="utf-8", newline="\n")
    expected = expected_results(json.loads(text))
    (project.capture_dir / "expected.json").write_text(
        json.dumps(expected, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(
        f"{project.name}: {len(expected['findings'])} finding(s), "
        f"{len(expected['unchecked'])} unchecked"
    )


def expected_results(config: Any) -> dict[str, Any]:
    """Findings and unchecked connections, as the fault fixtures' expected.json."""
    report = validate_project(parse_compose_config(config))
    return {
        "findings": [
            {
                "rule_id": f.rule_id,
                "severity": f.severity.value,
                "service": f.service,
                "evidence": [list(ref.path) for ref in f.evidence],
            }
            for f in report.findings
        ],
        "unchecked": [
            {
                "rule_id": u.rule_id,
                "service": u.service,
                "variable": u.variable,
                "reason": u.reason,
            }
            for u in report.unchecked
        ],
    }


# --- run -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    project: str
    status: str  # ok | discovery_failed | crash | changed
    detail: str = ""


def run(project: Project) -> Outcome:
    for command in (["scan"], ["validate", "--json"]):
        completed = _stackdoctor([*command, str(project.directory)])
        crashed = "Traceback" in completed.stderr or completed.returncode not in (
            0,
            1,
            EXIT_DISCOVERY_FAILED,
        )
        if crashed:
            return Outcome(project.name, "crash", f"{command[0]} exited {completed.returncode}")
        if completed.returncode == EXIT_DISCOVERY_FAILED:
            return Outcome(project.name, "discovery_failed", completed.stderr.strip()[:200])
    report = json.loads(completed.stdout)
    found = _summary(report)
    expected_file = project.capture_dir / "expected.json"
    if not expected_file.exists():
        return Outcome(project.name, "changed", "no committed capture")
    expected = json.loads(expected_file.read_text(encoding="utf-8"))
    wanted = _summary(expected)
    if found != wanted:
        return Outcome(project.name, "changed", f"found {found}, expected {wanted}")
    return Outcome(project.name, "ok", ", ".join(f"{line[0]} {line[2]}" for line in found))


def _summary(results: dict[str, Any]) -> list[tuple[str, ...]]:
    """What must not change: every finding, then every unchecked connection."""
    return [(f["rule_id"], f["severity"], f["service"]) for f in results["findings"]] + [
        (u["rule_id"], "unchecked", u["service"], u["variable"], u["reason"])
        for u in results["unchecked"]
    ]


# --- helpers -------------------------------------------------------------------------


def _identifiers(data: Any) -> set[str]:
    """Service names, image name parts and non-sensitive environment values."""
    found: set[str] = set()
    for name, service in data.get("services", {}).items():
        found.add(name)
        found.update(part for part in re.split(r"[/:@]", service.get("image") or "") if part)
        for key, value in (service.get("environment") or {}).items():
            if isinstance(value, str) and not is_sensitive_key(key):
                found.add(value)
    return found


def _strings(value: Any) -> Iterator[str]:
    """Every string in a JSON-like value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _map_strings(value: Any, function: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return function(value)
    if isinstance(value, dict):
        return {key: _map_strings(item, function) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_strings(item, function) for item in value]
    return value


def _run(args: list[str]) -> str:
    return subprocess.run(
        args, check=True, capture_output=True, encoding="utf-8", timeout=TIMEOUT_SECONDS * 5
    ).stdout


def _compose_config(project: Project) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=project.directory,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def _stackdoctor(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stackdoctor", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
        check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def _projects(sources: list[Source], only: list[str]) -> Iterator[Project]:
    for source in sources:
        for project in source.projects:
            if not only or project.name in only:
                yield project


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["fetch", "run", "capture"])
    parser.add_argument("projects", nargs="*", help="Limit to these project names.")
    args = parser.parse_args()
    sources = load_manifest()

    if args.command == "fetch":
        for source in sources:
            fetch(source)
        return
    if args.command == "capture":
        for project in _projects(sources, args.projects):
            capture(project)
        return

    outcomes = [run(project) for project in _projects(sources, args.projects)]
    for outcome in outcomes:
        print(f"{outcome.status:<17}{outcome.project:<32}{outcome.detail}")
    counts = {s: sum(o.status == s for o in outcomes) for s in ("ok", "discovery_failed")}
    other = len(outcomes) - sum(counts.values())
    print(
        f"\n{len(outcomes)} projects: {counts['ok']} ok, "
        f"{counts['discovery_failed']} discovery failed, {other} crashed or changed"
    )
    sys.exit(0 if outcomes and counts["ok"] == len(outcomes) else 1)


if __name__ == "__main__":
    main()
