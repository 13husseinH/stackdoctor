<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/stackdoctor-logo-dark.svg">
  <img alt="StackDoctor logo: stacked containers with a heartbeat line" src="docs/assets/stackdoctor-logo-light.svg" width="160">
</picture>

<h1>StackDoctor</h1>

<p><strong>Every stack needs a doctor.</strong></p>

<p>Integration validation and root cause analysis for containerized applications.</p>

<p>
  <a href="#why-stackdoctor">Overview</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="#development">Development</a> ·
  <a href="#contributing">Contributing</a> ·
  <a href="#security">Security</a>
</p>

</div>

> [!WARNING]
> StackDoctor is in **pre-alpha**. Today it can discover a Docker Compose
> project with secrets redacted, from the CLI (`stackdoctor scan`) or from an
> MCP client (`stackdoctor mcp`). Everything else on this page is planned and
> is labeled as such.

## Why StackDoctor

Every container in your stack reports **healthy**. Yet the API can't reach
PostgreSQL, because its connection string points at `localhost` instead of the
`db` service.

Health checks look at services one at a time. The failures that hurt most live
*between* services: wrong hostnames, services on different networks, missing
environment variables, dependencies that start too late.

StackDoctor is being built to find those integration failures systematically:

- **Discover** how the services in a Docker Compose stack depend on each other.
- **Validate** configuration and verify that services can actually talk.
- **Diagnose** failures with findings that point to the evidence collected,
  using any LLM provider you choose, or none at all for validation.

## How it will work

A deterministic engine does the real work. AI agents, whether StackDoctor's
own or an external one, only reach it through the same MCP tools, and secrets
are redacted before anything leaves the engine.

```mermaid
flowchart TB
    agent["StackDoctor agent<br/>own loop, any LLM provider"]
    external["External agents<br/>HolmesGPT, Claude, ..."]
    mcp["MCP interface<br/>official Python SDK"]
    cli["CLI<br/>Typer"]
    engine["Deterministic validation engine<br/>discovery, dependency map, config checks,<br/>connectivity, evidence, secret redaction"]

    agent -- "same MCP tools" --> mcp
    external -- "same MCP tools" --> mcp
    mcp --> engine
    cli --> engine
```

Design details are in [docs/architecture.md](docs/architecture.md).

## Status

| Implemented | Planned |
|---|---|
| CLI: `--help`, `--version`, `python -m stackdoctor` | Dependency mapping and configuration validation |
| Docker Compose service discovery (`stackdoctor scan`) | Live connectivity and PostgreSQL diagnostics |
| Secret redaction in the core engine | Independent, model-agnostic AI investigation agent |
| MCP server for external AI agents (`stackdoctor mcp`) | |
| CI on Linux and Windows, Python 3.12 and 3.13 | |
| Strict typing, linting, tests, and secret scanning hooks | |
| | Structured, evidence-backed reports |
| | Isolated fault injection and GitHub Actions deployment validation |

## Usage

`stackdoctor scan` discovers the services, ports, networks, dependencies,
healthchecks and environment of a Docker Compose project. It needs the Docker
CLI with the Compose plugin, but no running containers and no AI API key. It is
read-only: it runs `docker compose config` and never starts or changes
anything.

The output ends with a dependency map. Declared dependencies come from
`depends_on`, `links` and `network_mode: service:<name>`. Inferred ones come
from environment variables that name another service: connection URLs such as
`DATABASE_URL=postgres://…@db:5432/app`, and `*_HOST` / `*_ADDR` variables
with an optional matching `*_PORT`. A host is matched against service names,
network aliases and container names. In `--json` output, the map is the
`dependencies` list.

```bash
stackdoctor scan                          # project in the current directory
stackdoctor scan path/to/project          # project in another directory
stackdoctor scan -f compose.yaml -f compose.prod.yaml   # explicit Compose files
stackdoctor scan --json                   # machine-readable output
```

