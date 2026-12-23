"""Text that a program receives as it is written, although something else was meant.

Both checks need the original values, so `stackdoctor.discovery` runs them and
keeps only the names of the variables.
"""

import re
from collections.abc import Mapping

from stackdoctor.dependencies import names_a_host

_QUOTED = re.compile(r"""(["'])(?P<inner>(?:(?!\1)[^\\\s])+)\1""")
_NUMBER_OR_BOOLEAN = re.compile(r"-?\d+(?:\.\d+)?|true|false", re.IGNORECASE)
# Longer values are not addresses, and would take long to read.
_MAX_VALUE = 2000
# `host:port`, one or more, and `user:password@(host:port)/` as MySQL in Go has it.
_HOST_AND_PORT = r"[\w\-]*[A-Za-z][\w.\-]*:\d{1,5}"
_ADDRESS = re.compile(rf"{_HOST_AND_PORT}(?:,{_HOST_AND_PORT})*|\S*@(?:tcp|udp|unix)?\d?\(\S+")

# `$NAME` and `${NAME...}`. `docker compose config` prints the `$$` of the file.
_VARIABLE = re.compile(r"(?<!\$)\${1,2}(?:\{(?P<braced>\w+)|(?P<plain>\w+))")
# What can stand before a variable that is an argument, and not a part of a script:
# an option (`-p`, `--password=`), `NAME=`, or the start of a URL.
_BEFORE = re.compile(r"(?:-[\w\-]*=?|[\w.\-]+=|[A-Za-z][\w+.\-]*://[^\s{}]*)?")
# Programs that expand such a variable, or have variables of their own.
_INTERPRETER = re.compile(
    r"(?:ba|da|a|z|k|c|tc|fi)?sh|pwsh|powershell|cmd|busybox|envsubst|eval|make"
    r"|su|runuser|jq|mongo|mongosh|php|perl|ruby|python|node|awk|gawk|mawk|sed|tclsh|expect"
)


def quoted_variables(environment: Mapping[str, object]) -> tuple[str, ...]:
    """The variables whose value has quotes around it that no program expects.

    `- PORT="80"` in a Compose file does that. Only addresses, numbers and booleans
    count: quotes around other text can be meant, and some programs remove them.
    """
    return tuple(
        variable
        for variable, value in sorted(environment.items())
        if isinstance(value, str)
        and len(value) <= _MAX_VALUE
        and (quoted := _QUOTED.fullmatch(value))
        and _is_address_or_number(variable, quoted["inner"])
    )


def _is_address_or_number(variable: str, text: str) -> bool:
    return bool(
        _NUMBER_OR_BOOLEAN.fullmatch(text)
        or _ADDRESS.fullmatch(text)
        or names_a_host(variable, text)
    )


def unexpanded_variables(test: object, environment: Mapping[str, object]) -> tuple[str, ...]:
    """The service's variables that its health check passes on as text, such as `$NAME`.

    A test that starts with `CMD` runs without a shell. Other names are ignored: they
    could be part of a password (`pa$$word`), and must not be shown.
    """
    if not isinstance(test, list) or not test or test[0] != "CMD":
        return ()
    words = [str(word) for word in test[1:]]
    if any(_INTERPRETER.fullmatch(_program(word)) for word in words):
        return ()
    names = {
        match["braced"] or match["plain"]
        for word in words
        for match in _VARIABLE.finditer(word)
        if _BEFORE.fullmatch(word, 0, match.start()) and not re.search(r"\s", word)
    }
    return tuple(sorted(names & environment.keys()))


def _program(word: str) -> str:
    """The name of a program without its folder, version and `.exe`."""
    name = re.split(r"[/\\]", word)[-1].lower().removesuffix(".exe")
    return name.rstrip("0123456789.-")
