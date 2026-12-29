"""What broke first in a running project (`stackdoctor why`, experimental).

Read-only and offline: it reads the state and the newest log lines of all of the
project's containers, and tries the host ports of a container that was never started, to
see if another program has them. Then it

1. keeps, per service, the most telling error that is not over yet;
2. follows each error to the service it is about, over the connections in the
   configuration and the host names in the log lines, so that an error that another one
   caused does not count as the first;
3. names the first failure, or says that it is not clear.

Log lines are untrusted text: they are only matched and shown, with secrets hidden and
terminal codes removed. They can still hold a secret that nothing marks as one, so the MCP
server does not offer this.
"""

import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from stackdoctor.dependencies import HostReference, find_host_references, link_names
from stackdoctor.discovery import (
    DEFAULT_TIMEOUT_SECONDS,
    ComposeRunner,
    RunResult,
    subprocess_runner,
)
from stackdoctor.errorlog import clean_text, hide_random, last_useful, read_lines
from stackdoctor.evidence import format_ref
from stackdoctor.live import (
    DEFAULT_BUDGET_SECONDS,
    NOT_IN_TIME,
    TCP_TIMEOUT_SECONDS,
    Clock,
    Connector,
    Container,
    Snapshot,
    blocks,
    docker_is_remote,
    failed,
    failure,
    inspect_containers,
    reachable_address,
    start_hint,
    start_reason,
    tcp_connect,
    time_left,
    was_refused,
    was_stopped,
)
from stackdoctor.models import ComposeProject, Finding, Service
from stackdoctor.postgres import container_ports
from stackdoctor.redaction import KnownSecrets
from stackdoctor.references import similar_name_hint
from stackdoctor.symptoms import (
    CONNECTION_KINDS,
    PROGRAMS,
    TITLES,
    Kind,
    Symptom,
    answers_well,
    client_mistake,
    hosts_named,
    is_per_request,
    listens_on,
    names_a_database,
    program_of,
    programs_named,
    recognize,
    request_path,
    runs_setup_script,
    says_data_is_ready,
    says_it_gave_up,
    says_it_retries,
    says_it_works,
    says_script_is_missing,
    says_setup_is_done,
    setup_error,
)
from stackdoctor.validation import validate_project

LOG_LINES = 1000
FIRST_LINES = 3000  # per stream, when the setup of a server is looked for
FULL_LOG = 990  # nearly: empty lines are left out
MAX_OUTPUT_LINES = 40
MAX_CANDIDATES = 3
MAX_PORT_CHECKS = 10
# A restarted container that has run for less than this may stop again.
LOOP_SECONDS = 30
LOOP_RESTARTS = 3
# "Listening" this soon after an error is only the rest of the start.
SAME_MOMENT = timedelta(seconds=1)
QUIET_SECONDS = 30
# An error without a clear meaning counts only if it is repeated or among the last lines.
OFTEN = 3
LAST_LINES = 10
# How many different errors of one log are compared with the lines after them.
MAX_ERRORS = 50
# A server runs its setup scripts in this time after its container was made.
SETUP_TIME = timedelta(minutes=5)
_NOT_STARTED = "Docker could not start it"
_NEVER_STARTED = "it was never started"
_SETUP_FAILED = "a setup script failed when it first started"
_ONLY_ITSELF = "it listens only inside its own container"
_DATABASES = frozenset({"postgres", "mysql", "mongo", "sqlserver"})
_OPTIONAL_WORDS = re.compile(r"update|telemetry|geoip|optional|disabled|skipp", re.IGNORECASE)
_LOOPBACK = re.compile(r"localhost|127(?:\.\d+){3}|::1|0\.0\.0\.0")
_IP = re.compile(r"\d+(?:\.\d+){3}|[0-9a-f:]*:[0-9a-f:]+")


@dataclass(frozen=True)
class LogLine:
    time: datetime | None
    text: str  # secrets hidden, but not ready to be shown


@dataclass
class ErrorSeen:
    """One kind of error in one log, with all its occurrences."""

    symptom: Symptom
    text: str
    first: int
    last: int
    count: int
    since: datetime | None  # also in earlier runs of the container
    hosts: Sequence[tuple[str, int | None]]
    certainty: int = 0  # as in `Failure`
    until: datetime | None = None  # the newest one


@dataclass
class Failure:
    """What is wrong with one service."""

    service: str
    state: str | None  # what Docker says, if it is not simply running
    # 3: it is down, or says exactly what is wrong; 2: it says less; 1: some error
    certainty: int
    error: ErrorSeen | None = None
    line: str | None = None  # ready to be shown
    more: list[str] = field(default_factory=list)  # as well
    since: datetime | None = None
    seen_in: str | None = None  # another service whose log has the line
    host: str | None = None
    port: int | None = None
    about: str | None = None  # the service that the error is about
    client: str | None = None  # the service that this one fails to serve

    @property
    def kind(self) -> Kind | None:
        return self.error.symptom.kind if self.error else None


Outcome = Literal["not_running", "nothing_found", "likely", "unclear"]


@dataclass
class Explanation:
    """The answer, ready to be formatted. All texts are redacted."""

    project: str
    outcome: Outcome
    containers: Counter[str] = field(default_factory=Counter)
    first: list[Failure] = field(default_factory=list)
    affected: list[tuple[str, str]] = field(default_factory=list)
    others: list[Failure] = field(default_factory=list)
    explanation: str | None = None
    settings: list[str] = field(default_factory=list)
    hint: str | None = None
    not_checked: list[str] = field(default_factory=list)


def explain(
    project: ComposeProject,
    *,
    runner: ComposeRunner = subprocess_runner,
    clock: Clock = lambda: datetime.now(UTC),
    connect: Connector = tcp_connect,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    budget: float = DEFAULT_BUDGET_SECONDS,
) -> Explanation:
    """Find the likely first failure in the running project.

    Raises:
        LiveUnavailableError: if Docker cannot be reached or answers unexpectedly.
    """
    deadline = time.monotonic() + budget
    snapshot = inspect_containers(
        project, runner=runner, clock=clock, timeout=timeout, deadline=deadline
    )
    if not snapshot.containers:
        notes = [clean_text(note, project.known_secrets) for note in _unknown_containers(snapshot)]
        return Explanation(project.name, "not_running", not_checked=notes)
    logs = _read_logs(project, snapshot, runner=runner, timeout=timeout, deadline=deadline)
    busy = _busy_ports(
        project, snapshot, runner=runner, connect=connect, timeout=timeout, deadline=deadline
    )

    def first_lines(container: Container) -> list[LogLine]:
        return _first_lines(project, container, runner=runner, timeout=timeout, deadline=deadline)

    analysis = _Analysis(project, snapshot, logs, busy, first_lines, clock(), deadline)
    return _cleaned(analysis.explanation(), project.known_secrets)


def _cleaned(result: Explanation, secrets: KnownSecrets) -> Explanation:
    """Hide secrets in everything that is shown, not only in the log lines."""

    def clean(text: str) -> str:
        return clean_text(text, secrets)

    result.affected = [(clean(name), clean(why)) for name, why in result.affected]
    result.explanation = clean(result.explanation) if result.explanation else None
    result.settings = [clean(setting) for setting in result.settings]
    result.hint = clean(result.hint) if result.hint else None
    result.not_checked = [clean(note) for note in result.not_checked]
    return result


