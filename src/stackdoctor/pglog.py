"""Normalized events from PostgreSQL server logs (part of `validate --live`).

Logs are untrusted data: they can contain anything a client sent, and other
services' messages. Nothing from a log line is kept except what fixed patterns
extract: the kind of event, the PostgreSQL identifier it names (a user, role or
database name, at most 63 characters, PostgreSQL's limit), how often it
appeared, and when it last did. Raw lines are never stored, shown or passed on.
"""

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Literal

from stackdoctor.redaction import redact_text

EventKind = Literal["auth_failed", "database_missing", "role_missing"]

# How many of the newest log lines are read per container.
LOG_TAIL_LINES = 500

HIDDEN_NAME = "[name hidden]"
# The user of a probe container, which pg_isready names if it is given no other.
PROBE_USER = "nobody"

# `docker logs --timestamps` puts its own time first.
_DOCKER_TIME = re.compile(r"(?P<day>\d{4}-\d\d-\d\d)T(?P<time>\d\d:\d\d:\d\d)(?:\.\d+)?Z ")
_IDENTIFIER = r'"(?P<name>[^"\r\n]{1,63})"'
_PATTERNS: tuple[tuple[EventKind, re.Pattern[str]], ...] = (
    ("auth_failed", re.compile(rf"password authentication failed for user {_IDENTIFIER}\s*")),
    ("database_missing", re.compile(rf"database {_IDENTIFIER} does not exist\s*")),
    ("role_missing", re.compile(rf"role {_IDENTIFIER} does not exist\s*")),
)
# The first severity decides what a line is. A line that continues the one
# before, such as a long SQL statement, starts with a tab.
_SEVERITY = re.compile(
    r"\b(?P<severity>DEBUG\d?|LOG|INFO|NOTICE|WARNING|ERROR|FATAL|PANIC|DETAIL|HINT|QUERY|CONTEXT"
    r"|LOCATION|BACKTRACE|STATEMENT):\s+"
)
_TIMESTAMP = re.compile(r"(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)? [A-Z]{2,5})")
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.@\-]{0,31}")


@dataclass(frozen=True)
class LogEvent:
    kind: EventKind
    name: str
    count: int
    last_seen: str | None


def parse_events(
    lines: Iterable[str], *, known: Collection[str] = (), hide_others: bool = False
) -> list[LogEvent]:
    """Count the known FATAL events in ``lines``, newest timestamp per event.

    A client chooses the name it logs in with, so only ``known`` names and those
    that look like plain names are kept. ``hide_others`` hides the latter too.
    """
    counts: dict[tuple[EventKind, str], int] = {}
    last_seen: dict[tuple[EventKind, str], str | None] = {}
    for line in lines:
        docker_time = _DOCKER_TIME.match(line)
        text = line[docker_time.end() :] if docker_time else line
        severity = _SEVERITY.search(text)
        if severity is None or severity["severity"] != "FATAL" or text[0].isspace():
            continue
        for kind, pattern in _PATTERNS:
            match = pattern.fullmatch(text, severity.end())
            if match is None:
                continue
            name = match["name"]
            if name not in known:
                if kind == "role_missing" and name == PROBE_USER:
                    break
                if hide_others or not _PLAIN_NAME.fullmatch(name) or redact_text(name) != name:
                    name = HIDDEN_NAME
            key = (kind, name)
            counts[key] = counts.get(key, 0) + 1
            if docker_time:
                last_seen[key] = f"{docker_time['day']} {docker_time['time']} UTC"
            else:
                timestamp = _TIMESTAMP.search(text[: severity.start()])
                last_seen[key] = timestamp["ts"] if timestamp else last_seen.get(key)
            break
    return [
        LogEvent(kind=kind, name=name, count=count, last_seen=last_seen[(kind, name)])
        for (kind, name), count in sorted(counts.items())
    ]
