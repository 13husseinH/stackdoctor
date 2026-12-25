"""Secret redaction for everything StackDoctor collects.

`docker compose config --format json` resolves environment variables, so its
output can contain real credentials. Every value that leaves the core engine
(CLI output, MCP tool results, logs, reports) must pass through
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

import json
import os
import re
import string
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple, Self
from urllib.parse import quote, unquote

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

# Words for values that are secret as a whole, but where a URL is an ordinary
# address (`WEBHOOK_URL=http://n8n:5678/`): its host and port are kept.
_SENSITIVE_UNLESS_URL_SUBSTRINGS = ("cookie", "jwt", "webhook", "bearer")
_SENSITIVE_UNLESS_URL_SEGMENTS = frozenset(
    {"cred", "creds", "keys", "otp", "pat", "pin", "pw", "salt", "sas", "seed"}
)

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEGMENT_SEPARATORS = re.compile(r"[^a-z0-9]+")

# What a URL scheme can consist of. Wider than the standard (`_`), so that the
# password in a URL with an unusual scheme is still found.
_SCHEME_CHARACTERS = frozenset(string.ascii_letters + string.digits + "+.-_")
# Where the part with the login and host ends in a well-formed URL.
_AUTHORITY_END = re.compile(r"[\s/?#]")
_WHITESPACE = re.compile(r"\s+")
_SCHEME = re.compile(r"[A-Za-z0-9+.\-_:]+://")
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
# Logins outside URLs: `user:password@tcp(host)` (MySQL in Go, also without `tcp`) and
# `jdbc:oracle:thin:user/password@host`.
_GO_ADDRESS = re.compile(r"@(?:(?:tcp|udp|unix)\d?)?\(")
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
        (?P<sep>(?:\\{0,3}["'])?\s*+[=:]\s*(?:[bu](?=["']))?)?""",
    re.VERBOSE,
)
# A quoted string (with escaped quotes, also as the shell writes them: `'\\''`), a
# string in quotes that are themselves escaped, text in braces, or a run of
# characters up to whitespace. A quote that is never closed takes the rest of the
# line. `,`, `;` and `&` end a run only before whitespace, the end or another
# `key=`, and a quote only where it can close a string: elsewhere they can be part
# of the secret.
_VALUE = re.compile(
    r"""\[REDACTED\](?=[}\])])|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'(?:\\''[^']*')*|"[^"]*"|'[^']*'|["'][^\n]*
        |\\+["'](?:[^"'\\]|\\(?!["'\\]))*+|\{[^{}\n]*\}
        |(?:[^\s,;&"'\\]|\\[ ]?|["'](?=[^\s"',;:&\])}<>])
            |[,;&]++(?![\s"']|$|[A-Za-z_][A-Za-z0-9_.\-]*\s*[=:]
                |(?i:data\ source|initial\ catalog|user\ id)=))+""",
    re.VERBOSE | re.DOTALL,
)
# One setting of a connection string: `Password=two words;`. Its value is in quotes or
# braces (written twice inside it), or ends where the next setting starts, not at a
# space. The settings of Redis for .NET have `,` between them.
_SETTING_KEY = r"\s{0,40}[A-Za-z_][\w.\-\s]{0,60}="
_QUOTED_SETTING = (
    r"""\s{0,40}(?:"(?:[^"]|"")*+"|'(?:[^']|'')*+'|\{(?:[^}]|\}\})*+\})(?=\s{0,40}(?:;|$))"""
)
_SETTING = re.compile(
    rf"""(?:^\s{{0,40}}["']?|;)(?P<key>{_SETTING_KEY})"""
    rf"(?P<value>{_QUOTED_SETTING}|(?:[^;]|;(?!\s*$|{_SETTING_KEY}))*)"
)
_COMMA_SETTING = re.compile(
    rf",(?P<key>{_SETTING_KEY})(?P<value>(?:[^,;]|[,;](?!\s*$|{_SETTING_KEY}))*)"
)
_INNER_KEY = re.compile(_SETTING_KEY)
_OPENING_QUOTE = re.compile(r"""\\*["']""")
# Between `--password` and its value: a space, or the next item of a JSON list.
_OPTION_GAP = re.compile(r"""[ \t]+(?=[^\s\-])|["']\s*,\s*(?=["'][^\-])""")
# `Authorization: Bearer TOKEN`: the secret is the second word.
_AUTH_SCHEMES = frozenset({"basic", "bearer", "digest", "token"})
_AUTH_HEADER = re.compile(r"\b(?:bearer|basic)[ \t]+(?P<value>[\w.~+/=\-]{8,})", re.IGNORECASE)

