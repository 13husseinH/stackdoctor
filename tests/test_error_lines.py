"""The last useful error line of a log: what is chosen, and what is hidden in it."""

import pytest

from stackdoctor.discovery import parse_compose_config
from stackdoctor.errorlog import MAX_LINE, clean_text, last_error
from stackdoctor.redaction import REDACTED, KnownSecrets

SECRET = "correct horse 1601"
NONE = KnownSecrets()


def stamped(*lines: str) -> str:
    return "\n".join(
        f"2026-12-22T10:00:{i // 60:02d}.{i % 60:09d}Z {x}" for i, x in enumerate(lines)
    )


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (
            [
                "[System] [Server] starting as process 1",
                "[ERROR] [MY-000067] [Server] unknown variable 'default-auth=x'.",
                "[ERROR] [MY-010119] [Server] Aborting",
                "[System] [Server] Shutdown complete",
            ],
            # The value could be a secret; the name says enough.
            f"[ERROR] [MY-000067] [Server] unknown variable 'default-auth={REDACTED}",
        ),
        (
            [
                "Error: Cannot find module 'express'",
                "    at Module._load (node:internal/modules/cjs/loader:1)",
                "  code: 'MODULE_NOT_FOUND',",
                "Node.js v22.1.0",
                "npm error A complete log of this run can be found in: /root/x.log",
            ],
            "Error: Cannot find module 'express'",
        ),
        (
            ["Traceback (most recent call last):", '  File "a.py", line 1', "KeyError: 'DB_URL'"],
            "KeyError 'DB_URL'",
        ),
        (["panic: no config", "goroutine 1 [running]:", "exit status 2"], "panic: no config"),
        (
            ['nginx: [emerg] host not found in upstream "api"'],
            'nginx: [emerg] host not found in upstream "api"',
        ),
        (
            [
                "*** FATAL CONFIG FILE ERROR (Redis 7.4.12) ***",
                "Reading the configuration file, at line 2",
                ">>> 'requirepas \"x\"'",
                "Bad directive or wrong number of arguments",
            ],
            "Bad directive or wrong number of arguments",
        ),
        (["started", "listening on 80", "0 errors, 0 warnings", "no error"], None),
        ([], None),
    ],
)
def test_the_useful_line_is_chosen(lines: list[str], expected: str | None) -> None:
    assert last_error(stamped(*lines), "", NONE) == expected


def test_the_two_streams_are_read_in_order_of_time() -> None:
    out = "2026-12-22T10:00:02.000000000Z Error: second"
    err = "2026-12-22T10:00:01.000000000Z Error: first"

    assert last_error(out, err, NONE) == "Error: second"


@pytest.mark.parametrize(
    "line",
    [
        f"Error: login with {SECRET} refused",
        f"Error: login with {SECRET.replace(' ', '%20')} refused",
        "Error: login with \x1b[31mcorrect\x1b[0m horse 1601 refused",
        'Error: invalid password "somethingelse"',
        "Error: token Zk3vQ9xLm2Rt7YbN4cPw8HsD rejected",
        "Error: digest 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "Error: https://user:somethingelse@host/x failed",
        "Error: PASSWORD=somethingelse is invalid",
        "KeyError: 'somethingelse'",
    ],
)
def test_secrets_are_hidden(line: str) -> None:
    shown = last_error(stamped(line), "", KnownSecrets.of([SECRET]))

    assert shown is not None
    assert REDACTED in shown
    for secret in ("correct", "horse", "somethingelse", "Zk3v", "9f86"):
        assert secret not in shown


@pytest.mark.parametrize(
    ("secret", "written"),
    [
        ("fake\t1602", "fake\t1602"),
        ("fake\u00a01602", "fake\u00a01602"),
        ("fa\u200bke 1602", "fa\u200bke 1602"),
        ("fake  1602", "fake  1602"),
        ("fake\t1602", "fake\\t1602"),
        ("fa'ke 1602", "fa\\'ke 1602"),
        ("fake/1602 x", "fake/1602%20x"),
        ("fake/1602 x", "fake%2F1602%20x"),
        # Compose prints every $ twice.
        ("fake$$1602", "fake$1602"),
    ],
)
def test_other_ways_to_write_a_secret(secret: str, written: str) -> None:
    for show in (lambda t, k: last_error(stamped(t), "", k), clean_text):
        shown = show(f"Error: login with {written} refused", KnownSecrets.of([secret]))
        assert shown == f"Error: login with {REDACTED} refused"


