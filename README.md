# Every stack needs a doctor

**StackDoctor**: AI-powered integration validation and root cause analysis for
containerized applications.

## Overview

StackDoctor aims to automatically validate service integrations,
detect misconfigurations, investigate connectivity issues, and
provide evidence-backed diagnostic recommendations.

### The problem

Modern applications depend on interconnected technologies such as Docker,
PostgreSQL, REST APIs, Redis, and reverse proxies. Every container can report
"healthy" while the integrations between them are broken: a wrong hostname in a
connection string, a service on the wrong network, a missing environment
variable, a dependency that starts too late. Finding the real cause usually
means manually correlating configuration, logs, and network state across
services.

StackDoctor is intended to do that investigation systematically. It discovers
how services depend on each other, validates that they can actually
communicate, and reports findings that point to the collected evidence.

## Project status

**Early development (milestone M0: project infrastructure).**

| | |
|---|---|
| **Implemented** | A command-line skeleton only: `stackdoctor --help` and `stackdoctor --version`. |
| **Not yet implemented** | Everything listed under *Planned features* below. No discovery, validation, or diagnostic command exists yet. |

## Planned features

- Docker Compose service discovery
- Service dependency mapping
- PostgreSQL integration validation
- REST API connectivity testing
- Agentic AI diagnostics
- Automated validation reports

Further planned capabilities:

- Container network, environment, and configuration validation.
- Secret redaction in the core engine, before any data reaches output, logs, or
  an AI provider.
- Structured, evidence-backed diagnostic reports.
- An MCP server so external AI agents (for example HolmesGPT or Claude) can use
  StackDoctor's diagnostic tools.
- An independent, model-agnostic AI investigation agent with multiple LLM
  providers.
- Controlled fault injection and recovery testing in isolated environments.
- GitHub Actions deployment validation.

The intended commands are `stackdoctor scan`, `stackdoctor validate`, and
`stackdoctor diagnose [--provider ...]`. `scan` and `validate` are designed to
work without any AI API key.

### Planned supported technologies

The initial ecosystem is **Docker Compose**, **PostgreSQL**, **REST APIs**, and
**container networking**. Kubernetes, Redis, Podman, Prometheus, and
OpenTelemetry are potential expansions after v1.0.

## Development setup

Requirements: [uv](https://docs.astral.sh/uv/) and Git. uv installs the
required Python version (3.12, pinned in `.python-version`) automatically.

```bash
git clone https://github.com/13husseinH/stackdoctor.git
cd stackdoctor
uv sync              # create .venv and install the locked dependencies
uv run pre-commit install
uv run stackdoctor --help
```

### Tests and quality checks

```bash
uv run ruff check .                 # lint
uv run ruff format --check .        # formatting
uv run mypy                         # strict type checking (src and tests)
uv run pytest --cov=stackdoctor --cov-report=term-missing
uv run pre-commit run --all-files   # all Git hooks, including Gitleaks
uv build                            # build sdist and wheel
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow and
[docs/architecture.md](docs/architecture.md) for the design.

## Roadmap

| Milestone | Deliverable |
|---|---|
| M0 | Project infrastructure and development setup *(in progress)* |
| M1 | Docker Compose discovery, secret redaction, and minimal MCP server |
| M2 | Dependency mapping, configuration validation, and first fault scenarios |
| M3 | Live connectivity, PostgreSQL diagnostics, and structured evidence |
| M4 | Independent agentic AI engine and comparison against HolmesGPT |
| M5 | Multiple LLM providers and agent reliability improvements |
| M6 | Accuracy, evidence quality, latency, and cost benchmarking |
| M7 | GitHub Actions deployment validation, documentation, and v1.0 release |

## Security

Please report vulnerabilities privately as described in
[SECURITY.md](SECURITY.md). Never include credentials or sensitive diagnostic
data in public issues.

## License

StackDoctor is licensed under the [Apache License 2.0](LICENSE).

StackDoctor is an independent project. It uses
[HolmesGPT](https://github.com/HolmesGPT/holmesgpt) as an architectural
reference and potential integration partner, but contains no HolmesGPT source
code.
