"""Shared test configuration: fixture paths, sentinel secrets, the `docker` marker."""

import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BASIC_COMPOSE_DIR = FIXTURES_DIR / "compose" / "basic"

# Every fake credential in the `basic` Compose fixture. No StackDoctor output
# may ever contain any of them.
BASIC_FIXTURE_SECRETS = (
    "SD_FAKE_SENTINEL_URL_PASSWORD_0101",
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


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Skip `docker` tests unless explicitly requested and actually runnable, so
    # the default run (and CI, which has no Docker requirement) stays green.
    docker_items = [item for item in items if item.get_closest_marker("docker")]
    if not docker_items:
        return
    if not config.getoption("--run-docker"):
        reason = "needs --run-docker"
    elif not _docker_compose_available():
        reason = "Docker CLI with Compose v2 is not available"
    else:
        return
    for item in docker_items:
        item.add_marker(pytest.mark.skip(reason=reason))
