"""Normalized events from PostgreSQL server logs (part of `validate --live`).

Logs are untrusted data: they can contain anything a client sent, and other
services' messages. Nothing from a log line is kept except what fixed patterns
extract: the kind of event, the PostgreSQL identifier it names (a user, role or
database name, at most 63 characters, PostgreSQL's limit), how often it
appeared, and the server's timestamp of the last occurrence. Raw lines are
never stored, shown or passed on.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

EventKind = Literal["auth_failed", "database_missing", "role_missing"]

# How many of the newest log lines are read per container.
LOG_TAIL_LINES = 500

_IDENTIFIER = r'"(?P<name>[^"\r\n]{1,63})"'
_PATTERNS: tuple[tuple[EventKind, re.Pattern[str]], ...] = (
    ("auth_failed", re.compile(rf"FATAL:\s+password authentication failed for user {_IDENTIFIER}")),
    ("database_missing", re.compile(rf"FATAL:\s+database {_IDENTIFIER} does not exist")),
    ("role_missing", re.compile(rf"FATAL:\s+role {_IDENTIFIER} does not exist")),
)
_TIMESTAMP = re.compile(r"(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)? [A-Z]{2,5})")


@dataclass(frozen=True)
class LogEvent:
    kind: EventKind
    name: str
    count: int
    last_seen: str | None


def parse_events(lines: Iterable[str]) -> list[LogEvent]:
    """Count the known FATAL events in ``lines``, newest timestamp per event."""
    counts: dict[tuple[EventKind, str], int] = {}
    last_seen: dict[tuple[EventKind, str], str | None] = {}
    for line in lines:
        for kind, pattern in _PATTERNS:
            match = pattern.search(line)
            if match is None:
                continue
            key = (kind, match["name"])
            counts[key] = counts.get(key, 0) + 1
            timestamp = _TIMESTAMP.search(line[: match.start()])
            last_seen[key] = timestamp["ts"] if timestamp else last_seen.get(key)
            break
    return [
        LogEvent(kind=kind, name=name, count=count, last_seen=last_seen[(kind, name)])
        for (kind, name), count in sorted(counts.items())
    ]
