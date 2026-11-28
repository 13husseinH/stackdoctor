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
> project and its dependencies with secrets redacted (`stackdoctor scan`), and
> check its configuration for integration faults (`stackdoctor validate`),
> from the CLI or from an MCP client (`stackdoctor mcp`). Everything else on
> this page is planned and is labeled as such.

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
| CLI: `--help`, `--version`, `python -m stackdoctor` | HolmesGPT comparison results (M6, [tooling ready](docs/holmesgpt-comparison.md)) |
| Docker Compose service discovery (`stackdoctor scan`) | Multiple LLM providers (M5) |
| Secret redaction in the core engine, with equality labels for comparing secrets | Accuracy, latency and cost benchmarks (M6) |
| Dependency mapping (declared and inferred) | GitHub Actions deployment validation (M7) |
| Configuration validation with evidence-backed findings (`stackdoctor validate`) | |
| PostgreSQL configuration checks, including credential mismatches | |
| Read-only live checks (`validate --live`) and hardened network probes (`--probe`) | |
| Structured, versioned evidence ([JSON Schema](docs/schema/validation-report.schema.json)) | |
| Eight fault scenarios ([catalog](docs/fault-scenarios.md)), each confirmed at runtime in isolation | |
| A real-world corpus of 39 awesome-compose projects ([review](docs/corpus-review.md)) | |
| MCP server for external AI agents (`stackdoctor mcp`) | |
| AI investigation agent with evidence-checked diagnoses (`stackdoctor diagnose`, Gemini) | |
| CI on Linux and Windows, Python 3.12 and 3.13, plus live Docker and runtime tests | |
| Strict typing, linting, tests, and secret scanning hooks | |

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
shown at all, because they can contain inline credentials. If the project
cannot be discovered, `scan` prints a redacted error to stderr and exits with
code 3.

### Validating a project

`stackdoctor validate` checks the same discovered configuration for
integration problems that Compose itself accepts but that break at runtime. It
is deterministic and read-only, and it needs no AI API key.

```bash
stackdoctor validate                      # project in the current directory
stackdoctor validate path/to/project --json
stackdoctor validate --fail-on warning    # also fail on warnings (for CI)
```

Each finding has a rule ID, a severity (`error` or `warning`), a message, an
optional hint, and **evidence**: the path into the collected data it is based
on, with the redacted value found there. The report also includes the
dependency map and the evidence items themselves, so every reference can be
checked against the report alone. The `--json` output follows a versioned JSON
Schema, [`docs/schema/validation-report.schema.json`](docs/schema/validation-report.schema.json).

| Rule | Finds | Severity |
|---|---|---|
| SD101 | A connection URL or `*_HOST` naming a host no service answers to (with a "did you mean" hint) | error |
| SD102 | A service referring to another one it shares no network with | error |
| SD103 | A published host port used between containers (or PostgreSQL on an undeclared port) | error (warning) |
| SD104 | `localhost` used to reach another service | warning |
| SD105 | `condition: service_healthy` on a service without a healthcheck | warning |
| SD106 | A PostgreSQL client whose password (compared without revealing it) or user differs from the server's | error (warning) |
| SD107 | The `postgres` image without a superuser password (for example from an unset variable) | warning |
| SD108 | A PostgreSQL client asking for a database the server does not create | warning |

Every rule targets a configuration that `docker compose config` accepts but
that fails at runtime. See [`docs/fault-scenarios.md`](docs/fault-scenarios.md)
for each scenario, its runtime symptom, and the limits of its detection.

```text
error   SD103  api  db:5433 is a host port
  DATABASE_URL connects to db:5433, but 5433 is the port db publishes on the host. Other containers reach db directly on its container port, 5432.
  hint: Use db:5432.
  evidence: services.api.environment.DATABASE_URL = postgres://app:[REDACTED]@db:5433/app
  evidence: services.db.ports[0] = {"host_ip": null, "protocol": "tcp", "published": "5433", "target": 5432}
```

| Exit code | Meaning |
|---|---|
| 0 | No findings at or above `--fail-on` (default: `error`) |
| 1 | Findings at or above `--fail-on` |
| 2 | Invalid command-line usage |
| 3 | The project could not be discovered (`scan` uses the same code) |
| 4 | `--live` only: the live checks could not run (for example, Docker is not running) |

#### Checking the running project

`stackdoctor validate --live` also inspects the project's running containers,
read-only: whether they exited, restart or are unhealthy, whether they are on
the networks the configuration lists, whether published ports answer on the
host, and which known errors PostgreSQL logged (for example
`password authentication failed`). It never starts or changes the project's
containers and never reads their environment.

`--live --probe` also checks names, ports and PostgreSQL readiness from inside
each service's networks, with short-lived, hardened probe containers (no
credentials are sent). See [`docs/live-checks.md`](docs/live-checks.md) for
what is collected, the limits, and the live rules (SD201-SD210).

```bash
stackdoctor validate --live
stackdoctor validate --live --probe --fail-on warning
```

