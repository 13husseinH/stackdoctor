<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/stackdoctor-logo-dark.svg">
    <img alt="StackDoctor logo: stacked containers with a heartbeat line" src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/stackdoctor-logo-light.svg" width="160">
  </picture>
</p>

<h1 align="center">StackDoctor</h1>

<p align="center"><strong>Finds broken connections between the services of a Docker Compose project. No AI needed.</strong></p>

## Why StackDoctor

Every container in your stack reports **healthy**, yet the API can't reach
PostgreSQL: its connection string points at `localhost` instead of the `db`
service. Health checks look at one service at a time. The failures that hurt
most live *between* services: wrong hostnames, services on different
networks, host ports used inside the network, mismatched PostgreSQL
credentials.

StackDoctor checks those connections:

- **Deterministic.** `scan` and `validate` use plain rules, not AI, and need
  no API key. They check the Compose configuration, and with `--live` the
  running containers too.
- **Read-only.** It never starts, stops or changes your project.
- **Secrets are redacted** before anything is printed, saved or sent to an AI
  provider, as far as they can be recognized (see "What is hidden" below).
- **Evidence for every finding.** Each finding points at the exact value it
  is based on.

<p align="center">
  <img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/demo-validate.svg" alt="Terminal output of stackdoctor validate on a project whose DATABASE_URL names the host postgress: error SD101, unknown host, with the hint Did you mean postgres? and the redacted URL as evidence" width="820">
</p>

## Install

StackDoctor runs on Linux, macOS and Windows. It needs Python 3.12 or later and
the Docker CLI with Docker Compose 2.3.4 or later. Podman is untested.

Try it without installing, with [uv](https://docs.astral.sh/uv/), which also gets
Python if needed:

```bash
uvx --from stackdoctor-cli stackdoctor validate path/to/project
```

Or install it:

```bash
uv tool install stackdoctor-cli    # later: uv tool upgrade stackdoctor-cli
```

If your shell cannot find `stackdoctor` afterwards, run `uv tool update-shell` and
open a new terminal. The package is **`stackdoctor-cli`**: `stackdoctor` on PyPI is
an unrelated project.

From GitHub: `uv tool install "stackdoctor-cli @ git+https://github.com/13husseinH/stackdoctor@v1.1.0"`.

## Quickstart

Run it in a directory with a `compose.yaml`, or pass the directory:

```bash
stackdoctor scan path/to/project        # services, networks and dependencies
stackdoctor validate path/to/project    # integration problems
stackdoctor validate --live             # also check the running containers
stackdoctor validate --json             # the report as JSON
```

`validate` exits with code 1 when it finds an error, so it fits in CI. Problems
that can be intended are warnings, and pass by default. The `localhost` example
above is one: use `--fail-on warning` to fail on those too.

### What it checks, and what it doesn't

It reads connection URLs and `*_HOST`, `*_ADDR` or `*_ADDRESS` variables, and
checks hosts, networks, ports, health check conditions and PostgreSQL logins. It
does not see:

- addresses in other settings (`PGHOST`), commands or configuration files,
- wrong logins for other databases, such as MySQL.

A connection it recognizes but cannot judge is listed as "couldn't be checked",
with the reason, for example an address hidden because its variable is named like
a secret (`AUTH_URL`). See
[the rules](https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#rules).

### What is hidden, and what is not

A secret is recognized by its variable's name (`DB_PASSWORD`, `API_KEY`) or by its
form (a password in a URL, a known kind of token). **One in an ordinary variable
without a known form is shown**, for example `GREETING=hunter2`. Before you share
a report or use `diagnose`, look at what `stackdoctor scan` prints. The known gaps
are in
[known issues](https://github.com/13husseinH/stackdoctor/blob/main/docs/known-issues.md#secrets-that-redaction-cannot-recognize).

## GitHub Action

The action runs `validate` in a workflow: findings become annotations on the
Compose file, a findings table goes to the job summary, and the step fails on
findings. No AI and no API key.

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: 13husseinH/stackdoctor@v1.1.0   # or a full commit SHA
        with:
          path: deploy                        # the directory with compose.yaml
          fail-on: warning                    # default: error
```

Inputs, outputs and live checks are in the
[action's documentation](https://github.com/13husseinH/stackdoctor/blob/main/docs/github-action.md).

## AI diagnosis (optional)

`stackdoctor diagnose` lets an AI agent investigate with the same read-only
tools and explain the root cause. Every claim must cite evidence StackDoctor
collected, and the citations are checked in code. Install the extra for your
provider and set its key:

```bash
uv tool install "stackdoctor-cli[gemini]"
export STACKDOCTOR_GEMINI_API_KEY=...
stackdoctor diagnose path/to/project
```

| `--provider` | Extra | API key |
|---|---|---|
| `gemini` (default) | `gemini` | `STACKDOCTOR_GEMINI_API_KEY` |
| `groq` | `openai` | `STACKDOCTOR_GROQ_API_KEY` |
| `anthropic` | `anthropic` | `ANTHROPIC_API_KEY` |
| `ollama` | `openai` | none: a local server |
| `openai-compatible` | `openai` | the variable named with `--api-key-env` |

StackDoctor reads Gemini and Groq keys only from the `STACKDOCTOR_*`
variables, never from `GEMINI_API_KEY` or `GROQ_API_KEY`. Several extras
install together, as in `"stackdoctor-cli[gemini,openai]"`.

To keep keys in a `.env` file, let uv load it (StackDoctor never reads one
itself). A variable already set in your shell wins over the file:

```bash
uvx --env-file .env --from "stackdoctor-cli[gemini]" stackdoctor diagnose path/to/project
```

Keep that file outside your Compose project's directory, where Compose would
read it too.

Data is redacted before it is sent, but it is sent to the provider you choose;
with Ollama it stays on your machine. On the Gemini API free tier, Google may
use what it receives to improve its products. Each run is bounded by tool
calls, time, tokens and an estimated cost (default $0.10).

## Documentation

- [Usage](https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md):
  every command, the rules, the AI diagnosis, the MCP server for any MCP
  client (for example Claude Desktop or an IDE agent), and exit codes
- [Live checks](https://github.com/13husseinH/stackdoctor/blob/main/docs/live-checks.md)
  and [fault scenarios](https://github.com/13husseinH/stackdoctor/blob/main/docs/fault-scenarios.md)
- [LLM providers](https://github.com/13husseinH/stackdoctor/blob/main/docs/providers.md)
  and [known issues](https://github.com/13husseinH/stackdoctor/blob/main/docs/known-issues.md)
- [Benchmark results](https://github.com/13husseinH/stackdoctor/blob/main/docs/comparison/m6-results.md)
- [Architecture](https://github.com/13husseinH/stackdoctor/blob/main/docs/architecture.md)
- [Changelog](https://github.com/13husseinH/stackdoctor/blob/main/CHANGELOG.md),
  [contributing](https://github.com/13husseinH/stackdoctor/blob/main/CONTRIBUTING.md)
  and [security policy](https://github.com/13husseinH/stackdoctor/blob/main/SECURITY.md)

## License

[Apache License 2.0](https://github.com/13husseinH/stackdoctor/blob/main/LICENSE).
StackDoctor contains no third-party source code; its dependencies are
installed separately under their own licenses. The test
corpus derived from [docker/awesome-compose](https://github.com/docker/awesome-compose)
is CC0-1.0 (see [its README](https://github.com/13husseinH/stackdoctor/blob/main/tests/corpus/README.md)).