# Secrets recognizable by their form, whatever the name of the variable is.
_TOKEN = re.compile(
    r"""(?<![A-Za-z0-9])(?:
        gh[pousr]_[A-Za-z0-9]{20,} | github_pat_\w{20,} | glpat-[\w\-]{16,}   # GitHub, GitLab
        | (?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,} | whsec_[\w+/=]{16,}       # Stripe
        | sk-(?=[\w\-]{0,60}\d)[\w\-]{20,} | gsk_\w{20,} | hf_[A-Za-z0-9]{20,}  # AI providers
        | A(?:KI|SI)A[A-Z0-9]{16}(?![A-Za-z0-9]) | AIza[\w\-]{35}            # AWS, Google
        | xox[a-z]-[\w\-]{10,} | xapp-[\w\-]{10,}                           # Slack
        | npm_[A-Za-z0-9]{30,} | pypi-[\w\-]{20,} | dckr_pat_[\w\-]{20,}    # Package registries
        | SG\.[\w\-]{16,64}\.[\w\-]{16,} | tskey-[\w\-]{16,} | hvs\.[\w\-]{20,}
      )
      | (?<![\w\-])eyJ[\w\-]{10,}+(?:\.[\w\-]*+){1,4}                      # JSON Web Token
    """,
    re.VERBOSE,
)
# The part of a URL that alone gives access. What is before it is kept.
_URL_SECRET = re.compile(
    r"""(?:hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/
          |discord(?:app)?\.com/api/(?:v\d{1,3}/)?webhooks/
          |\.webhook\.office\.com/
          |api\.telegram\.org/(?:file/)?bot
          |[?&](?:sig|signature)=)
        (?P<value>[^\s"'<>,;&?]+)""",
    re.VERBOSE | re.IGNORECASE,
)
_PRIVATE_KEY_START = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}-----")

# Shell variables that `is_sensitive_key` matches (`PWD`, `AUTH`) but that hold
# paths. Hiding the current directory everywhere makes errors unreadable.
_PATH_VARIABLES = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK", "XAUTHORITY"})

# Known secret values shorter than this are not replaced literally: they would
# match innocent text too often.
_MIN_KNOWN_VALUE_LENGTH = 4
# In results, where a hidden host or user name means a missed problem, only
# values are replaced that cannot be ordinary words or addresses.
_MIN_DISTINCTIVE_LENGTH = 8
_ORDINARY_VALUE = re.compile(r"[a-z]{1,12}|\d+|[A-Za-z][A-Za-z0-9+.\-]*://.*", re.DOTALL)


def is_sensitive_key(key: str) -> bool:
    """Whether a variable or field with this name can hold a secret."""
    segments = _segments(key)
    return _is_always_sensitive(segments) or _is_sensitive_unless_url(segments)


def _segments(key: str) -> list[str]:
    """The words of a key, without a number at the end: `apiKey2` is `api`, `key`."""
    spaced = _CAMEL_BOUNDARY.sub("_", key).lower()
    words = (word.rstrip(string.digits) for word in _SEGMENT_SEPARATORS.split(spaced))
    return [word for word in words if word]


def _is_sensitive_unless_url(segments: Sequence[str]) -> bool:
    compact = "".join(segments)
    return any(word in compact for word in _SENSITIVE_UNLESS_URL_SUBSTRINGS) or any(
        word in _SENSITIVE_UNLESS_URL_SEGMENTS for word in segments
    )


def _is_always_sensitive(segments: Sequence[str]) -> bool:
    compact = "".join(segments)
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