### Diagnosing with AI

`stackdoctor diagnose` runs StackDoctor's own investigation agent. It is a
small, hand-written loop that connects to StackDoctor's MCP server (below) as
a client and uses the same read-only tools external agents get. The model
decides which tools to call and then submits a diagnosis: a root cause,
findings, and a suggested fix, each citing evidence the tools returned.

StackDoctor checks every citation against the evidence it actually collected
in that run, and records the cited value itself. Claims whose citations do not
resolve are reported separately as unsupported. A resolvable citation shows
that the cited data exists; it does not prove the diagnosis, so claims are
"supported by" evidence, never "proven". Nothing is changed: the suggested
fix is only text.

Gemini is the first provider. It needs the optional `gemini` extra and an API
key from [Google AI Studio](https://aistudio.google.com/apikey) in
`GEMINI_API_KEY`. `scan`, `validate` and `mcp` need neither.

```bash
pip install 'stackdoctor[gemini]'         # or: uv sync (the dev setup includes it)
export GEMINI_API_KEY=...                 # read from this variable only
stackdoctor diagnose path/to/project      # gemini-3.8-flash, low thinking level
stackdoctor diagnose --live               # also inspect the running containers
stackdoctor diagnose --json               # the Diagnosis as JSON (docs/schema/)
stackdoctor diagnose --model gemini-x --thinking-level high
```

> [!IMPORTANT]
> Data is redacted before it leaves StackDoctor (twice: in the engine, and
> again before the provider), and the API key is never logged or stored. The
> redacted data is still sent to Google. On the Gemini API free tier, Google
> may use what it receives to improve its products.

Every run is bounded, and every bound is an option: at most 10 tool calls
(`--max-tool-calls`), 120 seconds (`--max-time`), 150,000 tokens
(`--max-tokens`), 3 retries for rate limits and server errors
(`--max-retries`), and a $0.10 cost cap (`--max-cost`, from the model's
published price; `--no-cost-cap` turns it off). The model can also be set with
`STACKDOCTOR_MODEL`. The run summary reports tool calls, input, output and
thinking tokens separately, the estimated cost, and why the run stopped.

The inspection tool for running containers is offered to the model only with
`--live`, matching `validate --live`; `--probe` also allows probe containers.
Tool output is passed to the model as untrusted data, never as instructions.

Exit codes: 0 a diagnosis (or no problem found), 2 invalid usage, 3 the
project could not be discovered, 4 live checks could not run, 5 no supported
diagnosis (a limit was reached, or the answer was invalid or unsupported), 6
the provider is not installed or configured, or it failed.

### Connecting an MCP client

`stackdoctor mcp` runs an [MCP](https://modelcontextprotocol.io) server over
stdio. It offers three read-only tools: `discover_compose_project`, which
returns the same redacted result as `stackdoctor scan --json`;
`validate_compose_project`, which returns the same report as
`stackdoctor validate --json`; and `inspect_compose_runtime`, which adds the
live checks of `stackdoctor validate --live`. Agents such as Claude or
HolmesGPT can call them. `inspect_compose_runtime` runs probe containers only
when the server is started with `--allow-probes`.

The tools only reach projects inside the allowed roots. Paths are resolved,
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
`docker compose config` call, and clients cannot change it. `--no-live-tools`
hides `inspect_compose_runtime` entirely, and `--log-level` (default INFO) sets
the server's stderr logging. If the client cannot find `uv`, use its absolute
path as `command`.

MCP clients usually start servers with only a few environment variables. If the
tool reports `unknown flag: --format`, Docker cannot find its Compose plugin in
that environment. On Windows, add `"env": {"ProgramFiles": "C:\\Program Files"}`
to the server entry; Docker uses that variable to find
`C:\Program Files\Docker\cli-plugins`.

### Planned

> [!NOTE]
> **Planned, not yet implemented.** The interface may change.

```bash
stackdoctor diagnose --provider openai   # more providers (M5)
```

<!-- Demo GIF goes here once M1 works (for example recorded with charmbracelet/vhs). -->

## Roadmap

- [x] **M0**: Project infrastructure and development setup
- [x] **M1**: Docker Compose discovery, secret redaction, and minimal MCP server
- [x] **M2**: Dependency mapping, configuration validation, and first fault scenarios
- [x] **M3**: Live connectivity, PostgreSQL diagnostics, and structured evidence
- [x] **M4**: Independent agentic AI engine
- [ ] **M5**: Multiple LLM providers and agent reliability improvements
- [ ] **M6**: Accuracy, evidence quality, latency, and cost benchmarking, including a comparison against HolmesGPT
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
Docker is not available). Tests marked `gemini` call the real Gemini API; they
need `--run-gemini` and `GEMINI_API_KEY`, and never run in CI.

`scripts/compare_agents.py` runs StackDoctor's agent and HolmesGPT on the
fault scenarios; see [docs/holmesgpt-comparison.md](docs/holmesgpt-comparison.md).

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
