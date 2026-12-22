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
import string
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, NamedTuple

REDACTED = "[REDACTED]"

# Start and end of something to hide in a text.
_Span = tuple[int, int]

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

# What a URL scheme can consist of. Wider than the standard (`_`), so that the
# password in a URL with an unusual scheme is still found.
_SCHEME_CHARACTERS = frozenset(string.ascii_letters + string.digits + "+.-_")
# Where the part with the login and host ends in a well-formed URL.
_AUTHORITY_END = re.compile(r"[\s/?#]")
_WHITESPACE = re.compile(r"\s")
# One or more `host` or `host:port`, separated by commas.
_HOSTS = re.compile(
    r"(?:[\w.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?"
    r"(?:,(?:[\w.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?)*"
)
_TRAILING_PUNCTUATION = "\"'`,;:.!)]}>"
_IPV6 = re.compile(r"\[[0-9A-Fa-f:.]+\]")
# A ":" after the host that is not followed by a port (or by nothing).
_NOT_A_PORT = re.compile(r":(?!\d{0,5}(?:[,;\"'`.!)\]}>]|$))")
# A host with a domain or a port, and not a version such as `v1.2`.
_FULL_HOST = re.compile(r"[\w\-]+(?:(?:\.[\w\-]+)*\.[A-Za-z]{2,}\b|:\d)")
_LOOPBACK = frozenset({"localhost", "127.0.0.1"})
# Logins outside URLs: `user:password@tcp(host)` (MySQL in Go) and
# `jdbc:oracle:thin:user/password@host`.
_GO_ADDRESS = re.compile(r"@(?:tcp|udp|unix)\d?\(")
_ORACLE_LOGIN = re.compile(r"jdbc:oracle:\w{1,16}:")
# How far to look back for the start of a login, to bound the work.
_MAX_LOGIN_LENGTH = 1024
_WORD_BREAK = re.compile(r"[\s\"']")

