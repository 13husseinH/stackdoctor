"""Shared test configuration: fixture paths, sentinel secrets, opt-in markers."""

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BASIC_COMPOSE_DIR = FIXTURES_DIR / "compose" / "basic"

# Every fake credential in the `basic` Compose fixture. No StackDoctor output
# may ever contain any of them.
BASIC_FIXTURE_SECRETS = (
    "SD_FAKE_SENTINEL_DB_PASSWORD_0102",
    "SD_FAKE_SENTINEL_API_TOKEN_0103",
    "SD_FAKE_SENTINEL_STRIPE_KEY_0104",
    "SD_FAKE_SENTINEL_POSTGRES_PASSWORD_0105",
    "SD_FAKE_SENTINEL_HEALTHCHECK_0106",
)


@pytest.fixture
def basic_compose_dir() -> Path:
    return BASIC_COMPOSE_DIR


@pytest.fixture
def basic_fixture_secrets() -> tuple[str, ...]:
    return BASIC_FIXTURE_SECRETS


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-docker",
        action="store_true",
        default=False,
        help="Run tests marked `docker` (they need the Docker CLI with Compose v2).",
    )
    parser.addoption(
        "--run-runtime",
        action="store_true",
        default=False,
        help=(
            "Run tests marked `runtime`. They START containers from deliberately broken "
            "fixtures, isolated under unique project names on internal networks."
        ),
    )
    parser.addoption(
        "--run-gemini",
        action="store_true",
        default=False,
        help=(
            "Run tests marked `gemini`. They call the real Gemini API with the key in "
            "GEMINI_API_KEY (redacted fixture data only) and may use quota."
        ),
    )


def _docker_compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        completed = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _docker_daemon_available() -> bool:
    if not _docker_compose_available():
        return False
    try:
        completed = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Skip `docker` and `runtime` tests unless explicitly requested and actually
    # runnable, so the default run (and CI, which has no Docker requirement)
    # stays green. `docker` tests only need the CLI; `runtime` tests start
    # containers and need a running daemon.
    _skip_unless(config, items, "docker", "--run-docker", _docker_compose_available)
    _skip_unless(config, items, "runtime", "--run-runtime", _docker_daemon_available)
    _skip_unless(
        config, items, "gemini", "--run-gemini", lambda: bool(os.environ.get("GEMINI_API_KEY"))
    )


def _skip_unless(
    config: pytest.Config,
    items: list[pytest.Item],
    marker: str,
    option: str,
    available: Callable[[], bool],
) -> None:
    marked = [item for item in items if item.get_closest_marker(marker)]
    if not marked:
        return
    if not config.getoption(option):
        reason = f"needs {option}"
    elif not available():
        reason = (
            "GEMINI_API_KEY is not set"
            if marker == "gemini"
            else f"Docker is not available for `{marker}` tests"
        )
    else:
        return
    for item in marked:
        item.add_marker(pytest.mark.skip(reason=reason))