def _read_logs(
    project: ComposeProject,
    snapshot: Snapshot,
    *,
    runner: ComposeRunner,
    timeout: float,
    deadline: float,
) -> dict[str, list[LogLine]]:
    """The newest log lines per container ID."""
    logs: dict[str, list[LogLine]] = {}
    for container in (*snapshot.containers.values(), *snapshot.copies):
        name = container.service
        if time.monotonic() > deadline:
            snapshot.complete = False
            snapshot.unread_logs.setdefault(name, "there was no time left")
            continue
        args = ["docker", "logs", "--timestamps", "--tail", str(LOG_LINES), container.id]
        try:
            result = runner(args, cwd=Path.cwd(), timeout=time_left(deadline, timeout))
        except subprocess.TimeoutExpired:
            snapshot.unread_logs[name] = NOT_IN_TIME
            continue
        if result.returncode != 0:
            snapshot.unread_logs[name] = failure(result, project.known_secrets)
            continue
        logs[container.id] = _lines(result, project.known_secrets)
    return logs


def _lines(result: RunResult, secrets: KnownSecrets) -> list[LogLine]:
    return [
        LogLine(_time(stamp), text)
        for stamp, text in read_lines(result.stdout, result.stderr, secrets)
        if text.strip()
    ]


def _first_lines(
    project: ComposeProject,
    container: Container,
    *,
    runner: ComposeRunner,
    timeout: float,
    deadline: float,
) -> list[LogLine]:
    """What a container wrote soon after it was made, or nothing if Docker cannot say."""
    created = _time(container.created)
    if created is None or time.monotonic() > deadline:
        return []
    until = (created + SETUP_TIME).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Not with `--tail`: Docker would take the newest lines first, and then leave them out.
    args = ["docker", "logs", "--timestamps", "--until", until]
    try:
        result = runner([*args, container.id], cwd=Path.cwd(), timeout=time_left(deadline, timeout))
    except subprocess.TimeoutExpired:
        return []
    if result.returncode != 0:
        return []
    out, err = (
        "\n".join(stream.split("\n", FIRST_LINES)[:FIRST_LINES])
        for stream in (result.stdout, result.stderr)
    )
    return _lines(RunResult(0, out, err), project.known_secrets)


def _busy_ports(
    project: ComposeProject,
    snapshot: Snapshot,
    *,
    runner: ComposeRunner,
    connect: Connector,
    timeout: float,
    deadline: float,
) -> dict[str, str]:
    """Services that never started and whose host port something else uses: `address:port`.

    Docker Desktop keeps no reason when a port is in use. If the port answers although
    this container never ran, another program has it.
    """
    waiting = [
        service
        for service in project.services
        if (container := snapshot.containers.get(service.name))
        and container.status == "created"
        and not was_refused(container)
        and not any(blocks(dependency, snapshot) for dependency in service.depends_on)
    ]
    ports = [
        (service.name, reachable_address(port.host_ip or ""), int(port.published))
        for service in waiting
        for port in service.ports
        if port.protocol == "tcp"
        and port.published
        and port.published.isdecimal()
        # Another address may belong to another computer.
        and reachable_address(port.host_ip or "") in ("127.0.0.1", "::1")
    ][:MAX_PORT_CHECKS]
    if not ports or docker_is_remote(runner, time_left(deadline, timeout)):
        return {}
    busy: dict[str, str] = {}
    for name, address, port in ports:
        if name in busy or time.monotonic() > deadline:
            continue
        if connect(address, port, time_left(deadline, TCP_TIMEOUT_SECONDS)) in ("open", "closed"):
            busy[name] = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
    return busy


