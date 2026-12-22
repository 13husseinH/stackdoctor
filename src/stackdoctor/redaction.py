"""Secret redaction for everything StackDoctor collects.

`docker compose config --format json` resolves environment variables, so its
output can contain real credentials. Every value that leaves the core engine
(CLI output, MCP tool results, logs, reports, AI prompts) must pass through
this module first.

Design choices:

- Fail closed. Key detection is deliberately broad: redacting a harmless value
  (for example ``AUTHOR``) costs a little diagnostic detail, leaking a secret
  costs far more.
- Keep what is useful for diagnosis. Credentials embedded in URLs are removed,
  but the scheme, username, host and port stay, because they are what most
  integration failures are about.
- Idempotent. Redacting already-redacted data changes nothing, so layers can
  redact defensively without corrupting each other's output.
"""

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, NamedTuple

REDACTED = "[REDACTED]"

# Matched anywhere in the key after lowercasing and removing separators, so
# `DB_PASSWORD`, `db-password`, `dbPassword` and `DBPASSWORD` all match.
_SENSITIVE_SUBSTRINGS = (
    "password",
    "passwd",
    "passphrase",
    "pwd",
    "secret",
    "token",
    "apikey",
    "auth",
    "credential",
    "privatekey",
    "accesskey",
    "dsn",
)

# Too short or too common to match as substrings (`pass` is in `PASSTHROUGH`,
# `key` is in `KEYBOARD`). They match only as a whole segment (`DB_PASS`,
# `STRIPE_KEY`) or as the end of the key (`DBPASS`, `SIGNINGKEY`).
_SENSITIVE_SEGMENTS = ("pass", "key")

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEGMENT_SEPARATORS = re.compile(r"[^a-z0-9]+")

_URL_SCHEME = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://")
# Where the part with the login and host ends in a well-formed URL.
_AUTHORITY_END = re.compile(r"[\s/?#]")
_WHITESPACE = re.compile(r"\s")
# One or more `host` or `host:port`, separated by commas.
_HOSTS = re.compile(
    r"(?:[\w.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?"
    r"(?:,(?:[\w.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?)*"
)
_TRAILING_PUNCTUATION = "\"'`,;:.!)]}>"

