<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/stackdoctor-logo-dark.svg">
  <img alt="StackDoctor logo: stacked containers with a heartbeat line" src="docs/assets/stackdoctor-logo-light.svg" width="160">
</picture>

<h1>StackDoctor</h1>

<p><strong>Every stack needs a doctor.</strong></p>

<p>Integration validation and root cause analysis for containerized applications.</p>

<p>
  <a href="https://github.com/13husseinH/stackdoctor/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/13husseinH/stackdoctor/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%20%7C%203.13-blue?logo=python&logoColor=white" alt="Python 3.12 | 3.13"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <a href="https://mypy.readthedocs.io/en/stable/"><img src="https://img.shields.io/badge/mypy-strict-blue" alt="Checked with mypy (strict)"></a>
  <img src="https://img.shields.io/badge/status-pre--alpha-orange" alt="Status: pre-alpha">
</p>

<p>
  <a href="#why-stackdoctor">Overview</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="#development">Development</a> ·
  <a href="#contributing">Contributing</a> ·
  <a href="#security">Security</a>
</p>

</div>

> [!WARNING]
> StackDoctor is in **pre-alpha**. Only the command-line skeleton exists today
> (`stackdoctor --help` and `stackdoctor --version`). Everything else on this
> page is planned and is labeled as such.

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
| CLI skeleton: `--help`, `--version`, `python -m stackdoctor` | Docker Compose service discovery |
| CI on Linux and Windows, Python 3.12 and 3.13 | Dependency mapping and configuration validation |
| Strict typing, linting, tests, and secret scanning hooks | Live connectivity and PostgreSQL diagnostics |
| | Secret redaction in the core engine |
| | MCP server for external AI agents |
| | Independent, model-agnostic AI investigation agent |
| | Structured, evidence-backed reports |
| | Isolated fault injection and GitHub Actions deployment validation |

## Planned usage

> [!NOTE]
> **Planned, not yet implemented.** These commands do not exist yet, and the
> interface may change.

```bash
stackdoctor scan                         # discover services and dependencies
stackdoctor validate                     # check configuration and connectivity
stackdoctor diagnose --provider openai   # AI-assisted root cause analysis
```

`scan` and `validate` are designed to work without any AI API key.

<!-- Demo GIF goes here once M1 works (for example recorded with charmbracelet/vhs). -->

## Roadmap

- [x] **M0**: Project infrastructure and development setup
- [ ] **M1**: Docker Compose discovery, secret redaction, and minimal MCP server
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
