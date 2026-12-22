"""Tests for the secret redaction module."""

import time

import pytest

from stackdoctor.redaction import (
    REDACTED,
    is_sensitive_key,
    redact_environment,
    redact_json,
    redact_text,
    redact_url_credentials,
    sensitive_environment_values,
    url_passwords,
)

# Obviously fake sentinel values. Tests assert that these never survive redaction.
SENTINEL_PASSWORD = "SD_FAKE_SENTINEL_PASSWORD_0001"
SENTINEL_TOKEN = "SD_FAKE_SENTINEL_TOKEN_0002"


@pytest.mark.parametrize(
    "key",
    [
        "DB_PASSWORD",
        "db_password",
        "Db_Password",
        "db-password",
        "dbPassword",
        "DBPASSWORD",
        "POSTGRES_PASSWD",
        "GPG_PASSPHRASE",
        "MYSQL_PWD",
        "CLIENT_SECRET",
        "GITHUB_TOKEN",
        "accessToken",
        "API_KEY",
        "apiKey",
        "X-Api-Key",
        "AUTH_HEADER",
        "OAUTH_CLIENT_ID",
        "AWS_CREDENTIALS",
        "SSH_PRIVATE_KEY",
        "AWS_ACCESS_KEY_ID",
        "SENTRY_DSN",
        # `pass` and `key` as a whole segment or as a suffix.
        "DB_PASS",
        "SMTP_PASS",
        "smtp-pass",
        "smtpPass",
        "DBPASS",
        "STRIPE_KEY",
        "SIGNING_KEY",
        "signingKey",
        "SIGNINGKEY",
        "KEY",
        "PASS",
        # Fail closed: any whole `key` segment counts, even when harmless.
        "KEY_COUNT",
    ],
)
def test_sensitive_keys_are_detected(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "_",
        "PORT",
        "POSTGRES_USER",
        "POSTGRES_DB",
        "DATABASE_HOST",
        "LOG_LEVEL",
        "NODE_ENV",
        # `pass` and `key` inside a longer segment do not match.
        "PASSTHROUGH_MODE",
        "PASSENGER_COUNT",
        "KEYBOARD_LAYOUT",
        "KEYCLOAK_URL",
    ],
)
def test_ordinary_keys_are_not_flagged(key: str) -> None:
    assert not is_sensitive_key(key)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"postgres://app:{SENTINEL_PASSWORD}@db:5432/app",
            f"postgres://app:{REDACTED}@db:5432/app",
        ),
        (
            f"postgresql+psycopg://app:{SENTINEL_PASSWORD}@db/app",
            f"postgresql+psycopg://app:{REDACTED}@db/app",
        ),
        # A raw `@` inside the password.
        (
            "redis://cache:p@ss@redis:6379/0",
            f"redis://cache:{REDACTED}@redis:6379/0",
        ),
        # Empty username, password only.
        (f"redis://:{SENTINEL_PASSWORD}@redis:6379", f"redis://{REDACTED}@redis:6379"),
        # Userinfo without a password is treated as a token.
        (
            f"https://{SENTINEL_TOKEN}@github.com/org/repo",
            f"https://{REDACTED}@github.com/org/repo",
        ),
        # URL embedded in longer text.
        (
            f"connect failed: amqp://guest:{SENTINEL_PASSWORD}@mq:5672 refused",
            f"connect failed: amqp://guest:{REDACTED}@mq:5672 refused",
        ),
        # Nothing to redact.
        ("http://api:8080/health", "http://api:8080/health"),
        ("contact admin@example.com", "contact admin@example.com"),
    ],
)
def test_url_credentials_are_removed(text: str, expected: str) -> None:
    assert redact_url_credentials(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"DB_PASSWORD={SENTINEL_PASSWORD}", f"DB_PASSWORD={REDACTED}"),
        (f"smtp_pass: {SENTINEL_PASSWORD}", f"smtp_pass: {REDACTED}"),
        (f'"apiKey": "{SENTINEL_TOKEN}"', f'"apiKey": "{REDACTED}"'),
        (f"--password={SENTINEL_PASSWORD} --verbose", f"--password={REDACTED} --verbose"),
        (f"X-Api-Key: {SENTINEL_TOKEN}", f"X-Api-Key: {REDACTED}"),
        (f"-Dpassword={SENTINEL_PASSWORD}", f"-Dpassword={REDACTED}"),
        # A non-sensitive key must not swallow the sensitive pair that follows.
        (f"error: X-Api-Key: {SENTINEL_TOKEN}", f"error: X-Api-Key: {REDACTED}"),
        (f"service=api token={SENTINEL_TOKEN}", f"service=api token={REDACTED}"),
        # A sensitive key with no value is left as it is.
        ("required variable DB_PASSWORD:", "required variable DB_PASSWORD:"),
        ("LOG_LEVEL=debug", "LOG_LEVEL=debug"),
    ],
)
def test_sensitive_key_value_pairs_are_redacted(text: str, expected: str) -> None:
    assert redact_text(text) == expected