# `KEY=value`, `KEY: value`, `"KEY": "value"`, `--key=value`, `-Dkey=value`.
# Only the key and separator are matched here; the value is matched separately
# and only when the key is sensitive. Otherwise a non-sensitive key such as
# `error:` would swallow the next token (`X-Api-Key:`) as its value and hide
# the real secret that follows it.
_KEY_SEPARATOR = re.compile(
    r"""(?<![A-Za-z0-9_.])
        (?P<key>[A-Za-z_][A-Za-z0-9_.\-]*)
        (?P<sep>["']?\s*[=:]\s*)""",
    re.VERBOSE,
)
# A quoted string (with escaped quotes), or a run of characters up to a quote or
# whitespace. `,`, `;` and `&` end the value only before whitespace, the end or
# another `key=`: elsewhere they can be part of the secret.
_VALUE = re.compile(
    r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|"[^"]*"|'[^']*'
        |(?:[^\s,;&"']|[,;&]++(?![\s"']|$|[A-Za-z_][A-Za-z0-9_.\-]*\s*[=:]))+""",
    re.VERBOSE | re.DOTALL,
)

# Known secret values shorter than this are not replaced literally: they would
# match innocent text too often.
_MIN_KNOWN_VALUE_LENGTH = 4


def is_sensitive_key(key: str) -> bool:
    """Return whether a variable or field name probably holds a secret."""
    # Segments are computed before separators are stripped, so `STRIPE_KEY`
    # yields the segment `key` while `KEYBOARD_LAYOUT` does not.
    segments = [s for s in _SEGMENT_SEPARATORS.split(_CAMEL_BOUNDARY.sub("_", key).lower()) if s]
    compact = "".join(segments)
    if not compact:
        return False
    if any(word in compact for word in _SENSITIVE_SUBSTRINGS):
        return True
    return any(word in segments or compact.endswith(word) for word in _SENSITIVE_SEGMENTS)


def redact_url_credentials(text: str) -> str:
    """Remove credentials from every URL in ``text``, keeping user, host and port.

    ``postgres://app:hunter2@db:5432/app`` becomes
    ``postgres://app:[REDACTED]@db:5432/app``. Userinfo without a password
    (``https://TOKEN@host``) is removed entirely, because it is often a token.
    If it is unclear where the login ends, everything after ``://`` is removed.
    """

    parts: list[str] = []
    position = 0
    for login in _url_logins(text):
        parts.append(text[position : login.start])
        user, has_password, _ = (login.userinfo or "").partition(":")
        parts.append(f"{user}:{REDACTED}" if has_password and user else REDACTED)
        position = login.end
    parts.append(text[position:])
    return "".join(parts)


def url_passwords(text: str) -> list[str]:
    """Return the password of every URL in ``text`` that clearly has one."""
    passwords = []
    for login in _url_logins(text):
        _, has_password, password = (login.userinfo or "").partition(":")
        if has_password and password:
            passwords.append(password)
    return passwords


class _UrlLogin(NamedTuple):
    """The part of a text to redact because a URL's login is in it."""

    start: int
    end: int
    # Without the "@". None when it is unclear where the login ends: then the
    # range covers the rest of the URL, so no part of a password is mistaken
    # for a host and shown.
    userinfo: str | None


def _url_logins(text: str) -> Iterator[_UrlLogin]:
    """Find the login in every URL in ``text``.

    In a well-formed URL it ends at the last ``@`` before any ``/``, ``?``, ``#``
    or whitespace. People also write passwords that contain those characters
    unescaped, so if what comes before them cannot be a host and port, the login
    goes on to the next ``@``.
    """
    schemes = list(_URL_SCHEME.finditer(text))
    for index, scheme in enumerate(schemes):
        start = scheme.end()
        limit = schemes[index + 1].start() if index + 1 < len(schemes) else len(text)
        line_end = text.find("\n", start, limit)
        limit = limit if line_end == -1 else line_end

        authority_end = _end(_AUTHORITY_END, text, start, limit)
        authority = text[start:authority_end]
        url_end = _end(_WHITESPACE, text, start, limit)
        at = text.rfind("@", start, authority_end)
        if at != -1:
            # A second "@" further on can be part of a path, or of the password.
            unclear = ":" in text[start:at] and "@" in text[authority_end:url_end]
        else:
            if ":" not in authority:
                continue
            # A host and port, unless the password starts with digits and a "/".
            unclear = _HOSTS.fullmatch(authority.rstrip(_TRAILING_PUNCTUATION)) is not None
            at = text.find("@", authority_end, url_end if unclear else limit)
            if at == -1:
                continue
            url_end = _end(_WHITESPACE, text, at, limit)
            unclear = unclear or "@" in text[at + 1 : url_end]
        yield _UrlLogin(start, url_end, None) if unclear else _UrlLogin(start, at, text[start:at])


def _end(pattern: re.Pattern[str], text: str, start: int, limit: int) -> int:
    match = pattern.search(text, start, limit)
    return match.start() if match else limit


def _redact_key_values(text: str) -> str:
    parts: list[str] = []
    position = 0
    while match := _KEY_SEPARATOR.search(text, position):
        parts.append(text[position : match.end()])
        position = match.end()
        if not is_sensitive_key(match["key"]):
            continue
        value = _VALUE.match(text, position)
        if value is None:
            continue
        quote = value[0][0] if value[0][0] in "\"'" else ""
        parts.append(f"{quote}{REDACTED}{quote}")
        position = value.end()
    parts.append(text[position:])
    return "".join(parts)


def _replace_known_values(text: str, known_values: Iterable[str]) -> str:
    values = sorted(
        {v for v in known_values if len(v) >= _MIN_KNOWN_VALUE_LENGTH and v != REDACTED},
        key=len,
        reverse=True,
    )
    if not values:
        return text
    # Replace only between existing placeholders, so a known value that happens
    # to be a substring of "[REDACTED]" cannot corrupt earlier redaction.
    pieces = text.split(REDACTED)
    for value in values:
        pieces = [piece.replace(value, REDACTED) for piece in pieces]
    return REDACTED.join(pieces)


def redact_text(text: str, known_values: Iterable[str] = ()) -> str:
    """Redact secrets from free text such as error messages or command output.

    Applies, in order: literal replacement of ``known_values`` (for example the
    values of sensitive variables in the current environment), ``KEY=value``
    style pairs whose key looks sensitive, and URL credentials.

    Pattern matching cannot catch every secret (for example a password passed
    as ``-pSECRET``), so prefer not to collect such text at all.
    """
    text = _replace_known_values(text, known_values)
    # Key/value pairs go before URLs: a URL whose username looks sensitive
    # (`token:...@host`) is then redacted entirely rather than partially.
    text = _redact_key_values(text)
    return redact_url_credentials(text)


def redact_json(value: Any, known_values: Iterable[str] = ()) -> Any:
    """Apply :func:`redact_text` to every string inside a JSON-like value.

    Used as a last line of defense on collected evidence and on everything
    sent to an AI provider. Keys are left alone: they are structural (service
    names, field names), and replacing a subtree because its key looks
    sensitive (a service called ``auth``) would break evidence paths.
    Producers must still allowlist what they collect.
    """
    known = tuple(known_values)
    if isinstance(value, str):
        return redact_text(value, known)
    if isinstance(value, dict):
        return {key: redact_json(item, known) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact_json(item, known) for item in value]
    return value


def sensitive_environment_values(environ: Mapping[str, str] | None = None) -> list[str]:
    """Values of the variables in ``environ`` (default: this process) that look secret.

    Passed as ``known_values`` to :func:`redact_text`, so a secret from the
    caller's own environment (an API key, a token) is removed wherever it
    appears, even in text that does not look like ``KEY=value``.
    """
    source = os.environ if environ is None else environ
    return [value for key, value in source.items() if value and is_sensitive_key(key)]


def redact_environment(environment: Mapping[str, str | None]) -> dict[str, str | None]:
    """Redact a service's environment variables.

    Values under sensitive keys become ``[REDACTED]``. Other values still go
    through :func:`redact_text`, which catches credentials in URLs and inline
    ``key=value`` options. ``None`` (declared but unset) is kept, because an
    unset variable is useful diagnostic information, and so is an empty value
    (``""``, for example from an unset interpolated variable), which is not a
    secret.
    """
    redacted: dict[str, str | None] = {}
    for key, value in environment.items():
        if value is None or value == "":
            redacted[key] = value
        elif is_sensitive_key(key):
            redacted[key] = REDACTED
        else:
            redacted[key] = redact_text(value)
    return redacted