# `KEY=value`, `KEY: value`, `"KEY": "value"`, `--key=value`, `-Dkey=value`.
# Only the key and separator are matched here; the value is matched separately
# and only when the key is sensitive. Otherwise a non-sensitive key such as
# `error:` would swallow the next token (`X-Api-Key:`) as its value and hide
# the real secret that follows it. A key without a separator matches too, so
# that a long one is read once and not again from each `-` in it.
_KEY_SEPARATOR = re.compile(
    r"""(?<![A-Za-z0-9_.])
        (?P<key>[A-Za-z_][A-Za-z0-9_.\-]*+)
        (?P<sep>["']?\s*+[=:]\s*)?""",
    re.VERBOSE,
)
# A quoted string (with escaped quotes), or a run of characters up to a quote or
# whitespace. A quote that is never closed takes the rest of the line. `,`, `;`
# and `&` end the value only before whitespace, the end or another `key=`:
# elsewhere they can be part of the secret.
_VALUE = re.compile(
    r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|"[^"]*"|'[^']*'|["'][^\n]*
        |(?:[^\s,;&"']|[,;&]++(?![\s"']|$|[A-Za-z_][A-Za-z0-9_.\-]*\s*[=:]))+""",
    re.VERBOSE | re.DOTALL,
)

# Shell variables that `is_sensitive_key` matches (`PWD`, `AUTH`) but that hold
# paths. Hiding the current directory everywhere makes errors unreadable.
_PATH_VARIABLES = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK", "XAUTHORITY"})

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


class _Url(NamedTuple):
    """Where a URL is in a text, and where its login is."""

    start: int  # after "://"
    end: int  # of the part that is not read as `KEY: value` pairs
    # Of the login, without the "@". None if the URL has no login.
    login_end: int | None = None
    # It is not clear where the login ends. All of the URL is hidden then, so no
    # part of a password is mistaken for a host and shown.
    unclear: bool = False


def redact_url_credentials(text: str, *, one_value: bool = False) -> str:
    """Remove credentials from every URL in ``text``, keeping user, host and port.

    ``postgres://app:hunter2@db:5432/app`` becomes
    ``postgres://app:[REDACTED]@db:5432/app``. Userinfo without a password
    (``https://TOKEN@host``) is removed entirely, because it is often a token.
    If it is unclear where the login ends, everything after ``://`` is removed.
    """
    return _replace(text, _url_secrets(text, _urls(text, one_value=one_value)))


def url_passwords(text: str) -> list[str]:
    """Return the password of every URL in one value that clearly has one."""
    passwords = []
    for url in _urls(text, one_value=True):
        if url.login_end is not None and not url.unclear:
            password = text[url.start : url.login_end].partition(":")[2]
            if password:
                passwords.append(password)
    return passwords


def _urls(text: str, *, one_value: bool) -> list[_Url]:
    starts = _url_starts(text)
    return [
        _read_url(text, start, limit, one_value=one_value)
        for start, limit in zip(starts, [*(s - 3 for s in starts[1:]), len(text)], strict=False)
    ]


def _url_starts(text: str) -> list[int]:
    """Where the part after ``scheme://`` starts, for every URL in ``text``.

    A ``://`` inside the password of the URL before it does not start another.
    """
    starts: list[int] = []
    separator = text.find("://")
    while separator != -1:
        scheme = separator
        previous = starts[-1] if starts else 0
        while scheme > previous and text[scheme - 1] in _SCHEME_CHARACTERS:
            scheme -= 1
        has_scheme = scheme < separator
        if text.endswith("jdbc:", previous, scheme):
            scheme -= len("jdbc:")
        too_long = scheme - previous > _MAX_LOGIN_LENGTH
        if not starts or too_long or not _in_password(text[previous:scheme], has_scheme):
            starts.append(separator + 3)
        separator = text.find("://", separator + 3)
    return starts


def _in_password(before: str, has_scheme: bool) -> bool:
    """Whether a ``://`` that follows ``before``, the start of a URL, is part of it."""
    if not before:
        return True
    if "@" in before or "\n" in before:
        return False
    if _WHITESPACE.search(before):
        return not has_scheme
    authority = before[: _end(_AUTHORITY_END, before, 0, len(before))]
    return before == authority.rstrip(":") + ":" or (
        ":" in before and _HOSTS.fullmatch(authority.rstrip(_TRAILING_PUNCTUATION)) is None
    )


def _read_url(text: str, start: int, limit: int, *, one_value: bool) -> _Url:
    """Find the login of the URL that starts at ``start``.

    In a well-formed URL it ends at the last ``@`` before any ``/``, ``?``, ``#``
    or whitespace. People also write passwords that contain those characters
    unescaped, so if what comes before them cannot be a host and port, the login
    goes on to the next ``@``: on the same line, or anywhere in a single value.
    """
    if not one_value:
        line_end = text.find("\n", start, limit)
        limit = limit if line_end == -1 else line_end
    authority_end = _end(_AUTHORITY_END, text, start, limit)
    authority = text[start:authority_end]
    word_end = _end(_WHITESPACE, text, start, limit)

    def unclear(at: int) -> _Url:
        return _Url(start, _end(_WHITESPACE, text, at, limit), at, unclear=True)

    at = text.rfind("@", start, authority_end)
    if at != -1:
        host = text[at + 1 : authority_end]
        later = text.rfind("@", authority_end, limit)
        if later != -1 and (not host or host[-1] in ":="):
            return unclear(later)  # a password with "@ " or "@/" in it
        if _NOT_A_PORT.search(_IPV6.sub("", host)) and REDACTED not in host:
            return unclear(max(at, later))  # `user@corp:password`
        if ":" in text[start:at] and "@" in text[authority_end:word_end]:
            # That "@" can be part of a path, or of the password.
            return unclear(text.rfind("@", authority_end, word_end))
        return _Url(start, authority_end, at)

    if ":" not in authority:
        # `https://TOK/EN@host`, unless the first part is clearly a host.
        at = text.rfind("@", authority_end, word_end)
        if at == -1 or "." in authority or authority.lower() in _LOOPBACK:
            return _Url(start, authority_end)
        # `/@scope/pkg` and `/vue@3` are paths.
        is_login = text[at - 1] != "/" and _FULL_HOST.match(text, at + 1, word_end)
        return unclear(at) if is_login else _Url(start, authority_end)

    # A host and port, unless the password starts with digits and a "/".
    is_host = _HOSTS.fullmatch(authority.rstrip(_TRAILING_PUNCTUATION)) is not None
    at = text.find("@", authority_end, word_end if is_host else limit)
    if at == -1:
        # Not a host and no login: `scheme://token:...` is read as a pair.
        return _Url(start, authority_end if is_host else start)
    if is_host or "@" in text[at + 1 : _end(_WHITESPACE, text, at, limit)]:
        return unclear(at)
    return _Url(start, _end(_AUTHORITY_END, text, at, limit), at)


def _end(pattern: re.Pattern[str], text: str, start: int, limit: int) -> int:
    match = pattern.search(text, start, limit)
    return match.start() if match else limit


def _url_secrets(text: str, urls: Iterable[_Url]) -> Iterator[_Span]:
    for url in urls:
        if url.unclear:
            yield url.start, url.end
        elif url.login_end is not None:
            colon = text.find(":", url.start, url.login_end)
            # Without a user or a password, what is there is often a token.
            has_both = url.start < colon
            yield (colon + 1 if has_both else url.start), url.login_end


def _other_logins(text: str) -> Iterator[_Span]:
    for address in _GO_ADDRESS.finditer(text):
        start = address.start()
        while (
            start
            and not _WORD_BREAK.match(text[start - 1])
            and address.start() - start < _MAX_LOGIN_LENGTH
        ):
            start -= 1
        colon = text.find(":", start, address.start())
        if colon != -1 and not text.startswith("://", colon):
            yield colon + 1, address.start()
    word_end = 0
    for login in _ORACLE_LOGIN.finditer(text):
        if login.start() < word_end:
            continue
        word_end = _end(_WHITESPACE, text, login.end(), len(text))
        at = text.rfind("@", login.end(), word_end)
        slash = text.find("/", login.end(), max(at, login.end()))
        if slash != -1:
            yield slash + 1, at


def _key_values(text: str, urls: Iterable[_Url]) -> Iterator[_Span]:
    """The values of sensitive keys, except what looks like a key in a URL's login or host."""
    skipped = iter(urls)
    url = next(skipped, None)
    position = 0
    while match := _KEY_SEPARATOR.search(text, position):
        position = match.end()
        while url is not None and url.end <= match.start():
            url = next(skipped, None)
        if url is not None and url.start <= match.start():
            position = url.end
            continue
        if match["sep"] is None or not is_sensitive_key(match["key"]):
            continue
        value = _VALUE.match(text, position)
        if value is None:
            continue
        opened = value[0][0] in "\"'"
        closed = opened and len(value[0]) > 1 and value[0][-1] == value[0][0]
        yield value.start() + opened, value.end() - closed
        position = value.end()


def _occurrences(text: str, known_values: Iterable[str]) -> Iterator[_Span]:
    for value in {v for v in known_values if len(v) >= _MIN_KNOWN_VALUE_LENGTH}:
        start = text.find(value)
        while start != -1:
            yield start, start + len(value)
            start = text.find(value, start + len(value))


def _replace(text: str, secrets: Iterable[_Span]) -> str:
    """Replace every span, and everything between overlapping ones, once."""
    # Existing placeholders are kept whole, so redacting again changes nothing.
    placeholders = [(m.start(), m.end()) for m in re.finditer(re.escape(REDACTED), text)]
    merged: list[list[int]] = []
    for start, end in sorted([*secrets, *placeholders]):
        if start == end:
            continue
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    parts: list[str] = []
    position = 0
    for start, end in merged:
        parts += [text[position:start], REDACTED]
        position = end
    return "".join([*parts, text[position:]])


def redact_text(text: str, known_values: Iterable[str] = (), *, one_value: bool = False) -> str:
    """Redact secrets from free text such as error messages or command output.

    Hides ``known_values`` (for example the values of sensitive variables in the
    current environment), the values of ``KEY=value`` style pairs whose key looks
    sensitive, and URL credentials. All of them are found in the original text:
    hiding one first could make another unrecognizable. ``one_value`` says that
    the text is a single value, so a URL in it can contain line breaks.

    Pattern matching cannot catch every secret (for example a password passed
    as ``-pSECRET``), so prefer not to collect such text at all.
    """
    urls = _urls(text, one_value=one_value)
    return _replace(
        text,
        [
            *_url_secrets(text, urls),
            *_other_logins(text),
            *_key_values(text, urls),
            *_occurrences(text, known_values),
        ],
    )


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
    return [
        value
        for key, value in source.items()
        if value and is_sensitive_key(key) and key not in _PATH_VARIABLES
    ]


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
            redacted[key] = redact_text(value, one_value=True)
    return redacted
