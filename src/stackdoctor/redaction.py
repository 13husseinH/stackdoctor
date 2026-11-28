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
from collections.abc import Iterable, Mapping
from typing import Any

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

# `scheme://userinfo@`. Greedy userinfo stops at the last `@` before any `/`,
# `?`, `#` or whitespace, so a raw `@` inside a password is still covered.
_URL_USERINFO = re.compile(
    r"(?P<scheme>\b[A-Za-z][A-Za-z0-9+.\-]*://)(?P<userinfo>[^\s/?#]+)@",
)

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
# A quoted string or a run of characters up to whitespace or a delimiter.
_VALUE = re.compile(r""""[^"]*"|'[^']*'|[^\s,;&"']+""")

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
    """

    def replace(match: re.Match[str]) -> str:
        user, has_password, _ = match["userinfo"].partition(":")
        userinfo = f"{user}:{REDACTED}" if has_password and user else REDACTED
        return f"{match['scheme']}{userinfo}@"

    return _URL_USERINFO.sub(replace, text)


def url_passwords(text: str) -> list[str]:
    """Return the password of every URL in ``text`` that has one."""
    passwords = []
    for match in _URL_USERINFO.finditer(text):
        _, has_password, password = match["userinfo"].partition(":")
        if has_password and password:
            passwords.append(password)
    return passwords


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
