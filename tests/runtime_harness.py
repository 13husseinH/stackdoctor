"""Start Compose fixtures in an isolated, disposable environment.

Used only by tests marked `runtime` (opt in with --run-runtime). The fixtures
are broken on purpose; starting them is fault injection, so every run is
isolated:

- a unique project name per run (`sdrt-<fixture>-<random>`), so nothing is
  shared with other projects or earlier runs;
- every network is `internal: true`: containers can reach each other but not
  the internet or the host network;
- published host ports are removed (`ports: !reset []`), so nothing listens
  on the host and nothing collides with the host's own services;
- every container carries the label `dev.stackdoctor.test=runtime`;
- images are pinned by digest;
- `down -v --remove-orphans` always runs at the end, also on failure, and
  removes the containers, networks and volumes;
- every command has a timeout.

The fixture's own `api` image (`example/api:1.0`) does not exist. The override
replaces it with a client from the pinned PostgreSQL image that runs
`psql "$DATABASE_URL" -c 'select 1'` once: the same connection the real
service would make, so the client fails exactly the way the service would.
Only fake `SD_FAKE_SENTINEL_` credentials are involved.
"""

import json
import secrets
import subprocess
import time
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject

# postgres:17-alpine (multi-arch index), looked up with
# `docker buildx imagetools inspect postgres:17-alpine`.
POSTGRES_IMAGE = (
    "postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)
TEST_LABEL = "dev.stackdoctor.test"
COMMAND_TIMEOUT = 180
CLIENT_COMMAND = ["sh", "-c", "psql \"$$DATABASE_URL\" -X -q -c 'select 1'"]


class IsolatedProject:
    """One fixture, started under a unique project name and always torn down."""

    def __init__(self, compose_dir: Path, work_dir: Path) -> None:
        self.compose_dir = compose_dir
        self.name = f"sdrt-{compose_dir.name}-{secrets.token_hex(4)}"
        config = json.loads((compose_dir / "config.json").read_text(encoding="utf-8"))
        self.override = work_dir / "runtime.override.yaml"
        self.override.write_text(build_override(config), encoding="utf-8")
        self.base = [
            "docker",
            "compose",
            "--project-name",
            self.name,
            "--project-directory",
            str(compose_dir),
            "-f",
            str(compose_dir / "compose.yaml"),
            "-f",
            str(self.override),
        ]

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.compose("down", "--volumes", "--remove-orphans", "--timeout", "5")

    def compose(
        self, *args: str, timeout: float = COMMAND_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.base, *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def start(self, *services: str) -> subprocess.CompletedProcess[str]:
        return self.compose("up", "--detach", "--quiet-pull", *services)

    def wait_until_ready(self, service: str, user: str, timeout: float = 90) -> None:
        """Wait until PostgreSQL in ``service`` accepts TCP connections.

        `-h 127.0.0.1` skips the temporary socket-only server the image runs
        while it initializes, so "ready" means the final server.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            probe = self.compose(
                "exec", "-T", service, "pg_isready", "-h", "127.0.0.1", "-U", user, timeout=30
            )
            if probe.returncode == 0:
                return
            time.sleep(1)
        raise AssertionError(f"{service} did not become ready within {timeout:g}s")

    def wait_until_exited(self, service: str, timeout: float = 90) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.state(service)
            if state.get("State") == "exited":
                return state
            time.sleep(1)
        raise AssertionError(f"{service} did not exit within {timeout:g}s")

    def state(self, service: str) -> dict[str, Any]:
        listing = self.compose("ps", "--all", "--format", "json", service)
        lines = [line for line in listing.stdout.splitlines() if line.strip()]
        return json.loads(lines[0]) if lines else {}

    def networks_internal(self) -> dict[str, bool]:
        """Each of the project's networks, and whether Docker marks it internal."""
        listing = subprocess.run(
            [
                "docker",
                "network",
                "ls",
                "--filter",
                f"label=com.docker.compose.project={self.name}",
                "--format",
                "{{.Name}}",
            ],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=True,
        )
        result = {}
        for network in listing.stdout.split():
            inspect = subprocess.run(
                ["docker", "network", "inspect", "--format", "{{.Internal}}", network],
                capture_output=True,
                encoding="utf-8",
                timeout=60,
                check=True,
            )
            result[network] = inspect.stdout.strip() == "true"
        return result

    def project(self) -> ComposeProject:
        """The project as running: its unique name and the isolation override applied."""
        result = self.compose("config", "--format", "json")
        assert result.returncode == 0, result.stderr
        return parse_compose_config(json.loads(result.stdout))

    def run_client(self) -> subprocess.CompletedProcess[str]:
        """Run the `api` client once, without (re)starting its dependencies."""
        return self.compose("run", "--rm", "--no-deps", "-T", "api")

    def logs(self, service: str) -> str:
        return self.compose("logs", "--no-color", service).stdout


def build_override(config: dict[str, Any]) -> str:
    """The isolation override for one fixture, as YAML.

    Scalars are written as JSON strings, which YAML reads as-is; `!reset` is
    YAML-only, so the file is assembled as text.
    """
    lines = ["services:"]
    for name, spec in sorted(config["services"].items()):
        lines.append(f"  {name}:")
        image = spec.get("image") or ""
        if name == "api":
            lines += [
                f"    image: {json.dumps(POSTGRES_IMAGE)}",
                f"    command: {json.dumps(CLIENT_COMMAND)}",
                '    restart: "no"',
                "    environment:",
                '      PGCONNECT_TIMEOUT: "5"',
            ]
        elif image.startswith("postgres:"):
            lines.append(f"    image: {json.dumps(POSTGRES_IMAGE)}")
        lines += [
            "    ports: !reset []",
            "    labels:",
            f"      {TEST_LABEL}: runtime",
        ]
    lines.append("networks:")
    for network in sorted(config.get("networks") or {"default": None}):
        lines += [f"  {network}:", "    internal: true"]
    return "\n".join(lines) + "\n"