def _time(stamp: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class _Analysis:
    """Everything known about one project at one moment."""

    def __init__(
        self,
        project: ComposeProject,
        snapshot: Snapshot,
        logs: dict[str, list[LogLine]],
        busy_ports: dict[str, str],
        first_lines: Callable[[Container], list[LogLine]],
        now: datetime,
        deadline: float,
    ) -> None:
        self.project = project
        self.snapshot = snapshot
        self.logs = logs
        self.busy_ports = busy_ports
        self.first_lines = first_lines
        self.now = now
        self.deadline = deadline
        self.services = {service.name: service for service in project.services}
        self.references = find_host_references(project.services)
        self.needs = self._needs()
        self.programs = {name: self._program(service) for name, service in self.services.items()}
        self.names = self._names()
        self.notes: list[str] = []
        self.client_lines: dict[str, list[ErrorSeen]] = {}
        # What is wrong in a server, found because of an error in one of its clients.
        self.blamed: dict[str, Failure] = {}
        # Servers that may be wrong instead of the client that they refuse.
        self.suspects: dict[str, Failure] = {}
        self.setups: dict[str, Failure | None] = {}

    # --- The project's map ---------------------------------------------------------

    def _program(self, service: Service) -> str | None:
        """The common server that a service is. Not a client that only uses its image."""
        program = program_of(service.image)
        is_client = service.runs_other_program and (
            program == "postgres" or bool(self.needs[service.name])
        )
        return None if is_client else program

    def _needs(self) -> dict[str, list[str]]:
        """The services that each service depends on, in the configuration."""
        needs: dict[str, list[str]] = {name: [] for name in self.services}
        for dependency in self.project.dependencies:
            if dependency.target not in needs[dependency.source]:
                needs[dependency.source].append(dependency.target)
        return needs

    def _names(self) -> dict[str, str]:
        """Every name that belongs to exactly one service."""
        owners: dict[str, set[str]] = {}
        for service in self.services.values():
            aliases = (a for names in service.network_aliases.values() for a in names)
            for name in (service.name, service.container_name, service.hostname, *aliases):
                if name:
                    owners.setdefault(name.lower(), set()).add(service.name)
        return {name: min(owner) for name, owner in owners.items() if len(owner) == 1}

    def _ports(self, name: str) -> set[int]:
        program = PROGRAMS.get(self.programs[name] or "")
        return container_ports(self.services[name]) | (set(program.ports) if program else set())

    def _is_up(self, name: str) -> bool:
        container = self.snapshot.containers.get(name)
        return container is not None and container.status == "running"

    def _hosts(self, text: str) -> tuple[tuple[str, int | None], ...]:
        """The hosts in a line, without one that may be a secret."""
        hosts = hosts_named(text)
        if not hosts:
            return ()
        shown = hide_random(text).lower()
        return tuple(host for host in hosts if host[0] in shown)

    # --- One service ------------------------------------------------------------------

    def _run(self, container: Container) -> list[LogLine]:
        """The lines of the container's newest run."""
        lines = self.logs.get(container.id, [])
        started = _time(container.started_at)
        if started is None or started.year < 2000:
            return lines
        start = started - SAME_MOMENT
        run = [line for line in lines if line.time is None or line.time >= start]
        # A container that restarts all the time may have written nothing yet.
        return run if run or not self._is_looping(container) else lines

    def _is_looping(self, container: Container) -> bool:
        if container.status == "restarting":
            return True
        started = _time(container.started_at)
        return (
            container.status == "running"
            and container.restart_count >= LOOP_RESTARTS
            and started is not None
            and (self.now - started).total_seconds() < LOOP_SECONDS
        )

    def _state(self, container: Container) -> str | None:
        """Why a container is not simply running, or None."""
        restart = self.services[container.service].restart
        if container.start_error or was_refused(container):
            return _NOT_STARTED
        if container.status == "created" and container.service in self.busy_ports:
            return _NEVER_STARTED
        if container.oom_killed:
            return "it was killed because it ran out of memory"
        if self._is_looping(container):
            times = container.restart_count
            return f"it keeps restarting ({times} time{'' if times == 1 else 's'} so far)"
        if container.status == "dead":
            return "its container is dead"
        if failed(container) and not was_stopped(container, restart):
            return f"it exited with code {container.exit_code}"
        if container.status == "running" and container.health == "unhealthy":
            return "its health check fails"
        return None

    def _errors(self, container: Container) -> list[ErrorSeen]:
        """The errors of the newest run that are not over, the most telling first."""
        lines = self._run(container)
        down = self._state(container) is not None and container.health != "unhealthy"
        program = self.programs[container.service]
        groups: dict[tuple[object, ...], ErrorSeen] = {}
        clients: dict[tuple[object, ...], ErrorSeen] = {}
        for index, line in enumerate(lines):
            if time.monotonic() > self.deadline:
                self.snapshot.unread_logs.setdefault(container.service, "there was no time left")
                break
            symptom = recognize(line.text)
            if symptom is None:
                continue
            hosts = self._hosts(line.text)
            about = clients if not down and client_mistake(program, line.text) else groups
            key: tuple[object, ...] = (
                symptom.kind,
                tuple(hosts[:1]),
                symptom.kind == "other" and line.text[-40:],
            )
            if about is clients:
                key = (symptom.kind, _quoted(line.text))
            seen = about.get(key)
            if seen is None:
                about[key] = ErrorSeen(
                    symptom, line.text, index, index, 1, line.time, hosts, until=line.time
                )
                continue
            seen.last, seen.until = index, line.time
            seen.count += 1
            # The program's own word for it says more than a repetition by a wrapper.
            if symptom.marked and not seen.symptom.marked:
                seen.symptom, seen.text = symptom, line.text
        if clients:
            self.client_lines[container.service] = list(clients.values())
        for seen in groups.values():
            seen.certainty = self._certainty(container, seen, lines, down=down)
        # The most telling and newest ones: a log can have a different error in every line.
        likely = sorted(
            (seen for seen in groups.values() if seen.certainty),
            key=lambda seen: (self._score(seen), seen.last),
            reverse=True,
        )
        open_errors = []
        for seen in likely[:MAX_ERRORS]:
            over = self._is_over(container, seen, lines, down=down)
            if over == "yes":
                continue
            if over == "perhaps":
                seen.certainty = 1
            open_errors.append(seen)
        self._look_further_back(container, open_errors)
        return sorted(open_errors, key=lambda seen: (-self._score(seen), seen.first))

    def _score(self, seen: ErrorSeen) -> int:
        weight = 0 if seen.symptom.minor else 2 * seen.symptom.weight
        return 6 * (seen.certainty > 1) + weight + seen.symptom.marked + bool(seen.hosts)

    def _certainty(
        self, container: Container, seen: ErrorSeen, lines: Sequence[LogLine], *, down: bool
    ) -> int:
        """How sure it is that an error matters, or 0. A program that runs may do without."""
        symptom = seen.symptom
        if down:
            return 1 if symptom.minor else symptom.weight
        lasts = seen.count >= OFTEN or seen.last >= len(lines) - LAST_LINES
        ours = self._is_ours(container.service, seen)
        if symptom.minor and container.health == "unhealthy" and symptom.weight > 1:
            return 1  # a warning can say why
        if symptom.minor:
            # Some clients only warn when they cannot connect, but they do so again and again.
            repeated = symptom.kind in CONNECTION_KINDS and seen.count >= OFTEN
            return 1 if repeated and ours and _OPTIONAL_WORDS.search(seen.text) is None else 0
        weight = symptom.weight
        if symptom.kind in CONNECTION_KINDS and not ours:
            weight = 1  # an address on the internet that no setting has
        if self.programs[container.service] and container.health != "unhealthy":
            return weight if weight == 3 else 0  # a server that runs would say it exactly
        if weight == 3 or (weight == 2 and symptom.marked):
            return weight
        return 1 if lasts else 0

    def _is_ours(self, name: str, seen: ErrorSeen) -> bool:
        """Whether an address can be meant for this project. A public domain is not."""
        for host, _ in seen.hosts[:1]:
            if "." not in host or _IP.fullmatch(host) or host in self.names:
                continue
            if not any(host in (v or "").lower() for v in self._environment(name)):
                return False
        return True

    def _environment(self, name: str) -> list[str | None]:
        return list(self.services[name].environment.values())

    def _is_over(
        self, container: Container, seen: ErrorSeen, lines: Sequence[LogLine], *, down: bool
    ) -> Literal["yes", "perhaps", "no"]:
        """Whether the log shows that the error is a thing of the past."""
        at = lines[seen.last].time
        kind = seen.symptom.kind
        connecting = kind in CONNECTION_KINDS
        target = self._about(container.service, seen.hosts, seen)[0]
        mentioned = programs_named(seen.text)
        if target and self.programs[target]:
            mentioned |= {str(self.programs[target])}
        path = request_path(seen.text) if is_per_request(seen.text) else None
        retries = seen.count >= OFTEN or says_it_retries(self._around(lines, seen))
        gave_up = says_it_gave_up(seen.text)
        perhaps = False
        for line in lines[seen.last + 1 :]:
            if connecting and self._got_further(line.text, seen, mentioned):
                return "yes"
            if path and answers_well(line.text, path):
                return "yes"
            works = says_it_works(line.text)
            if works is None:
                gave_up = gave_up or says_it_gave_up(line.text)
                continue
            if works == "surely":
                if kind == "missing_database" and says_data_is_ready(line.text):
                    return "yes"
                if (connecting or kind == "login_failed") and self._same(
                    line.text, target, mentioned
                ):
                    return "yes"
            elif not down and at and line.time and line.time - at >= SAME_MOMENT:
                if connecting and retries and not gave_up:
                    return "yes"  # it waited, and then went on
                perhaps = perhaps or connecting
        if down:
            return "no"
        if container.status == "exited":  # with code 0: only its last words count
            last = seen.symptom.weight == 3 and seen.last >= len(lines) - LAST_LINES
            return "no" if last else "yes"
        if at is None or gave_up or not connecting:
            return "no"
        ready = self._ready_at(target) if target else None
        if is_per_request(seen.text):
            return "yes" if ready is not None and ready > at else "no"
        first = lines[seen.first].time
        if retries:
            quiet = max(QUIET_SECONDS, 3 * self._longest_gap(lines, seen))
            if (self.now - at).total_seconds() > quiet:
                # Silence alone may also mean that nobody tried again.
                return "yes" if ready and first and ready >= first else "perhaps"
        return "perhaps" if perhaps else "no"

    def _same(self, text: str, target: str | None, mentioned: frozenset[str]) -> bool:
        """Whether a success is about the same server as an error."""
        programs = programs_named(text)
        if target and re.search(rf"(?<![\w\-]){re.escape(target)}(?![\w\-])", text):
            return True
        if programs:
            return bool(programs & mentioned)
        # "Database connected" is about a database, not about a cache or a broker.
        if re.search(r"\b(?:database|db)\b", text, re.IGNORECASE):
            return not mentioned or bool(mentioned & _DATABASES)
        return not re.search(r"\bclient|\bbrowser|\buser\b|\bpeer\b", text, re.IGNORECASE)

    @staticmethod
    def _got_further(text: str, seen: ErrorSeen, mentioned: frozenset[str]) -> bool:
        """Whether the same server now refuses a login or a database: it was reached."""
        later = recognize(text)
        if later is None or later.kind not in ("login_failed", "missing_database"):
            return False
        hosts, programs = hosts_named(text), programs_named(text)
        if hosts and seen.hosts:
            return hosts[0][0] == seen.hosts[0][0]
        return not mentioned or not programs or bool(mentioned & programs)

    @staticmethod
    def _around(lines: Sequence[LogLine], seen: ErrorSeen) -> str:
        near = lines[max(0, seen.last - 1) : seen.last + 3]
        return "\n".join(line.text for line in near)

    @staticmethod
    def _longest_gap(lines: Sequence[LogLine], seen: ErrorSeen) -> float:
        first, last = lines[seen.first].time, lines[seen.last].time
        if first is None or last is None or seen.count < 2:
            return 0
        return 2 * (last - first).total_seconds() / (seen.count - 1)

    def _ready_line(self, name: str) -> LogLine | None:
        """Where a service last said that it is ready."""
        container = self.snapshot.containers.get(name)
        if container is None:
            return None
        return next(
            (line for line in reversed(self._run(container)) if says_it_works(line.text)), None
        )

    def _ready_at(self, name: str) -> datetime | None:
        line = self._ready_line(name)
        return line.time if line else None

    def _look_further_back(self, container: Container, errors: Sequence[ErrorSeen]) -> None:
        """Count the same errors in earlier runs of a container that restarts."""
        if not container.restart_count or not self._state(container):
            return
        wanted = {(seen.symptom.kind, tuple(seen.hosts[:1])): seen for seen in errors}
        run = len(self._run(container))
        lines = self.logs.get(container.id, [])
        for line in lines[: len(lines) - run]:
            symptom = recognize(line.text)
            if symptom is None or symptom.kind == "other":
                continue
            seen = wanted.get((symptom.kind, tuple(hosts_named(line.text)[:1])))
            if seen is not None:
                seen.count += 1
                if line.time and (seen.since is None or line.time < seen.since):
                    seen.since = line.time

    def _failure(self, container: Container) -> Failure | None:
        secrets = self.project.known_secrets
        name = container.service
        state = self._state(container)
        never_started = state == _NEVER_STARTED
        if container.start_error or never_started or was_refused(container):
            text = start_reason(container.start_error, secrets, in_full=True) or ""
            if never_started:
                text = f"{self.busy_ports[name]}: address already in use"
            symptom = recognize(text)
            error = ErrorSeen(symptom, text, 0, 0, 1, None, hosts_named(text)) if symptom else None
            # Perhaps nobody tried to start it: `docker compose create` starts nothing.
            unsure = never_started and not any(self._is_up(other) for other in self.services)
            return Failure(
                name, state, 1 if unsure else 3, error, clean_text(text, secrets) or None
            )
        errors = self._errors(container)
        if state is None and not errors:
            return None
        lines = self._run(container)
        if not errors:
            line = last_useful((line.text for line in lines), secrets)
            last = [clean_text(line.text, secrets) for line in lines[-3:]]
            more = last if line is None else [text for text in last if text != line]
            since = lines[-1].time if lines else _time(container.started_at)
            return Failure(name, state, 3, None, line, more[-2:] if line else more, since)
        error = errors[0]
        shown = clean_text(error.text, secrets, around=error.symptom.pattern)
        more = []
        for seen in errors[1:]:
            if seen.symptom.kind == error.symptom.kind and not seen.hosts:
                continue  # says the same with less
            text = clean_text(seen.text, secrets, around=seen.symptom.pattern)
            if text != shown and text not in more:
                more.append(text)
        found = Failure(
            name,
            state,
            3 if state else error.certainty,
            error,
            shown,
            more[:2],
            error.since,
        )
        found.about, found.host, found.port = self._about(name, error.hosts, error)
        return found

    # --- What an error is about -----------------------------------------------------------

    def _about(
        self, name: str, hosts: Sequence[tuple[str, int | None]], seen: ErrorSeen
    ) -> tuple[str | None, str | None, int | None]:
        """(service, host, port) of the other end of a failed connection, as far as known."""
        links = link_names(self.services[name])
        for host, port in hosts:
            if _LOOPBACK.fullmatch(host):
                return None, "localhost", port
            target = links.get(host) or self.names.get(host)
            if target and target != name:
                return target, host, port
            if _IP.fullmatch(host):
                needs = self.needs[name]
                only = needs[0] if len(needs) == 1 else None
                return self._by_port(name, port) or only, None, port
            if seen.symptom.kind == "name_not_found":
                return None, host, port
            if port is not None:
                return self._by_port(name, port), host, port
        if seen.symptom.kind in (
            "other",
            "other_version",
            "bad_setting",
            "missing_file",
            "permission_denied",
        ):
            return None, None, None
        # Without an address, the program's name may do.
        programs = programs_named(seen.text)
        if not programs and seen.symptom.kind in ("login_failed", "missing_database"):
            # "Database x does not exist" says enough if the service uses only one server.
            is_login = seen.symptom.kind == "login_failed"
            servers = [
                need
                for need in self.needs[name]
                if self.programs[need] and (is_login or self.programs[need] in _DATABASES)
            ]
            return (servers[0] if len(servers) == 1 else None), None, None
        matches = [
            other
            for other in self.services
            if other != name and self.programs[other] and self.programs[other] in programs
        ]
        needed = [other for other in matches if other in self.needs[name]]
        best = needed or matches
        return (best[0] if len(best) == 1 else None), None, None

    def _by_port(self, name: str, port: int | None) -> str | None:
        """The only service, first among the needed ones, that uses a port."""
        if port is None:
            return None
        meant = {
            ref.target
            for ref in self.references
            if ref.source == name and ref.port == port and ref.target and ref.target != name
        }
        if len(meant) == 1:
            return meant.pop()
        others = [other for other in self.services if other != name and port in self._ports(other)]
        needed = [other for other in others if other in self.needs[name]]
        best = needed or others
        return best[0] if len(best) == 1 else None

    # --- What came first -------------------------------------------------------------------

    def explanation(self) -> Explanation:
        failures = self._failures()
        self._add_client_mistakes(failures)
        causes = {name: self._cause(found, failures) for name, found in failures.items()}
        # A stopped service may only show up as the cause of another failure.
        for cause in list(causes.values()):
            fault = self.blamed.get(cause or "")
            own = failures.get(cause or "")
            if cause and own and fault and not self._before(own, fault):
                # What the server says later is another problem.
                fault.more = [own.line, *fault.more][:2] if own.line else fault.more
                failures[cause], causes[cause] = fault, None
            if cause and cause not in failures:
                failures[cause] = self.blamed.get(cause) or self._down(cause)
                causes[cause] = None
        self._add_setups_that_stopped_compose(failures, causes)
        for server, suspect in self.suspects.items():
            if server not in failures:
                failures[server], causes[server] = suspect, None
        blocked = self._blocked(failures)
        result = Explanation(
            self.project.name,
            "nothing_found",
            Counter(c.status for c in (*self._all_containers(),)),
        )
        roots = [found for name, found in failures.items() if causes[name] is None]
        if not roots and failures:  # they only blame each other
            roots = sorted(failures.values(), key=self._order)
            causes = dict.fromkeys(failures)
        if roots:
            best = max(found.certainty for found in roots)
            top = self._merge([f for f in roots if f.certainty == best])
            result.others = [f for f in roots if f.certainty < best][:2]
            result.first = top[:MAX_CANDIDATES]
            result.outcome = "likely" if len(top) == 1 and best > 1 else "unclear"
            if len(top) > MAX_CANDIDATES:
                self.notes.append(
                    "more services with errors: "
                    + _listed([f.service for f in top[MAX_CANDIDATES:]])
                )
        if result.outcome == "likely":
            first = result.first[0]
            result.explanation, result.settings, result.hint = self._details(first)
        elif len(result.first) == 2:
            result.hint = self._which_side(*result.first)
        result.affected = self._affected(result.first, failures, causes, blocked)
        result.not_checked = self._not_checked(failures, blocked)
        return result

    def _all_containers(self) -> tuple[Container, ...]:
        return (*self.snapshot.containers.values(), *self.snapshot.copies)

    def _failures(self) -> dict[str, Failure]:
        """The worst failure per service, over all its containers."""
        failures: dict[str, Failure] = {}
        for container in self._all_containers():
            found = self._failure(container)
            known = failures.get(container.service)
            if found and (known is None or found.certainty > known.certainty):
                failures[container.service] = found
        return failures

    def _add_client_mistakes(self, failures: dict[str, Failure]) -> None:
        """Errors that only a server's log shows, blamed on the service that caused them."""
        for server, seen_there in self.client_lines.items():
            users = [name for name in self.services if server in self.needs[name]]
            if any(name in failures for name in users) or server in failures:
                continue  # they say it themselves
            for seen in seen_there:
                quoted = _quoted(seen.text)
                recent = self._is_recent(server, seen)
                # Without a user name, a health check with `pg_isready` logs in as root.
                if not recent or seen.symptom.weight < 3 or quoted in (None, "root"):
                    continue
                clients = [
                    name
                    for name in users
                    if (
                        self._uses_database(name, server, str(quoted))
                        if names_a_database(seen.text)
                        else self._mentions(name, str(quoted))
                    )
                ]
                line = clean_text(
                    seen.text, self.project.known_secrets, around=seen.symptom.pattern
                )
                if len(clients) != 1 and seen.symptom.kind != "login_failed":
                    continue
                if len(clients) != 1:
                    self.notes.append(
                        f"{server} refuses a client that no setting points to, for example a "
                        f"health check: {line[:160]}"
                    )
                    break
                found = Failure(clients[0], None, 3, seen, line, since=seen.since, seen_in=server)
                found.about = server
                failures[clients[0]] = found
                break

    def _is_recent(self, server: str, seen: ErrorSeen) -> bool:
        lines = self._run(self.snapshot.containers[server])
        at = lines[seen.last].time if seen.last < len(lines) else None
        return (
            at is None
            or (self.now - at).total_seconds() <= 2 * QUIET_SECONDS
            or (seen.count >= OFTEN and (self.now - at).total_seconds() <= 10 * QUIET_SECONDS)
        )

    def _mentions(self, name: str, word: str) -> bool:
        pattern = re.compile(rf"(?<![\w\-]){re.escape(word)}(?![\w\-])")
        return any(pattern.search(v) for v in self.services[name].environment.values() if v)

    def _uses_database(self, name: str, server: str, database: str) -> bool:
        """Whether a setting asks for a database. `pg_isready` also asks for one, by itself."""
        return any(
            ref.source == name and ref.target == server and ref.database == database
            for ref in self.references
        ) or any(
            value == database and re.search(r"DB_?NAME|DATABASE|_DB$|^DB$", variable, re.IGNORECASE)
            for variable, value in self.services[name].environment.items()
        )

    def _cause(self, found: Failure, failures: dict[str, Failure]) -> str | None:
        """The failed service that explains this failure, or None if it is one of its own."""
        name = found.service
        target = found.about
        if found.kind in CONNECTION_KINDS:
            if target:
                self._check_refusal(found, target, failures)
                known = target in failures or target in self.blamed
                return target if known or not self._is_up(target) else None
            if found.host:
                return None  # a wrong name, or itself
        elif found.kind in ("login_failed", "missing_database"):
            if target and target in failures and failures[target].state:
                return target
            return self._failed_job(found, failures) or self._fault_of_server(found, failures)
        elif found.kind not in (None, "other"):
            return None
        # It does not say what it is about: something it needs that is down explains it.
        down = [
            failures[need]
            for need in self.needs[name]
            if need in failures and failures[need].state and self._before(failures[need], found)
        ]
        return min(down, key=self._order).service if down else None

    def _check_refusal(self, found: Failure, server: str, failures: dict[str, Failure]) -> None:
        """Look for the reason of a refused connection in the server, if it runs.

        A server that listens on 127.0.0.1 refuses every other container, and seldom logs an
        error. Its log may name the address. If not, a port that its image names, and that it
        refuses although it is ready, makes it as likely to be wrong as its client.
        """
        own = failures.get(server)
        last = found.error.until if found.error else None
        if (
            found.kind != "connection_refused"
            or found.port is None
            or last is None
            or not self._is_up(server)
            or (own and own.state)
        ):
            return
        container = self.snapshot.containers[server]
        said = [
            (line, address)
            for line in self._run(container)
            if line.time
            and last - line.time >= SAME_MOMENT
            and (address := listens_on(line.text)) is not None
        ]
        here = [(line, only_itself) for line, (port, only_itself) in said if port == found.port]
        if here:
            line = here[-1][0]
            if all(only_itself for _, only_itself in here):
                self.blamed.setdefault(
                    server, self._refusing(server, _ONLY_ITSELF, found, line, since=line.time)
                )
            return
        program = PROGRAMS.get(self.programs[server] or "")
        ready = self._ready_line(server)
        if (
            own is None
            and not said
            and found.port in container.named_ports
            and (program is None or found.port in program.ports)
            and ready
            and ready.time
            and last - ready.time >= SAME_MOMENT
        ):
            state = f"it runs, but refuses connections on port {found.port}"
            self.suspects.setdefault(server, self._refusing(server, state, found, ready))

    def _refusing(
        self,
        server: str,
        state: str,
        found: Failure,
        line: LogLine,
        since: datetime | None = None,
    ) -> Failure:
        return Failure(
            server,
            state,
            found.certainty,
            line=clean_text(line.text, self.project.known_secrets),
            since=since,
            port=found.port,
            client=found.service,
        )

    def _failed_job(self, found: Failure, failures: dict[str, Failure]) -> str | None:
        """A job, such as a migration, that failed before and uses the same database."""
        if found.kind != "missing_database":
            return None
        return next(
            (
                job.service
                for job in sorted(failures.values(), key=self._order)
                if job.service != found.service
                and job.state
                and (
                    job.service in self.needs[found.service]
                    or found.about in self.needs[job.service]
                    or set(self.needs[job.service]) & set(self.needs[found.service])
                )
                and self._before(job, found)
            ),
            None,
        )

    def _fault_of_server(self, found: Failure, failures: dict[str, Failure]) -> str | None:
        """The running server that lacks what its client asks for, if that is where to look."""
        server = found.about
        if server is None or not self.programs[server] or not self._is_up(server):
            return None
        fault = self._failed_setup(server)
        if fault and fault.certainty < 3 and not self._explains(fault, found):
            fault = None
        if fault is None and found.kind == "missing_database" and found.error:
            if self.programs[server] not in _DATABASES or not names_a_database(found.error.text):
                return None
            fault = self._without_database(server, found)
        if fault is None or not self._before(fault, found):
            return None
        fault.client = fault.client or found.service
        self.blamed.setdefault(server, fault)
        return server

    @staticmethod
    def _explains(fault: Failure, found: Failure) -> bool:
        """Whether an error in a setup that went on to its end has to do with a client's error.

        A script may well go on after `DROP ROLE old`, which fails on an empty server.
        """
        assert fault.error is not None
        name = _quoted(found.error.text) if found.error else None
        if name and re.search(rf"(?<![\w\-]){re.escape(name)}(?![\w\-])", fault.error.text):
            fault.certainty = 3
        return fault.certainty == 3 or fault.kind in (
            "missing_file",
            "missing_variable",
            "permission_denied",
        )

    def _add_setups_that_stopped_compose(
        self, failures: dict[str, Failure], causes: dict[str, str | None]
    ) -> None:
        """A server that stopped in its setup, so that Compose did not start what waits for it.

        Docker may have started the server again since, and then it looks fine.
        """
        for name, service in self.services.items():
            container = self.snapshot.containers.get(name)
            if name in failures or container is None or container.status != "created":
                continue
            for need in (dependency.service for dependency in service.depends_on):
                server = self.snapshot.containers.get(need)
                if need in failures or server is None or not server.restart_count:
                    continue
                fault = self._failed_setup(need) if self.programs[need] else None
                if fault and fault.certainty == 3:
                    fault.client = fault.client or name
                    failures[need], causes[need] = fault, None

    def _without_database(self, server: str, found: Failure) -> Failure:
        """The same error, as the database logged it if it did."""
        assert found.error is not None
        name = _quoted(found.error.text)
        own = [
            seen
            for seen in self.client_lines.get(server, ())
            if name and names_a_database(seen.text) and _quoted(seen.text) == name
        ]
        if not own:
            seen_in = found.seen_in or found.service
            return Failure(
                server,
                None,
                found.error.certainty or 3,
                found.error,
                found.line,
                since=found.since,
                seen_in=seen_in if seen_in != server else None,
            )
        seen = own[0]
        line = clean_text(seen.text, self.project.known_secrets, around=seen.symptom.pattern)
        return Failure(server, None, 3, seen, line, since=_earlier(seen.since, found.since))

    def _failed_setup(self, server: str) -> Failure | None:
        """The first error of a script that the server ran when it was new.

        The server runs without what the script should have made, and later starts skip it.
        """
        if server not in self.setups:
            container = self.snapshot.containers[server]
            lines = self.logs.get(container.id, [])
            if len(lines) >= FULL_LOG:
                lines = self.first_lines(container)
            self.setups[server] = self._setup_error(server, lines)
        return self.setups[server]

    def _setup_error(self, server: str, lines: Sequence[LogLine]) -> Failure | None:
        """Certain only if the setup did not come to its end after it."""
        in_setup = False
        found = None
        for line in lines:
            if says_setup_is_done(line.text):
                if found:
                    found.certainty = 1
                break
            if found:
                continue
            if runs_setup_script(line.text):
                in_setup = True
                continue
            if in_setup and says_it_works(line.text) == "surely":
                in_setup = False
            symptom = setup_error(line.text, in_setup=in_setup)
            if symptom:
                shown = clean_text(line.text, self.project.known_secrets, around=symptom.pattern)
                error = ErrorSeen(symptom, line.text, 0, 0, 1, line.time, ())
                found = Failure(server, _SETUP_FAILED, 3, error, shown, since=line.time)
        return found

    @staticmethod
    def _before(one: Failure, other: Failure) -> bool:
        return one.since is None or other.since is None or one.since <= other.since

    @staticmethod
    def _order(found: Failure) -> tuple[bool, datetime, str]:
        return (found.since is None, found.since or datetime.max.replace(tzinfo=UTC), found.service)

    def _down(self, name: str) -> Failure:
        """A service that others miss, although it did not fail by itself."""
        container = self.snapshot.containers.get(name)
        if container is None:
            return Failure(name, "it has no container", 3)
        if container.status == "exited":
            state = f"it is not running (it ended with exit code {container.exit_code})"
        elif container.status == "created":
            state = "it was created but never started"
        else:
            state = f"it is not running ({container.status})"
        lines = self._run(container)
        last = [clean_text(line.text, self.project.known_secrets) for line in lines[-2:]]
        return Failure(name, state, 3, more=last, since=lines[-1].time if lines else None)

    def _merge(self, roots: Sequence[Failure]) -> list[Failure]:
        """One failure for services with the very same problem, such as one wrong host."""
        merged: dict[tuple[object, ...], Failure] = {}
        for found in sorted(roots, key=self._order):
            same = (found.kind, found.host or found.about, found.port)
            key = same if found.kind in CONNECTION_KINDS and same[1] else (found.service,)
            merged.setdefault(key, found)
        return list(merged.values())

    def _blocked(self, failures: dict[str, Failure]) -> dict[str, str]:
        """Services that wait to be started, and for which one."""
        blocked = {}
        for name, service in self.services.items():
            container = self.snapshot.containers.get(name)
            if name in failures or (container and container.status != "created"):
                continue
            for dependency in service.depends_on:
                target = self.snapshot.containers.get(dependency.service)
                if (
                    dependency.service in failures
                    or target is None
                    or target.status == "created"
                    or (dependency.condition == "service_healthy" and target.health != "healthy")
                ):
                    blocked[name] = dependency.service
                    break
        return blocked

    def _affected(
        self,
        first: Sequence[Failure],
        failures: dict[str, Failure],
        causes: dict[str, str | None],
        blocked: dict[str, str],
    ) -> list[tuple[str, str]]:
        named = {found.service for found in first}
        affected = {}
        for name, found in sorted(failures.items(), key=lambda item: self._order(item[1])):
            if name in named:
                continue
            cause = causes[name]
            title = TITLES[found.kind] if found.kind else found.state or "error"
            if cause:
                affected[name] = f"{title}, because of {cause}"
            elif any(
                (f.kind, f.host, f.about) == (found.kind, found.host, found.about) and f.kind
                for f in first
            ):
                affected[name] = "has the same error"
        for name, waits_for in blocked.items():
            affected[name] = f"not started: it waits for {waits_for}"
        for name in self.services:
            if name not in affected and name not in named and name not in failures:
                need = next((n for n in self.needs[name] if n in named), None)
                if need:
                    affected[name] = f"uses {need}, but shows no error of its own"
        return list(affected.items())

    # --- Explaining the first failure -----------------------------------------------------

    def _details(self, found: Failure) -> tuple[str | None, list[str], str | None]:
        """What it means in a sentence, the settings it is about, and what to do next."""
        settings, finding = self._settings(found)
        text, hint = self._meaning(found, has_setting=bool(settings))
        if finding is not None:
            text = finding.message
            hint = finding.hint or hint
        return text, settings, hint

    def _settings(self, found: Failure) -> tuple[list[str], Finding | None]:
        if found.state == _SETUP_FAILED:
            return [], None
        if found.client:  # the setting is on the other side
            found = replace(found, service=found.client, about=found.service, client=None)
        finding = self._matching_finding(found)
        # The message says enough about two secrets that differ.
        if finding and not any("secret_labels" in ref.path for ref in finding.evidence):
            parts = [f"{format_ref(r)} = {r.excerpt}" for r in finding.evidence]
            return [part for part in parts if not part.endswith("= {}")][:2], finding
        references = [ref for ref in self.references if ref.source == found.service]
        if found.kind in CONNECTION_KINDS or found.kind in ("login_failed", "missing_database"):
            return [self._shown(ref) for ref in references if self._is_about(ref, found)][
                :2
            ], finding
        if found.kind == "missing_variable" and found.error:
            environment = self.services[found.service].environment
            names = re.findall(r"\b[A-Z][A-Z0-9]*_?[A-Z0-9_]{2,}\b", found.error.text)
            shown = []
            for name in dict.fromkeys(names):
                if name in environment:
                    value = environment[name]
                    shown.append(
                        f"services.{found.service}.environment.{name} = "
                        + ("(no value)" if value is None else '""' if value == "" else value)
                    )
                elif "_" in name:
                    shown.append(f"services.{found.service}.environment has no {name}")
            return shown[:2], None
        if found.kind == "port_in_use":
            ports = self.services[found.service].ports
            text = found.line or ""
            return [
                f"services.{found.service}.ports: {port.published}:{port.target}"
                for port in ports
                if port.published and re.search(rf"\b{re.escape(port.published)}\b", text)
            ][:1], None
        return [], None

    @staticmethod
    def _shown(ref: HostReference) -> str:
        port = f":{ref.port}" if ref.port else ""
        return f"services.{ref.source}.environment.{ref.variable} points to {ref.host}{port}"

    @staticmethod
    def _is_about(ref: HostReference, found: Failure) -> bool:
        if found.host:
            loopback = found.host == "localhost" and _LOOPBACK.fullmatch(ref.host)
            return (ref.host == found.host or bool(loopback)) and (
                found.port in (None, ref.port) or ref.port is None
            )
        return found.about is not None and ref.target == found.about

    def _matching_finding(self, found: Failure) -> Finding | None:
        """The configuration problem that `validate` reports for the same thing."""
        rules = {
            "name_not_found": ("SD101", "SD102", "SD110"),
            "connection_refused": ("SD103", "SD104", "SD112"),
            "cannot_connect": ("SD101", "SD102", "SD103", "SD104"),
            "timeout": ("SD102", "SD103"),
            "login_failed": ("SD106", "SD115"),
            "missing_database": ("SD108",),
            "missing_variable": ("SD107", "SD114"),
            "bad_setting": ("SD113",),
        }.get(found.kind or "", ())
        variables = {
            ref.variable
            for ref in self.references
            if ref.source == found.service and self._is_about(ref, found)
        }
        for finding in validate_project(self.project).findings:
            if finding.rule_id not in rules or finding.service != found.service:
                continue
            named = {str(part) for ref in finding.evidence for part in ref.path}
            if finding.rule_id in ("SD107", "SD114") or variables & named or not variables:
                return finding
        return None

    def _which_side(self, one: Failure, other: Failure) -> str | None:
        """What to check if either a client or the server that refuses it is wrong."""
        server, client = (one, other) if one.service in self.suspects else (other, one)
        if self.suspects.get(server.service) is not server or server.client != client.service:
            return None
        name = server.service
        return (
            f"{name}'s image or settings name port {server.port}, but it does not answer there. "
            f"Check the port and the address that {name} listens on (127.0.0.1 is only its own "
            f"container), then the port that {client.service} uses."
        )

    def _meaning(self, found: Failure, *, has_setting: bool) -> tuple[str | None, str | None]:
        name = found.service
        if found.state == _ONLY_ITSELF:
            return (
                f"{name} listens on the localhost of its own container, so {found.client} cannot "
                "reach it.",
                f"Let {name} listen on 0.0.0.0, usually with a setting or option such as host, "
                "bind or listen.",
            )
        if found.state == _SETUP_FAILED:
            missing = found.error is not None and says_script_is_missing(found.error.text)
            return (
                f"{name} runs, but may lack what the script should have made for {found.client}.",
                (
                    "Check the script's path in volumes: Docker makes an empty folder for a file "
                    "that does not exist. Then "
                    if missing
                    else "Correct the script and "
                )
                + "add the missing part by hand: it does not run again on a "
                "data volume that is not empty. Deleting the volume also deletes its data.",
            )
        where = f'"{found.host}"' if found.host else found.about or "another service"
        source = (
            None
            if has_setting
            else f"No variable of {name} in the Compose files has this address, so look in the "
            "app's own configuration or code."
        )
        if found.kind in ("connection_refused", "cannot_connect") and found.host == "localhost":
            service = self._by_port(name, found.port)
            return (
                f"{name} connects to localhost, which inside a container is the container itself.",
                f"Use the service's name instead{f', for example {service}' if service else ''}."
                + (f" {source}" if source else ""),
            )
        if found.kind == "name_not_found":
            if found.about:
                return (
                    f"{name} cannot find {found.about}, although it is running.",
                    "Check that both are in the same network.",
                )
            other = self._by_port(name, found.port)
            hint = similar_name_hint(self.project, found.host or "") or (
                f"{other} uses that port. Is it the one you mean?" if other else None
            )
            return (
                f"No service in this project answers to {where}.",
                " ".join(part for part in (hint, source) if part) or None,
            )
        if found.kind in ("connection_refused", "cannot_connect", "timeout"):
            if found.about and self._was_too_early(found):
                return (
                    f"{found.about} was ready only after {name} had tried to reach it.",
                    f"Give {found.about} a health check and let {name} wait for it "
                    "(depends_on with condition: service_healthy), or let the app try again.",
                )
            if found.about:
                port = f" on port {found.port}" if found.port else ""
                return (
                    f"{found.about} is running, but does not answer {name}{port}.",
                    f"Check the port, and the address that {found.about} listens on."
                    + (f" {source}" if source else ""),
                )
            return None, None
        if found.kind == "login_failed":
            return None, (
                "Compare the user and password on both sides. A database keeps the password "
                "that its data volume was created with."
            )
        if found.kind == "port_in_use" and found.state:
            return None, start_hint(name, found.line or "")
        if found.client:
            return (
                f"{found.client} asks {name} for a database that it does not have.",
                f"Create it in {name}, or correct the name in {found.client}. Settings and setup "
                "scripts that create one only work on an empty data volume.",
            )
        if found.kind == "missing_database":
            return None, "Create it, or correct the name. A data volume keeps its first setup."
        if found.kind == "other_version":
            return None, (
                "Go back to the version that made the data, and make a backup. Then upgrade the "
                "data as the documentation of the database says."
            )
        if found.kind == "out_of_memory" or (found.state and "memory" in found.state):
            return None, "Give the container or Docker more memory, or let the program use less."
        return None, None

    def _was_too_early(self, found: Failure) -> bool:
        """Not if the errors went on after the other service was ready."""
        ready = self._ready_at(found.about or "")
        return bool(ready and found.error and found.error.until and ready > found.error.until)

    # --- What is not known -----------------------------------------------------------------

    def _not_checked(self, failures: dict[str, Failure], blocked: dict[str, str]) -> list[str]:
        notes = [
            f"the log of {name}: {reason}"
            for name, reason in sorted(self.snapshot.unread_logs.items())
        ]
        silent = [
            c.service
            for c in self._all_containers()
            if c.id in self.logs and not self.logs[c.id] and c.status != "created"
        ]
        if silent:
            notes.append(f"{_listed(silent)}: the log is empty")
        for name, found in failures.items():
            if found.state == "its health check fails" and found.error is None:
                notes.append(f"why the health check of {name} fails: its output is not read")
        gone = [
            name
            for name in self.services
            if name not in self.snapshot.containers and name not in blocked and name not in failures
        ]
        if gone:
            notes.append(f"{_listed(gone)}: no container")
        idle = [
            name
            for name, c in self.snapshot.containers.items()
            if c.status in ("created", "paused", "exited")
            and name not in blocked
            and name not in failures
            and (c.status != "exited" or c.exit_code != 0)
        ]
        if idle:
            new = [n for n in idle if self.snapshot.containers[n].status == "created"]
            notes += [
                f"{name}: created, but not started. To see why: docker compose up -d {name}"
                for name in new[:2]
            ]
            others = [name for name in idle if name not in new[:2]]
            if others:
                notes.append(f"{_listed(others)}: not running, and it does not look like a crash")
        starting = [n for n, c in self.snapshot.containers.items() if c.starting]
        if starting:
            notes.append(f"{_listed(starting)}: still starting, so this may change")
        full = [
            c.service for c in self._all_containers() if len(self.logs.get(c.id, ())) >= FULL_LOG
        ]
        if full:
            notes.append(f"{_listed(full)}: only the newest {LOG_LINES} lines of the log")
        return [*notes, *self.notes, *_unknown_containers(self.snapshot)]


def _unknown_containers(snapshot: Snapshot) -> list[str]:
    if not snapshot.orphans:
        return []
    return [f"{_listed(snapshot.orphans)}: not in the Compose file, but has a container"]


def _quoted(text: str) -> str | None:
    match = re.search(r"(?:user|role|database|relation|login refused:)\s*[\"']([^\"']+)[\"']", text)
    return match[1] if match else None


def _earlier(one: datetime | None, other: datetime | None) -> datetime | None:
    return min(one, other) if one and other else one or other


def _listed(names: Sequence[str]) -> str:
    unique = sorted(set(names))
    more = f" and {len(unique) - 5} more" if len(unique) > 5 else ""
    return ", ".join(unique[:5]) + more


# --- The screen ---------------------------------------------------------------------------


def format_explanation(result: Explanation) -> list[str]:
    """At most `MAX_OUTPUT_LINES` lines. The caller escapes what cannot be printed."""
    states = ", ".join(f"{count} {state}" for state, count in sorted(result.containers.items()))
    lines = [f"Project: {result.project}" + (f"  (containers: {states})" if states else "")]
    if result.outcome == "not_running":
        lines += ["", "The project has no containers. Start it first: docker compose up -d"]
    elif result.outcome == "nothing_found":
        lines += ["", "No failure found in the containers' states and recent logs."]
    elif result.outcome == "likely":
        first = result.first[0]
        lines += ["", f"Likely first failure: {_headline(first)}", *_evidence(first, more=2)]
        if result.explanation:
            lines.append(f"  meaning: {result.explanation}")
        lines += [f"  setting: {setting}" for setting in result.settings]
        if result.hint:
            lines.append(f"  next: {result.hint}")
        if first.state not in (_NOT_STARTED, _NEVER_STARTED):  # then there is no log
            lines.append(f"  look at: docker compose logs {first.seen_in or first.service}")
    else:
        one = len(result.first) == 1
        lines += [
            "",
            "Not clear what broke first. "
            + (
                "This may be it:"
                if one
                else "One of these is set up wrong:"
                if result.hint
                else "These errors do not explain each other:"
            ),
        ]
        for found in result.first:
            lines += [f"- {_headline(found)}", *_evidence(found, more=1)]
        if result.hint:
            lines.append(f"  next: {result.hint}")
    if result.others:
        lines += ["", "Also logged, but less clear"]
        lines += [f"  {found.service}: {found.line}" for found in result.others]
    if result.affected:
        lines += ["", "Affected", *_short_list([f"{n}: {why}" for n, why in result.affected], 6)]
    if result.not_checked:
        lines += ["", "Couldn't check", *_short_list(result.not_checked, 5)]
    return lines[:MAX_OUTPUT_LINES]


def _headline(found: Failure) -> str:
    title = TITLES[found.kind] if found.kind else None
    parts = [part for part in (title, found.state) if part]
    return f"{found.service} - {'; '.join(parts) or 'error'}"


def _evidence(found: Failure, *, more: int) -> list[str]:
    details = []
    if found.since:
        details.append(f"since {found.since:%H:%M:%S} UTC")
    if found.error and found.error.count > 1:
        details.append(f"{found.error.count} times")
    if found.seen_in:
        details.append(f"in the log of {found.seen_in}")
    label = "log" + (f" ({', '.join(details)})" if details else "")
    if found.state == _NOT_STARTED:
        label = "Docker says"
    if found.state == _NEVER_STARTED:
        label = "found"
    lines = [f"  {label}: {found.line}"] if found.line else []
    return lines + [f"  also in the log: {text}" for text in found.more[:more]]


def _short_list(entries: Sequence[str], limit: int) -> list[str]:
    shown = [f"  {entry}" for entry in entries[:limit]]
    left = len(entries) - limit
    return shown + ([f"  and {left} more"] if left > 0 else [])
