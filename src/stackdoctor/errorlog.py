"""The last useful error line of a stopped container (part of `validate --live`).

A log is untrusted text: anyone who talks to the program can write into it. So one
line is chosen by fixed words, and it is only shown, never interpreted. Before that:

- secrets are hidden: the values the configuration has, everything with a secret's
  form, quoted text after a word such as `password`, and long random text;
- terminal codes and invisible characters are removed, and the line is cut.

A secret that the configuration does not have, and that looks like ordinary text,
cannot be recognized. Only the command line asks for this line: the MCP server does
not, because what it returns goes to an AI app.
"""

import re
from collections.abc import Iterable

from stackdoctor.redaction import REDACTED, KnownSecrets, plain_text

# How many of the newest log lines are read per container.
ERROR_TAIL_LINES = 100
MAX_LINE = 300
# Longer lines are left out: cut before redaction, half a secret could remain.
_MAX_RAW_LINE = 4000

# `docker logs --timestamps`. The times have a fixed length, so they sort as text.
_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z) ?")
_QUOTED_SECRET = re.compile(
    r"\b(?:password|passwd|passphrase|secret|token|api[ _-]?key|credentials?)\b"
    r"[\s:=]{0,3}(?:(?:is|was|of) )?([\"'`])(?P<value>[^\"'`\n]+)\1",
    re.IGNORECASE,
)
# Each run is matched once, whatever is in it. Then it is random if it has all of these.
_LONG_RUN = re.compile(r"[\w+=]{20,}")
_IN_RANDOM = (re.compile(r"\d"), re.compile(r"[a-z]"), re.compile(r"[A-Z]"))
_LONG_HEX = re.compile(r"(?<!\w)[0-9a-fA-F]{32,}(?!\w)")

_KEY_LIMIT = re.compile(r"-----(?:BEGIN|END) [A-Z ]{0,40}PRIVATE KEY-----")

ERROR_WORD = re.compile(
    r"\b(?:\w*(?:error|exception)(?![\w.\-]*log| handler|\s*=)|fatal|panic|emerg|crit|critical)\b",
    re.IGNORECASE,
)
PROBLEM_WORD = re.compile(
    r"\b(?:failed|failure|cannot|can't|could not|couldn't|unable|denied|refused|not found|no such"
    r"|invalid|unknown|unrecognized|unsupported|missing|not permitted|already in use|bad|wrong)\b",
    re.IGNORECASE,
)
# Lines that only repeat that something failed, or say that nothing did.
NOT_USEFUL = re.compile(
    r"^\*{3}.*\*{3}$|^\s+at |^\s*File \"|\b(?:0|no) (?:errors?|failed|failures?)\b|\baborting\.?$"
    r"|\berrors?[=:]\s*(?:0|null|none|nil|false)\b"
    r"|\bexit(?:ed)?(?: with)?(?: status| code)"
    r"|\bcomplete log of this run|\bbackground on this error"
    r"|\blevel[\"']?[=:]\s*[\"']?(?:info|debug|trace)\b|(?-i:\b(?:INFO|DEBUG|TRACE)\b)"
    r"|\b(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS) /"
    r"|^\s*npm (?:ERR!|error) (?:code|errno|path|command|syscall|signal|lifecycle)\b",
    re.IGNORECASE,
)
# Python, when an environment variable is missing. Without the ":" the name is not read
# as the value of a key, here and when the report is redacted again.
_MISSING_NAME = re.compile(r"\bKeyError: (?='[A-Z][A-Z0-9_]{0,60}'$)", re.MULTILINE)


def last_error(stdout: str, stderr: str, secrets: KnownSecrets) -> str | None:
    """The last line that says what went wrong, safe to show, or None."""
    # All at once first: a private key or another secret can have several lines.
    text = _hide("\n".join(line for _, line in _in_order(stdout, stderr)), secrets)
    return last_useful(text.split("\n"), secrets)


def last_useful(lines: Iterable[str], secrets: KnownSecrets) -> str | None:
    """As `last_error`, for lines in which secrets of several lines are already hidden."""
    useful = [line for line in lines if not NOT_USEFUL.search(line)]
    for pattern in (ERROR_WORD, PROBLEM_WORD):
        for line in reversed(useful):
            if pattern.search(line.replace(REDACTED, "")):
                return clean_text(line, secrets)
    return None


def read_lines(stdout: str, stderr: str, secrets: KnownSecrets) -> list[tuple[str, str]]:
    """Every line of a log with its time, in order and with secrets hidden.

    Still untrusted text. Use `clean_text` on each line that is shown.
    """
    lines = _in_order(stdout, stderr)
    hidden = _hide("\n".join(line for _, line in lines), secrets).split("\n")
    if len(hidden) == len(lines):
        return [(time, line) for (time, _), line in zip(lines, hidden, strict=True)]
    # A secret with several lines became one. A line that is not in the result as it is
    # may be a part of it.
    kept = set(hidden)
    each = [(time, _hide(line, secrets)) for time, line in lines]
    return [(time, line if line in kept else REDACTED) for time, line in each]


def _in_order(stdout: str, stderr: str) -> list[tuple[str, str]]:
    """The lines of both streams with their times, by time, without terminal codes."""
    lines: list[tuple[str, str]] = []
    for stream in (stdout, stderr):
        time = ""
        for raw in stream.split("\n"):
            stamp = _TIME.match(raw)
            time = stamp[1] if stamp else time
            line = raw[stamp.end() :] if stamp else raw
            if len(line) <= _MAX_RAW_LINE:
                lines.append((time, plain_text(line)))
    lines.sort(key=lambda entry: entry[0])
    for index, (_, line) in enumerate(lines):
        if _KEY_LIMIT.search(line):
            if "END" in line:  # its first lines are older than what was read
                return [(time, REDACTED) for time, _ in lines[: index + 1]] + lines[index + 1 :]
            break
    return lines


def clean_text(text: str, secrets: KnownSecrets, *, around: re.Pattern[str] | None = None) -> str:
    """One line of untrusted text: without secrets and control characters, and short.

    A long line is cut at its end, or on both sides of what ``around`` finds.
    """
    text = _hide(" ".join(plain_text(text).split()), secrets)
    text = _QUOTED_SECRET.sub(lambda m: m[0].replace(m["value"], REDACTED), text)
    text = hide_random(text)
    if len(text) <= MAX_LINE:
        return text
    found = around.search(text) if around else None
    if found is None or found.end() < MAX_LINE:
        return text[: MAX_LINE - 1] + "…"
    start = max(0, min(found.start() - 60, len(text) - MAX_LINE + 1))
    return "…" + text[start : start + MAX_LINE - 2] + ("…" if start + MAX_LINE < len(text) else "")


def hide_random(text: str) -> str:
    """Hide long random text, which is often a key."""
    return _LONG_RUN.sub(_hide_run, text)


def _hide_run(run: re.Match[str]) -> str:
    if all(pattern.search(run[0]) for pattern in _IN_RANDOM):
        return REDACTED
    return _LONG_HEX.sub(REDACTED, run[0])


def _hide(text: str, secrets: KnownSecrets) -> str:
    return secrets.hide(_MISSING_NAME.sub("KeyError ", text))
