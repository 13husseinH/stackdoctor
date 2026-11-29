"""Shared test configuration: fixture paths, sentinel secrets, opt-in markers."""

import os
import shutil
import subprocess
import urllib.request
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
    for marker, (option, needs, _) in LIVE_PROVIDERS.items():
        parser.addoption(
            option,
            action="store_true",
            default=False,
            help=(
                f"Run tests marked `{marker}`. They call a real model ({needs}) with "
                "redacted fixture data only, and may use quota."
            ),
        )


OLLAMA_MODELS_URL = "http://localhost:11434/v1/models"


def _ollama_running() -> bool:
    try:
        with urllib.request.urlopen(OLLAMA_MODELS_URL, timeout=3):
            return True
    except OSError:
        return False


def _environment_has(*names: str) -> Callable[[], bool]:
    return lambda: all(os.environ.get(name) for name in names)


def _environment_has_any(*names: str) -> Callable[[], bool]:
    return lambda: any(os.environ.get(name) for name in names)


# Opt-in tests against real providers: marker -> (option, what it needs, check).
# Never run in CI.
LIVE_PROVIDERS: dict[str, tuple[str, str, Callable[[], bool]]] = {
    "gemini": (
        "--run-gemini",
        "STACKDOCTOR_GEMINI_API_KEY or GEMINI_API_KEY",
        _environment_has_any("STACKDOCTOR_GEMINI_API_KEY", "GEMINI_API_KEY"),
    ),
    "groq": ("--run-groq", "GROQ_API_KEY", _environment_has("GROQ_API_KEY")),
    "anthropic": (
        "--run-anthropic",
        "ANTHROPIC_API_KEY",
        _environment_has("ANTHROPIC_API_KEY"),
    ),
    "ollama": ("--run-ollama", f"an Ollama server at {OLLAMA_MODELS_URL}", _ollama_running),
    "openai_compatible": (
        "--run-openai-compatible",
        "STACKDOCTOR_LIVE_BASE_URL and STACKDOCTOR_LIVE_MODEL",
        _environment_has("STACKDOCTOR_LIVE_BASE_URL", "STACKDOCTOR_LIVE_MODEL"),
    ),
}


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
    for marker, (option, needs, available) in LIVE_PROVIDERS.items():
        _skip_unless(config, items, marker, option, available, needs)


def _skip_unless(
    config: pytest.Config,
    items: list[pytest.Item],
    marker: str,
    option: str,
    available: Callable[[], bool],
    needs: str = "",
) -> None:
    marked = [item for item in items if item.get_closest_marker(marker)]
    if not marked:
        return
    if not config.getoption(option):
        reason = f"needs {option}"
    elif not available():
        reason = f"needs {needs}" if needs else f"Docker is not available for `{marker}` tests"
    else:
        return
    for item in marked:
        item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture(autouse=True)
def _never_start_holmesgpt(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may start the real HolmesGPT: it would call a model with real keys.

    Benchmark tests pass a fake runner and an explicit path instead.
    """

    def refuse() -> str:
        raise AssertionError("a test tried to start the real HolmesGPT")

    monkeypatch.setattr("stackdoctor.benchmark.holmes.find_holmes", refuse)