def test_url_with_sensitive_username_is_fully_redacted() -> None:
    # The key/value pass sees `token:...` first and removes the rest of the URL.
    # Losing the host is acceptable; leaking the secret is not.
    result = redact_text(f"postgres://token:{SENTINEL_PASSWORD}@db:5432")

    assert SENTINEL_PASSWORD not in result


def test_known_values_are_replaced_literally() -> None:
    text = f"interpolation failed near '{SENTINEL_PASSWORD}' in service api"

    result = redact_text(text, known_values=[SENTINEL_PASSWORD])

    assert result == f"interpolation failed near '{REDACTED}' in service api"


def test_short_known_values_are_ignored() -> None:
    # Replacing "ab" everywhere would destroy unrelated text.
    assert redact_text("tab cab", known_values=["ab"]) == "tab cab"


def test_known_value_inside_placeholder_does_not_corrupt_it() -> None:
    assert redact_text(f"DB_PASSWORD={REDACTED}", known_values=["REDA"]) == (
        f"DB_PASSWORD={REDACTED}"
    )


def test_environment_redaction() -> None:
    environment: dict[str, str | None] = {
        "Db_Password": SENTINEL_PASSWORD,
        "STRIPE_KEY": SENTINEL_TOKEN,
        "DATABASE_URL": f"postgres://app:{SENTINEL_PASSWORD}@db:5432/app",
        "JAVA_OPTS": f"-Xmx512m -Dpassword={SENTINEL_PASSWORD}",
        "POSTGRES_USER": "app",
        "UNSET_VARIABLE": None,
        "UNSET_TOKEN": None,
    }

    assert redact_environment(environment) == {
        "Db_Password": REDACTED,
        "STRIPE_KEY": REDACTED,
        "DATABASE_URL": f"postgres://app:{REDACTED}@db:5432/app",
        "JAVA_OPTS": f"-Xmx512m -Dpassword={REDACTED}",
        "POSTGRES_USER": "app",
        "UNSET_VARIABLE": None,
        "UNSET_TOKEN": None,
    }


def test_environment_redaction_does_not_mutate_input() -> None:
    environment: dict[str, str | None] = {"DB_PASSWORD": SENTINEL_PASSWORD}

    redact_environment(environment)

    assert environment == {"DB_PASSWORD": SENTINEL_PASSWORD}


IDEMPOTENCE_SAMPLES = [
    f"DB_PASSWORD={SENTINEL_PASSWORD}",
    f'"apiKey": "{SENTINEL_TOKEN}"',
    f"postgres://app:{SENTINEL_PASSWORD}@db:5432/app",
    f"redis://:{SENTINEL_PASSWORD}@redis:6379",
    f"https://{SENTINEL_TOKEN}@github.com/org/repo",
    f"postgres://token:{SENTINEL_PASSWORD}@db:5432",
    f"error: X-Api-Key: {SENTINEL_TOKEN}; DATABASE_URL=mysql://root:{SENTINEL_PASSWORD}@db",
    "nothing secret here: http://api:8080/health",
]


@pytest.mark.parametrize("text", IDEMPOTENCE_SAMPLES)
def test_text_redaction_is_idempotent(text: str) -> None:
    once = redact_text(text, known_values=[SENTINEL_PASSWORD])
    twice = redact_text(once, known_values=[SENTINEL_PASSWORD])

    assert twice == once
    assert SENTINEL_PASSWORD not in once
    assert SENTINEL_TOKEN not in once


@pytest.mark.parametrize("text", IDEMPOTENCE_SAMPLES)
def test_url_redaction_is_idempotent(text: str) -> None:
    once = redact_url_credentials(text)

    assert redact_url_credentials(once) == once


def test_environment_redaction_is_idempotent() -> None:
    environment: dict[str, str | None] = {
        "SMTP_PASS": SENTINEL_PASSWORD,
        "DATABASE_URL": f"postgres://app:{SENTINEL_PASSWORD}@db:5432/app",
        "LOG_LEVEL": "info",
        "UNSET": None,
    }

    once = redact_environment(environment)

    assert redact_environment(once) == once


def test_redact_json_redacts_strings_at_any_depth_and_keeps_keys() -> None:
    value = {
        "auth": {"url": "redis://:SD_FAKE_SENTINEL_JSON_0902@cache:6379/0"},
        "lines": ["ok", "api_key=SD_FAKE_SENTINEL_JSON_0902"],
        "count": 3,
        "none": None,
    }

    redacted = redact_json(value)

    assert "SD_FAKE_SENTINEL_JSON_0902" not in repr(redacted)
    assert list(redacted) == ["auth", "lines", "count", "none"]
    assert redacted["count"] == 3 and redacted["none"] is None
    assert redact_json(redacted) == redacted  # idempotent


