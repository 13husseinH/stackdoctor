"""The last useful error line of a stopped container (part of `validate --live`).

A log is untrusted text: anyone who talks to the program can write into it. So one
line is chosen by fixed words, and it is only shown, never interpreted. Before that:

- secrets are hidden: the values the configuration has, everything with a secret's
  form, quoted text after a word such as `password`, and long random text;
- terminal codes and invisible characters are removed, and the line is cut.

A secret that the configuration does not have, and that looks like ordinary text,
cannot be recognized. Only the command line asks for this line: the MCP server and
`diagnose` do not, because what they return goes to an AI provider.
"""

import re
import unicodedata

from stackdoctor.redaction import REDACTED, KnownSecrets

# How many of the newest log lines are read per container.
ERROR_TAIL_LINES = 100
MAX_LINE = 300
# Longer lines are left out: cut before redaction, half a secret could remain.
_MAX_RAW_LINE = 4000

# `docker logs --timestamps`. The times have a fixed length, so they sort as text.
_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z) ?")
_TERMINAL_CODE = re.compile(
    r"\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b."
)
_QUOTED_SECRET = re.compile(
    r"\b(?:password|passwd|passphrase|secret|token|api[ _-]?key|credentials?)\b"
    r"[\s:=]{0,3}(?:(?:is|was|of) )?([\"'`])(?P<value>[^\"'`\n]+)\1",
    re.IGNORECASE,
)
_RANDOM = re.compile(
    r"(?<!\w)(?:[0-9a-fA-F]{32,}(?!\w)"
    r"|(?=[\w+=]*\d)(?=[\w+=]*[a-z])(?=[\w+=]*[A-Z])[\w+=]{20,})"
)

_ERROR = re.compile(
    r"\b(?:\w*(?:error|exception)(?![\w.\-]*log)|fatal|panic|emerg|crit|critical)\b", re.IGNORECASE
)
_PROBLEM = re.compile(
    r"\b(?:failed|failure|cannot|can't|could not|couldn't|unable|denied|refused|not found|no such"
    r"|invalid|unknown|unrecognized|unsupported|missing|not permitted|already in use|bad|wrong)\b",
    re.IGNORECASE,
)
# Lines that only repeat that something failed, or say that nothing did.
_NOT_USEFUL = re.compile(
    r"^\*{3}.*\*{3}$|^\s+at |^\s*File \"|\b(?:0|no) (?:errors?|failed|failures?)\b|\baborting\.?$"
    r"|\berrors?[=:]\s*(?:0|null|none|nil|false)\b"
    r"|\bexit(?:ed)?(?: with)?(?: status| code)"
    r"|\bcomplete log of this run|\bbackground on this error"
    r"|^\s*npm (?:ERR!|error) (?:code|errno|path|command|syscall|signal|lifecycle)\b",
    re.IGNORECASE,
)
# Python, when an environment variable is missing. Without the ":" the name is not read
# as the value of a key, here and when the report is redacted again.
_MISSING_NAME = re.compile(r"\bKeyError: (?='[A-Z][A-Z0-9_]{0,60}'$)", re.MULTILINE)


def last_error(stdout: str, stderr: str, secrets: KnownSecrets) -> str | None:
    """The last line that says what went wrong, safe to show, or None."""
    lines: list[tuple[str, str]] = []
    for stream in (stdout, stderr):
        time = ""
        for raw in stream.split("\n"):
            stamp = _TIME.match(raw)
            time = stamp[1] if stamp else time
            line = raw[stamp.end() :] if stamp else raw
            if len(line) <= _MAX_RAW_LINE:
                lines.append((time, _plain(line)))
    lines.sort(key=lambda entry: entry[0])
    # All at once first: a private key or another secret can have several lines.
    text = _hide("\n".join(line for _, line in lines), secrets)
    useful = [line for line in text.split("\n") if not _NOT_USEFUL.search(line)]
    for pattern in (_ERROR, _PROBLEM):
        for line in reversed(useful):
            if pattern.search(line.replace(REDACTED, "")):
                return clean_text(line, secrets)
    return None


def clean_text(text: str, secrets: KnownSecrets) -> str:
    """One line of untrusted text: without secrets and control characters, and short."""
    text = _hide(" ".join(_plain(text).split()), secrets)
    text = _QUOTED_SECRET.sub(lambda m: m[0].replace(m["value"], REDACTED), text)
    text = _RANDOM.sub(REDACTED, text)
    return text if len(text) <= MAX_LINE else text[: MAX_LINE - 1] + "…"


def _hide(text: str, secrets: KnownSecrets) -> str:
    return secrets.hide(_MISSING_NAME.sub("KeyError ", text))


def _plain(text: str) -> str:
    """Without terminal codes and invisible characters. Other control characters become spaces."""
    text = _TERMINAL_CODE.sub("", text)
    return "".join(
        char if char.isprintable() else "" if unicodedata.category(char) == "Cf" else " "
        for char in text
    )