def _end_of(pattern: re.Pattern[str], text: str, start: int) -> int:
    match = pattern.search(text, start)
    return match.end() if match else len(text)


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
    previous = 0
    for address in _GO_ADDRESS.finditer(text):
        start = address.start()
        while (
            start > previous
            and not _WORD_BREAK.match(text[start - 1])
            and address.start() - start < _MAX_LOGIN_LENGTH
        ):
            start -= 1
        colon = text.find(":", start, address.start())
        if colon != -1 and not text.startswith("://", colon):
            yield colon + 1, address.start()
        previous = address.end()
    word_end = 0
    for login in _ORACLE_LOGIN.finditer(text):
        if login.start() < word_end:
            continue
        word_end = _end(_WHITESPACE, text, login.end(), len(text))
        at = text.rfind("@", login.end(), word_end)
        slash = text.find("/", login.end(), max(at, login.end()))
        if slash != -1:
            yield slash + 1, at


def _recognizable(text: str) -> Iterator[_Span]:
    """Secrets with a known form, such as `ghp_...` or a private key."""
    for token in _TOKEN.finditer(text):
        yield token.span()
    for part in _URL_SECRET.finditer(text):
        yield part.span("value")
    for header in _AUTH_HEADER.finditer(text):
        # Not "Basic authentication failed".
        if not (header["value"].isalpha() and header["value"][1:].islower()):
            yield header.span("value")
    position = 0
    while begin := _PRIVATE_KEY_START.search(text, position):
        position = _end_of(_PRIVATE_KEY_END, text, begin.end())
        yield begin.start(), position


def _key_values(text: str, urls: Iterable[_Url]) -> Iterator[_Span]:
    """The values of sensitive keys, except what looks like a key in a URL's login or host."""
    skipped = iter(urls)
    url = next(skipped, None)
    sensitive: dict[str, bool] = {}  # a log repeats the same few words
    position = 0
    while match := _KEY_SEPARATOR.search(text, position):
        position = match.end()
        while url is not None and url.end <= match.start():
            url = next(skipped, None)
        if url is not None and url.start <= match.start():
            position = url.end
            continue
        key = match["key"]
        if key not in sensitive:
            sensitive[key] = is_sensitive_key(key)
        if not sensitive[key]:
            continue
        if match["sep"] is None:
            is_option = text.startswith("--", max(match.start() - 2, 0))
            gap = _OPTION_GAP.match(text, position) if is_option else None
            if gap is None:
                continue
            position = gap.end()
        value = _VALUE.match(text, position)
        if value is None:
            continue
        quote = _OPENING_QUOTE.match(value[0])
        start, end = value.span()
        if quote:
            start += quote.end()
            if start < end and len(quote[0]) == 1 and value[0][-1] == quote[0]:
                end -= 1
        elif value[0].lower() in _AUTH_SCHEMES:
            space = _WHITESPACE.match(text, end)
            credentials = _VALUE.match(text, space.end()) if space else None
            end = credentials.end() if credentials else end
            position = end
            yield start, end
            continue
        yield start, end
        position = value.end()


def _settings(text: str) -> Iterator[_Span]:
    """The values of sensitive settings in a connection string."""
    patterns = [
        pattern for sign, pattern in ((";", _SETTING), (",", _COMMA_SETTING)) if sign in text
    ]
    for pattern in patterns:
        for setting in pattern.finditer(text):
            key, (start, end) = setting["key"], setting.span("value")
            # `ConnectionString=Password=x`: the setting is in the value of another one.
            while not is_sensitive_key(key) and (inner := _INNER_KEY.match(text, start, end)):
                key, start = inner[0], inner.end()
            if is_sensitive_key(key):
                while start < end and text[start].isspace():
                    start += 1
                yield start, end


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
    return _replace(
        text, [*_secrets_in(text, one_value=one_value), *_occurrences(text, known_values)]
    )


def _secrets_in(text: str, *, one_value: bool) -> Iterator[_Span]:
    urls = _urls(text, one_value=one_value)
    yield from _url_secrets(text, urls)
    yield from _other_logins(text)
    yield from _recognizable(text)
    yield from _key_values(text, urls)
    if one_value and "=" in text:
        yield from _settings(text)


# Colors, cursor movements, window titles and the like.
_TERMINAL_CODE = re.compile(
    r"\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b."
)


def plain_text(text: str) -> str:
    """Without terminal codes and invisible characters. Other control characters become spaces."""
    if text.isprintable():
        return text
    text = _TERMINAL_CODE.sub("", text)
    return "".join(
        char if char.isprintable() else "" if unicodedata.category(char) == "Cf" else " "
        for char in text
    )