def test_sensitive_environment_values() -> None:
    environ = {
        "STACKDOCTOR_GEMINI_API_KEY": "k-0001",
        "GEMINI_API_KEY": "k-1234",
        "PATH": "/usr/bin",
        "DB_PASSWORD": "",
        "TOKEN": "t-5678",
    }

    assert sensitive_environment_values(environ) == ["k-0001", "k-1234", "t-5678"]


def test_redact_json_with_known_values() -> None:
    value = {"error": ["failed with k-1234"], "count": 3}

    assert redact_json(value, ["k-1234"]) == {
        "error": [f"failed with {REDACTED}"],
        "count": 3,
    }


# --- Secrets that contain a delimiter ------------------------------------------------

# Two halves, so a test fails if either side of the delimiter survives.
LEFT, RIGHT = "SD_FAKE_SENTINEL_LEFT_0003", "SD_FAKE_SENTINEL_RIGHT_0004"


def assert_no_half(text: str) -> None:
    assert LEFT not in text
    assert RIGHT not in text


@pytest.mark.parametrize("delimiter", ["/", "?", "#", " ", "//", "/?#", ":", ",", "[", '"', "%2F"])
def test_a_delimiter_in_a_url_password_does_not_end_it(delimiter: str) -> None:
    password = f"{LEFT}{delimiter}{RIGHT}"

    text = f"failed: kafka://app:{password}@mq:9092/x refused"

    assert redact_text(text) == f"failed: kafka://app:{REDACTED}@mq:9092/x refused"
    assert url_passwords(text) == [password]


def test_a_delimiter_in_a_password_without_a_username() -> None:
    assert redact_text(f"redis://:{LEFT}/{RIGHT}@redis:6379") == f"redis://{REDACTED}@redis:6379"


@pytest.mark.parametrize(
    "text",
    [
        # It is not clear which "@" ends the password, so no host is kept.
        f"postgres://app:{LEFT}@x/{RIGHT}@db:5432/app",
        f"postgres://app:{LEFT}/x@{RIGHT}@db:5432/app",
        # Could be a host and port, or a user and a password that starts with digits.
        f"postgres://app:12/{RIGHT}@db:5432/app",
    ],
)
def test_an_ambiguous_url_is_redacted_entirely(text: str) -> None:
    assert redact_text(f"{text} refused") == f"postgres://{REDACTED} refused"
    assert url_passwords(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "http://api:8080/health",
        "http://api/@scope/pkg",
        "https://registry.example/@scope/pkg",
        "http://a:3000,http://b:5173 mail me@example.com",
        "mongodb://m1:27017,m2:27017/db",
        "http://[::1]:8080/x",
        '{"url": "http://api:8080", "mail": "me@example.com"}',
        "see http://api:8080: ask me@example.com",
        "http://api:8080/x and http://other/y@z",
    ],
)
def test_urls_without_credentials_are_kept(text: str) -> None:
    assert redact_text(text) == text


def test_one_url_does_not_hide_the_next() -> None:
    text = f"http://a:3000/x,redis://u:{LEFT}/{RIGHT}@cache:6379"

    assert redact_text(text) == f"http://a:3000/x,redis://u:{REDACTED}@cache:6379"


@pytest.mark.parametrize("delimiter", [",", ";", "&", ",;&"])
def test_a_delimiter_in_an_inline_value_does_not_end_it(delimiter: str) -> None:
    text = f"--password={LEFT}{delimiter}{RIGHT} --verbose"

    assert redact_text(text) == f"--password={REDACTED} --verbose"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"password={LEFT};host=db", f"password={REDACTED};host=db"),
        (f"?password={LEFT}&user=app", f"?password={REDACTED}&user=app"),
        (f"token={LEFT}, retrying", f"token={REDACTED}, retrying"),
        (f'"token": "{LEFT}\\"{RIGHT}", "a": 1', f'"token": "{REDACTED}", "a": 1'),
    ],
)
def test_an_inline_value_still_ends_before_the_next_pair(text: str, expected: str) -> None:
    assert redact_text(text) == expected


def test_long_hostile_text_is_redacted_quickly() -> None:
    # Quadratic matching would take minutes here.
    for text in ("password=" + ",;&" * 50_000 + "x", "http://a:b/" * 20_000 + "@"):
        started = time.monotonic()
        redact_text(text)
        assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "text",
    [
        f"kafka://u:{LEFT}/{RIGHT}@mq",
        f"kafka://u:{LEFT} {RIGHT}@mq",
        f"kafka://u:{LEFT}@x/{RIGHT}@mq",
        f"postgres://token:{LEFT},{RIGHT}/x@db",
        f"--password={LEFT}&{RIGHT}",
    ],
)
def test_redaction_with_delimiters_is_idempotent(text: str) -> None:
    once = redact_text(text)

    assert_no_half(once)
    assert redact_text(once) == once
