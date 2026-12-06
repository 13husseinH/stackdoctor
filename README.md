<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/stackdoctor-logo-dark.svg">
  <img alt="StackDoctor logo: stacked containers with a heartbeat line" src="docs/assets/stackdoctor-logo-light.svg" width="160">
</picture>

<h1>StackDoctor</h1>

<p><strong>Every stack needs a doctor.</strong></p>

<p>Integration validation and root cause analysis for containerized applications.</p>

<p>
  <a href="#quickstart">Quickstart</a> ·
  <a href="#what-it-finds">What it finds</a> ·
  <a href="#usage">Usage</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="#development">Development</a>
</p>

</div>

> [!NOTE]
> StackDoctor is on PyPI as **`stackdoctor-cli`**. The `stackdoctor` package
> on PyPI is an unrelated project: don't install it. Releases are also on
> [GitHub Releases](https://github.com/13husseinH/stackdoctor/releases). See
> [Quickstart](#quickstart).

## Why StackDoctor

Every container in your stack reports **healthy**. Yet the API can't reach
PostgreSQL, because its connection string points at `localhost` instead of the
`db` service.

Health checks look at services one at a time. The failures that hurt most live
*between* services: wrong hostnames, services on different networks, host ports
used inside the network, mismatched database credentials, dependencies that
start too late.

StackDoctor finds those integration failures systematically:

<table>
<tr>
<th width="33%">Discover</th>
<th width="33%">Validate</th>
<th width="33%">Diagnose</th>
</tr>
<tr>
<td valign="top">Map how the services in a Docker Compose stack depend on each other, declared or inferred from their configuration.</td>
<td valign="top">Check the configuration with deterministic rules, and optionally the running containers.</td>
<td valign="top">Investigate with an AI agent whose every claim is checked against the evidence StackDoctor collected.</td>
</tr>
<tr>
<td valign="top"><code>stackdoctor scan</code></td>
<td valign="top"><code>stackdoctor validate</code></td>
<td valign="top"><code>stackdoctor diagnose</code></td>
</tr>
</table>

It is **read-only** and **redacts secrets** before anything leaves the
engine. `scan` and `validate` need no AI API key at all.

<p align="center">
  <img src="docs/assets/demo-validate.svg" alt="Terminal output of stackdoctor validate on a project whose DATABASE_URL names the host postgress: error SD101, unknown host, with the hint Did you mean postgres? and the redacted URL as evidence" width="820">
</p>

## Quickstart

You need [uv](https://docs.astral.sh/uv/), Git, and the Docker CLI with the
Compose plugin. uv installs the right Python version itself.

```bash
git clone https://github.com/13husseinH/stackdoctor.git
cd stackdoctor
uv sync
```

Try it on one of the bundled fault scenarios, a connection URL with a typo in
its hostname. The output is the [demo above](#why-stackdoctor):

```bash
uv run stackdoctor validate tests/fixtures/compose/faults/unknown-host
```

The password in the URL is already redacted, and the finding points at the
exact value it is based on. Then point it at your own project:

```bash
uv run stackdoctor scan path/to/project       # services, networks, dependencies
uv run stackdoctor validate path/to/project   # integration problems
```

To get a `stackdoctor` command without a clone, install `stackdoctor-cli`
from PyPI as a uv tool. The extras add AI providers (`gemini`; `openai` for
Groq, Ollama and other OpenAI-compatible APIs; `anthropic`):

```bash
uv tool install stackdoctor-cli
uv tool install "stackdoctor-cli[gemini]"
```

Alternatively, install a release tag from Git:
`uv tool install "stackdoctor-cli @ git+https://github.com/13husseinH/stackdoctor@v1.0.1"`,
or `uv tool install ".[gemini]"` from a clone. Each
[release](https://github.com/13husseinH/stackdoctor/releases) also has the
wheel and sdist, with SHA-256 checksums. Version 1.0.0 was named
`stackdoctor` and installed only from Git: if you installed it as a uv tool,
run `uv tool uninstall stackdoctor` first.

## What it finds

Each rule targets a configuration that `docker compose config` accepts but
that fails at runtime.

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

With `--live`, ten more rules (SD201-SD210) check the running project:
exited or unhealthy containers, missing networks, unreachable ports,
PostgreSQL errors such as `password authentication failed`, and, with
`--probe`, names and ports as seen from inside the service's networks.

Each scenario is documented with its runtime symptom and the limits of its
detection in [`docs/fault-scenarios.md`](docs/fault-scenarios.md), and each
has been confirmed at runtime in an isolated environment. The rules were also
run against a [corpus of 39 real-world Compose projects](docs/corpus-review.md).

## Usage

| Command | What it does | Needs |
|---|---|---|
| `stackdoctor scan` | Discovers services, ports, networks, dependencies and environment | Docker CLI |
| `stackdoctor validate` | Checks the configuration for integration problems; `--live` also checks the running containers | Docker CLI (and a running project for `--live`) |
| `stackdoctor diagnose` | Investigates with an AI agent and explains the root cause | Docker CLI, a provider's extra and its API key (or a local Ollama server) |
| `stackdoctor mcp` | Serves the same tools to MCP clients such as Claude or HolmesGPT | Docker CLI |
| [GitHub Action](docs/github-action.md) | Runs `validate` in a workflow, with annotations and a job summary | A Linux runner |

All of them are read-only and have `--help`. `scan`, `validate` and
`diagnose` take the project directory as an optional argument (default: the
current directory); `mcp` takes the allowed roots instead.

### Scanning a project

`stackdoctor scan` runs `docker compose config` and reports each service's
image, ports, networks, dependencies, restart policy, healthcheck and
environment. It needs no running containers and never starts or changes
anything.

```bash
stackdoctor scan                          # project in the current directory
stackdoctor scan path/to/project          # project in another directory
stackdoctor scan -f compose.yaml -f compose.prod.yaml   # explicit Compose files
stackdoctor scan --json                   # machine-readable output
```

The output ends with a dependency map. Declared dependencies come from
`depends_on`, `links` and `network_mode: service:<name>`. Inferred ones come
from environment variables that name another service: connection URLs such as
`DATABASE_URL=postgres://…@db:5432/app`, and `*_HOST` / `*_ADDR` variables
with an optional matching `*_PORT`. A host is matched against service names,
network aliases and container names.

Values of sensitive variables (passwords, tokens, keys) become `[REDACTED]`,
and passwords in connection URLs are removed while the host and port are
kept. Healthcheck commands are not shown at all, because they can contain
inline credentials.

### Validating a project

`stackdoctor validate` checks the same configuration against the
[rules above](#what-it-finds). It is deterministic and needs no AI API key.

```bash
stackdoctor validate                      # project in the current directory
stackdoctor validate path/to/project --json
stackdoctor validate --fail-on warning    # also fail on warnings (for CI)
stackdoctor validate --github --json-file report.json   # in GitHub Actions
```

`--github` is for GitHub Actions. It prints each finding as an annotation on
the Compose file, without a line number because `docker compose config`
keeps none. Then it prints the report, with workflow commands turned off so
no configuration value can act as one, and adds a findings table to the job
summary. `--json-file` also saves the JSON report, whatever the output.

Each finding has a rule ID, a severity, a message, an optional hint, and
**evidence**: the path into the collected data it is based on, with the
redacted value found there. For example:

```text
error   SD103  api  db:5433 is a host port
  DATABASE_URL connects to db:5433, but 5433 is the port db publishes on the host. Other containers reach db directly on its container port, 5432.
  hint: Use db:5432.
  evidence: services.api.environment.DATABASE_URL = postgres://app:[REDACTED]@db:5433/app
  evidence: services.db.ports[0] = {"host_ip": null, "protocol": "tcp", "published": "5433", "target": 5432}
```

The report includes the evidence items themselves, so every reference can be
checked against the report alone. The `--json` output follows a versioned
[JSON Schema](docs/schema/validation-report.schema.json).

### In GitHub Actions

The [StackDoctor action](docs/github-action.md) runs `validate` in a
workflow: findings become annotations on the Compose file, a findings table
goes to the job summary, and the step fails on findings. No AI and no API key.

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: 13husseinH/stackdoctor@v1.0.1   # or a full commit SHA
        with:
          path: deploy                        # the directory with compose.yaml
```

With `live: "true"` it also checks a stack the workflow started. An opt-in
AI diagnosis job is shown in the [action's docs](docs/github-action.md).

#### Checking the running project

```bash
stackdoctor validate --live
stackdoctor validate --live --probe --fail-on warning
```

`--live` also inspects the project's running containers: whether they exited,
restart or are unhealthy, whether they are on the networks the configuration
lists, whether published ports answer on the host, and which known errors
PostgreSQL logged. It never starts or changes the project's containers and
never reads their environment.

`--probe` also checks names, ports and PostgreSQL readiness from inside each
service's networks, with short-lived, hardened probe containers that receive
no credentials. See [`docs/live-checks.md`](docs/live-checks.md) for what is
collected and the limits.

### Diagnosing with AI

`stackdoctor diagnose` runs StackDoctor's own investigation agent: a small,
hand-written loop that uses the same read-only MCP tools external agents get.
The model decides which tools to call, then submits a root cause, findings and
a suggested fix, each citing the evidence the tools returned.

```bash
uv tool install "stackdoctor-cli[gemini]" # or, in a clone: uv sync --extra gemini
export STACKDOCTOR_GEMINI_API_KEY=...     # not GEMINI_API_KEY, which is never read
stackdoctor diagnose path/to/project      # gemini-3.8-flash, low thinking level
stackdoctor diagnose --live               # also inspect the running containers
stackdoctor diagnose --json               # the diagnosis as JSON
stackdoctor diagnose -f compose.prod.yaml # Compose files, as for scan and validate
```

StackDoctor checks every citation against the evidence it actually collected
in that run, and records the cited value. Claims whose citations do not
resolve are reported separately as unsupported. A resolvable citation shows
that the cited data exists; it does not prove the diagnosis, so claims are
"supported by" evidence, never "proven". The suggested fix is only text:
nothing is changed.

#### Providers

| `--provider` | Install | Key | Default model |
|---|---|---|---|
| `gemini` (default) | `uv sync --extra gemini` | `STACKDOCTOR_GEMINI_API_KEY` ([get one](https://aistudio.google.com/apikey)) | `gemini-3.8-flash` |
| `groq` | `uv sync --extra openai` | `STACKDOCTOR_GROQ_API_KEY` ([get one](https://console.groq.com/keys)) | `openai/gpt-oss-120b` |
| `anthropic` | `uv sync --extra anthropic` | `ANTHROPIC_API_KEY` | `claude-haiku-5-5` |
| `ollama` | `uv sync --extra openai` | none (a local server) | `--model` required |
| `openai-compatible` | `uv sync --extra openai` | `--api-key-env NAME` | `--model` and `--base-url` required |

```bash
stackdoctor diagnose path/to/project --provider groq
stackdoctor diagnose path/to/project --provider ollama --model MODEL
stackdoctor diagnose path/to/project --provider groq \
  --fallback groq:qwen/qwen3.8-27b --fallback gemini:gemini-3.5-flash-lite
```

- **Groq's free tier is slow**: 8,000 tokens per minute, so a run waits for
  the limit to reset several times. The `groq` preset allows 600 seconds and
  shortens large tool results to fit; no extra flags are needed.
- **Claude**: the default `claude-haiku-5-5` fits the $0.10 cost cap;
  `claude-opus-5-5` needs a higher `--max-cost`.
- **OpenAI** has no preset yet. Use it through `--provider openai-compatible
  --base-url https://api.openai.com/v1 --api-key-env OPENAI_API_KEY`, with a
  model that supports function calling in Chat Completions, and its price.
- **`--fallback PROVIDER:MODEL`** (repeatable) tries the next model only for
  overload, server errors, rate limits after retries, exhausted quotas or a
  request too large, never for invalid output. Limits cover the whole run,
  and the report names the model that answered and every model tried.

Prices, request limits, fallback rules and each provider's details are in
[docs/providers.md](docs/providers.md).

> [!IMPORTANT]
> Data is redacted before it leaves StackDoctor (twice: in the engine, and
> again before the provider), and API keys are never logged, stored or passed
> to the MCP server. The redacted data is still sent to the provider you
> choose (Google, Groq, Anthropic, or the server at `--base-url`); with
> Ollama it stays on your machine. On the Gemini API free tier, Google may
> use what it receives to improve its products.

<details>
<summary><strong>Limits, models and output</strong></summary>

Every run is bounded, and every bound is an option:

| Limit | Default | Option |
|---|---|---|
| Tool calls | 10 | `--max-tool-calls` |
| Wall-clock time | 120 seconds (600 for `groq` and `ollama`) | `--max-time` |
| Tokens | 150,000 | `--max-tokens` |
| Retries on rate limits and server errors | 3 | `--max-retries` |
| Estimated cost, from the model's published price | $0.10 | `--max-cost` (`--no-cost-cap` turns it off) |
| Request size, for small providers | 6,000 tokens for `groq`, none otherwise | `--max-request-tokens` |
| Tokens in one reply | the provider's own | `--max-output-tokens` |

With fallback models, every limit covers the whole run, not each model.

The model is set with `--model` or `STACKDOCTOR_MODEL`, and the thinking
level with `--thinking-level` (`low`, `medium` or `high`). The run summary
reports tool calls, input, output and thinking tokens separately, the
estimated cost, and why the run stopped.

The runtime inspection tool is offered to the model only with `--live`,
matching `validate --live`; `--probe` also allows probe containers. Tool
output is passed to the model as untrusted data, never as instructions.

`--json` output follows the
[Diagnosis JSON Schema](docs/schema/diagnosis.schema.json).

</details>

### Connecting an MCP client

`stackdoctor mcp` runs an [MCP](https://modelcontextprotocol.io) server over
stdio with three read-only tools:

| Tool | Returns |
|---|---|
| `discover_compose_project` | The same redacted result as `stackdoctor scan --json` |
| `validate_compose_project` | The same report as `stackdoctor validate --json` |
| `inspect_compose_runtime` | The live checks of `stackdoctor validate --live`; probe containers only with `--allow-probes` |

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

<details>
<summary><strong>Server options and troubleshooting</strong></summary>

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

</details>

### Exit codes

| Code | `scan` | `validate` | `diagnose` |
|---|---|---|---|
| 0 | Success | No findings at or above `--fail-on` (default: `error`) | A diagnosis, or no problem found |
| 1 | | Findings at or above `--fail-on` | |
| 2 | Invalid usage | Invalid usage | Invalid usage |
| 3 | Project could not be discovered | Project could not be discovered | Project could not be discovered |
| 4 | | `--live` checks could not run (for example, Docker is not running) | `--live` checks could not run |
| 5 | | | No supported diagnosis (a limit was reached, or the answer was invalid or unsupported) |
| 6 | | | The provider is not installed or configured, or it failed |

Errors go to stderr.

## How it works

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

- **Deterministic first.** Discovery uses `docker compose config --format json`,
  not a custom YAML parser, and every rule is plain code with tests. AI is
  optional and sits on top.
- **Read-only by default.** Nothing changes the user's project. Probe
  containers run only when asked for, and are short-lived and hardened.
- **Secrets never leave the engine.** Redaction happens in the core, before
  the CLI, the MCP server, logs or an AI provider see the data. Secrets are
  compared through equality labels, so a password mismatch is found without
  revealing either password.
- **Evidence, checked.** Every finding, deterministic or AI, points at
  collected evidence, and the references are validated in code.

Design details are in [docs/architecture.md](docs/architecture.md). Known
issues left for later are listed in [docs/known-issues.md](docs/known-issues.md).

## Roadmap

- [x] **M0**: Project infrastructure and development setup
- [x] **M1**: Docker Compose discovery, secret redaction, and minimal MCP server
- [x] **M2**: Dependency mapping, configuration validation, and first fault scenarios
- [x] **M3**: Live connectivity, PostgreSQL diagnostics, and structured evidence
- [x] **M4**: Independent agentic AI engine
- [x] **M5**: Multiple LLM providers and agent reliability improvements
- [x] **M6**: Accuracy, evidence quality, latency, and cost benchmarking, including a [comparison against HolmesGPT](docs/holmesgpt-comparison.md) ([results](docs/comparison/m6-results.md))
- [x] **M7**: GitHub Actions deployment validation, documentation, and v1.0 release ([changelog](CHANGELOG.md))

The initial ecosystem is Docker Compose, PostgreSQL, REST APIs, and container
networking. Kubernetes, Redis, Podman, Prometheus, and OpenTelemetry are
possible expansions after v1.0.

## Development

Set up the clone as in [Quickstart](#quickstart), then install the Git hooks:

```bash
uv run pre-commit install
```

Quality checks (CI runs the same on Linux and Windows, Python 3.12 and 3.13):

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov=stackdoctor --cov-report=term-missing
uv run pre-commit run --all-files
```

Tests marked `docker` run real `docker compose` and are skipped by default.
Run them with `uv run pytest --run-docker` (they are skipped automatically if
Docker is not available). Live provider tests call real models and never run
in CI: `--run-gemini`, `--run-groq`, `--run-anthropic` (each needs its key),
`--run-ollama` (a local server) and `--run-openai-compatible`; see
[docs/providers.md](docs/providers.md#live-tests).

`uv run python -m stackdoctor.benchmark run` benchmarks StackDoctor's agent,
`validate` alone and HolmesGPT on 19 scenarios with several models (it needs
API keys, never runs in CI, and resumes where it stopped); see
[docs/benchmark.md](docs/benchmark.md) and
[docs/holmesgpt-comparison.md](docs/holmesgpt-comparison.md).
`scripts/render_demo.py` regenerates the terminal demo at the top of this
README from a real `validate` run.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup,
branch naming, Conventional Commits, and the pull request process.

## Security

StackDoctor is designed to be read-only by default and to keep secrets away
from logs, reports, and LLMs. Please report vulnerabilities privately as
described in [SECURITY.md](SECURITY.md), and never post credentials or
diagnostic data from real systems in public issues.

## License

Licensed under the [Apache License 2.0](LICENSE). Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

StackDoctor contains no third-party source code. Its dependencies are
installed separately under their own licenses: MIT for `typer`, `pydantic`
and `mcp`, and Apache-2.0 for the optional `google-genai`, `openai` and
`anthropic`. The real-world corpus in `tests/corpus/` is derived from
[docker/awesome-compose](https://github.com/docker/awesome-compose) (CC0-1.0;
see [its README](tests/corpus/README.md)).

StackDoctor is an independent project. It uses
[HolmesGPT](https://github.com/HolmesGPT/holmesgpt) as an architectural
reference, but contains no HolmesGPT source code.