def test_a_secret_that_is_not_utf8_does_not_crash() -> None:
    known = KnownSecrets.of(["p\udce4ssword1", "p\ud800ssword1"])

    assert known.hide("x p\udce4ssword1") == f"x {REDACTED}"


@pytest.mark.parametrize(
    "line",
    [
        "GET /missing.png 404",
        '1.2.3.4 - - "GET /not-found HTTP/1.1" 404',
        "INFO Unknown browser, using default",
        'level=info msg="file not found, using default"',
        "Error handler registered",
        "Loaded config: on_error=ignore",
        "[REDACTED]",
    ],
)
def test_ordinary_lines_are_not_errors(line: str) -> None:
    assert last_error(stamped(line), "", NONE) is None


def test_a_hidden_value_does_not_make_a_line_an_error() -> None:
    assert last_error(stamped("using failed 1603"), "", KnownSecrets.of(["failed 1603"])) is None


def test_a_secret_of_several_lines_is_hidden() -> None:
    name = "PRIVATE KEY"
    lines = [f"-----BEGIN {name}-----", "error", "MIIfailed", f"-----END {name}-----"]
    assert last_error(stamped(*lines), "", NONE) is None

    known = KnownSecrets.of(["first part\nerror part"])
    assert last_error(stamped("first part", "error part"), "", known) is None
    assert last_error(stamped("error: got error part"), "", known) == f"error: got {REDACTED}"


def test_untrusted_text_becomes_one_short_plain_line() -> None:
    text = "Error: \x1b]0;title\x07a\x00b\u202ec\u200bd\t" + "x " * 1000
    shown = last_error(stamped(text), "", NONE)

    assert shown is not None
    assert shown.startswith("Error: a bcd x x")
    assert shown.isprintable()
    assert len(shown) <= MAX_LINE


def test_a_line_that_is_too_long_is_left_out_and_not_cut_in_a_secret() -> None:
    assert last_error(stamped("Error: " + "y" * 5000), "", NONE) is None


def test_clean_text_hides_before_it_cuts() -> None:
    text = "x" * (MAX_LINE - 5) + " " + SECRET

    assert "corr" not in clean_text(text, KnownSecrets.of([SECRET]))


# --- What discovery knows ---------------------------------------------------------------


def test_discovery_remembers_secrets_only_to_hide_them() -> None:
    secrets = {
        "variable": "Fake 1601 variable",
        "url": "Fake/1601@url",
        "command": "Fake1601command",
        "content": "Fake1601content",
    }
    project = parse_compose_config(
        {
            "name": "demo",
            "services": {
                "db": {
                    "environment": {
                        "DB_PASSWORD": f'"{secrets["variable"]}"',
                        "DATABASE_URL": "postgres://app:Fake%2F1601%40url@db/app",
                        "DB_PASSWORD_FILE": "/run/secrets/db",
                    },
                    "command": ["redis-server", "--requirepass", secrets["command"]],
                    "entrypoint": ["mysql", "-pFake1601short", "-p3306"],
                    "healthcheck": {"test": ["CMD", "x", "--password", "Fake1601test"]},
                    "build": {"context": ".", "args": {"NPM_TOKEN": "Fake 1601 build"}},
                    "labels": {"app.password": "Fake 1601 label"},
                    "logging": {"options": {"splunk-token": "Fake 1601 logging"}},
                    "post_start": [{"environment": {"API_KEY": "Fake 1601 hook"}}],
                }
            },
            "configs": {"app": {"content": f"password: {secrets['content']}"}},
            "secrets": {"key": {"content": "Fake 1601 file"}},
            "volumes": {"nas": {"driver_opts": {"o": "username=x,password=Fake1601volume"}}},
            "x-common": {"api_token": "Fake 1601 extension"},
        },
        known_secrets=["Fake 1601 caller"],
    )

    words = ("caller", "file", "extension", "build", "label", "logging", "hook")
    more = [f"Fake 1601 {word}" for word in words]
    more += ["Fake1601volume", "Fake1601short", "Fake1601test", "Fake%2F1601%40url"]
    text = " | ".join([*secrets.values(), *more])
    hidden = project.known_secrets.hide(text)
    assert "1601" not in hidden
    assert project.known_secrets.hide("port 3306") == "port 3306"
    assert "/run/secrets/db" in project.known_secrets.hide("read /run/secrets/db")
    for shown in (repr(project), str(project.known_secrets), project.model_dump_json()):
        assert "1601" not in shown