Secrets are redacted before anything is printed: values of sensitive variables
(passwords, tokens, keys) become `[REDACTED]`, and passwords in connection URLs
are removed while the host and port are kept. Healthcheck commands are not
shown at all, because they can contain inline credentials. On failure, `scan`
prints a redacted error to stderr and exits with code 1.

### Connecting an MCP client

`stackdoctor mcp` runs an [MCP](https://modelcontextprotocol.io) server over
stdio. It offers one read-only tool, `discover_compose_project`, which returns
the same redacted result as `stackdoctor scan --json`. Agents such as Claude or
HolmesGPT can call it.

The tool only reaches projects inside the allowed roots. Paths are resolved,
including `..` and symlinks, before they are checked. Desktop clients start
servers from an unpredictable working directory, so always pass `--root`
explicitly. For example, in Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "stackdoctor": {
      "command": "uv",
      "args": [
        "--directory", "/absolute/path/to/stackdoctor",
        "run", "stackdoctor", "mcp",
        "--root", "/absolute/path/to/your/projects"
      ]
    }
  }
}
```

`--root` can be repeated. `--timeout` (default 30 seconds) bounds each
`docker compose config` call, and clients cannot change it. If the client
cannot find `uv`, use its absolute path as `command`.

MCP clients usually start servers with only a few environment variables. If the
tool reports `unknown flag: --format`, Docker cannot find its Compose plugin in
that environment. On Windows, add `"env": {"ProgramFiles": "C:\\Program Files"}`
to the server entry; Docker uses that variable to find
`C:\Program Files\Docker\cli-plugins`.

### Planned

> [!NOTE]
> **Planned, not yet implemented.** The interface may change.

```bash
stackdoctor validate                     # check configuration and connectivity
stackdoctor diagnose --provider openai   # AI-assisted root cause analysis
```

`validate` is designed to work without any AI API key.

<!-- Demo GIF goes here once M1 works (for example recorded with charmbracelet/vhs). -->

## Roadmap

- [x] **M0**: Project infrastructure and development setup
- [x] **M1**: Docker Compose discovery, secret redaction, and minimal MCP server
- [ ] **M2**: Dependency mapping, configuration validation, and first fault scenarios
- [ ] **M3**: Live connectivity, PostgreSQL diagnostics, and structured evidence
- [ ] **M4**: Independent agentic AI engine and comparison against HolmesGPT
- [ ] **M5**: Multiple LLM providers and agent reliability improvements
- [ ] **M6**: Accuracy, evidence quality, latency, and cost benchmarking
- [ ] **M7**: GitHub Actions deployment validation, documentation, and v1.0 release

The initial ecosystem is Docker Compose, PostgreSQL, REST APIs, and container
networking. Kubernetes, Redis, Podman, Prometheus, and OpenTelemetry are
possible expansions after v1.0.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Git. uv installs the pinned
Python version automatically.

```bash
git clone https://github.com/13husseinH/stackdoctor.git
cd stackdoctor
uv sync
uv run pre-commit install
uv run stackdoctor --help
```

Quality checks (CI runs the same):

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov=stackdoctor --cov-report=term-missing
uv run pre-commit run --all-files
```

Tests marked `docker` run real `docker compose` and are skipped by default.
Run them with `uv run pytest --run-docker` (they are skipped automatically if
Docker is not available).

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup,
branch naming, Conventional Commits, and the pull request process.

## Security

StackDoctor is designed to be read-only by default and to keep secrets away
from logs, reports, and LLMs. Please report vulnerabilities privately as
described in [SECURITY.md](SECURITY.md), and never post credentials or
diagnostic data from real systems in public issues.

## License

Licensed under the [Apache License 2.0](LICENSE).

StackDoctor is an independent project. It uses
[HolmesGPT](https://github.com/HolmesGPT/holmesgpt) as an architectural
reference, but contains no HolmesGPT source code.