@dataclass(frozen=True, repr=False)
class KnownSecrets:
    """Secret values that can be hidden in a text, and are not meant to be read.

    Printing this object shows none of them.
    """

    _values: frozenset[str] = frozenset()

    @classmethod
    def of(cls, values: Iterable[str]) -> Self:
        """From ``values``, also in the other ways a program may write them."""
        found: set[str] = set()
        for value in values:
            # Compose prints every `$` twice.
            for text in {value, value.replace("$$", "$")}:
                bare = text.strip().strip("\"'")
                found |= {text, bare, unquote(bare)}
                # A variable in the shell can have bytes that are not UTF-8.
                found |= {quote(bare, safe, errors="surrogatepass") for safe in ("/", "")}
                found |= {json.dumps(bare)[1:-1], repr(bare)[1:-1], bare.replace("'", "\\'")}
                # As it is after `plain_text`.
                found |= {plain_text(bare), " ".join(plain_text(bare).split())}
                lines = (line.strip() for line in text.splitlines())
                found |= {line for line in lines if len(line) >= _MIN_DISTINCTIVE_LENGTH}
        return cls(frozenset(v for v in found if len(v) >= _MIN_KNOWN_VALUE_LENGTH))

    def hide(self, text: str) -> str:
        """Redact ``text``, and every one of these values in it."""
        return redact_text(text, self._values)

    def __repr__(self) -> str:
        return f"KnownSecrets({len(self._values)} values)"


# `mysql -pSECRET`. Not `-p5432`, which is a port.
_SHORT_OPTION = re.compile(r"(?:^|\s)-[pPa](?!\d+(?:\s|$))([^\s\-=]\S*)")


def secrets_in_config(value: object, key: str = "") -> Iterator[str]:
    """Every value in a raw configuration that is, or looks like, a secret."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from secrets_in_config(item, str(name))
    elif isinstance(value, list):
        # A command: an option and its value are two words.
        yield from _secrets_in_text(" ".join(str(item) for item in value))
        for item in value:
            yield from secrets_in_config(item)
    elif isinstance(value, str | int) and not isinstance(value, bool):
        text = str(value)
        if is_sensitive_key(key) and not key.upper().endswith("_FILE"):
            yield text
        yield from _secrets_in_text(text)


def _secrets_in_text(text: str) -> Iterator[str]:
    for start, end in _secrets_in(text, one_value=True):
        yield text[start:end]
    for option in _SHORT_OPTION.finditer(text):
        yield option[1]


def redact_json(value: Any, known_values: Iterable[str] = ()) -> Any:
    """Apply :func:`redact_text` to every string inside a JSON-like value.

    Used as a last line of defense on collected evidence. Keys are left alone:
    they are structural (service names, field names), and replacing a subtree
    because its key looks sensitive (a service called ``auth``) would break evidence paths.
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


def distinctive_secrets(values: Iterable[str], names: Collection[str] = ()) -> list[str]:
    """Those of ``values`` that can be hidden in results without hiding other things.

    A password such as `postgres` is often also a user, a database or a host, so
    words, numbers, URLs and ``names`` (of services) are left out.
    """
    return [
        value
        for value in values
        if len(value) >= _MIN_DISTINCTIVE_LENGTH
        and value not in names
        and not _ORDINARY_VALUE.fullmatch(value)
    ]


def _address_only(value: str) -> str | None:
    """A URL without the secrets that can be in it, or None for anything else."""
    urls = _urls(value, one_value=True)
    if len(urls) != 1 or urls[0].unclear or not _SCHEME.fullmatch(value, 0, urls[0].start):
        return None
    url = urls[0]
    host_start = url.start if url.login_end is None else url.login_end + 1
    if not _HOSTS.fullmatch(value, host_start, url.end):
        return None
    address = redact_url_credentials(value[: url.end], one_value=True)
    rest = value[url.end :]
    return address + (rest if len(rest) < 2 else rest[0] + REDACTED)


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
            address = None if _is_always_sensitive(_segments(key)) else _address_only(value)
            redacted[key] = address or REDACTED
        else:
            redacted[key] = redact_text(value, one_value=True)
    return redacted
