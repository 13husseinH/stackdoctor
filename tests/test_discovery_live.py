"""Live discovery against a real `docker compose` (opt in with --run-docker).

These tests detect drift between the captured fixture and what the installed
Compose version actually produces. They need only the Docker CLI with the
Compose plugin; `docker compose config` does not start containers.
"""

import json
from pathlib import Path

import pytest

from stackdoctor.discovery import discover, parse_compose_config

pytestmark = pytest.mark.docker


def test_live_discovery_matches_captured_fixture(basic_compose_dir: Path) -> None:
    captured = json.loads((basic_compose_dir / "config.json").read_text(encoding="utf-8"))

    live = discover(basic_compose_dir)

    assert live == parse_compose_config(captured)


def test_live_discovery_redacts_fixture_secrets(
    basic_compose_dir: Path, basic_fixture_secrets: tuple[str, ...]
) -> None:
    dumped = discover(basic_compose_dir).model_dump_json()

    for secret in basic_fixture_secrets:
        assert secret not in dumped
