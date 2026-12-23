# Using StackDoctor

The commands in detail: what each one does, the rules `validate` checks, the
AI diagnosis, the MCP server and the exit codes. First [install it](installation.md).

| Command | What it does | Needs |
|---|---|---|
| `stackdoctor scan` | Discovers services, ports, networks, dependencies and environment | Docker CLI |
| `stackdoctor validate` | Checks the configuration for integration problems; `--live` also checks the running containers | Docker CLI (and a running project for `--live`) |
| `stackdoctor diagnose` | Investigates with an AI agent and explains the root cause | Docker CLI, a provider's extra and its API key (or a local Ollama server) |
| `stackdoctor mcp` | Serves the same tools to MCP clients such as Claude or HolmesGPT | Docker CLI |
| [GitHub Action](github-action.md) | Runs `validate` in a workflow, with annotations and a job summary | A Linux runner |

All of them are read-only and have `--help`. `scan`, `validate` and
`diagnose` take the project directory as an optional argument (default: the
current directory); `mcp` takes the allowed roots instead.

## Scanning a project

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
`DATABASE_URL=postgres://…@db:5432/app`, connection strings, lists of Kafka brokers,
and `*_HOST` / `*_ADDR` variables with an optional matching `*_PORT`. A host is matched against service names,
network aliases, container names and hostnames.

If a host matches nothing, StackDoctor also asks Compose about services behind
inactive profiles, with one or two more `docker compose config` commands. Only
the names and profiles of those services are kept.

Values of sensitive variables (passwords, tokens, keys) become `[REDACTED]`,
and passwords in connection URLs are removed while the host and port are
kept. Healthcheck commands are not shown at all, because they can contain
inline credentials.

**Not every secret is hidden.** One is recognized by its variable's name
(`DB_PASSWORD`, `API_KEY`) or by its form (a password in a URL, a known kind of
token). In an ordinary variable without a known form it is shown, for example
`GREETING=hunter2`. Look at what `scan` prints before you share a report or use
`diagnose`. The gaps are listed in
[known issues](known-issues.md#secrets-that-redaction-cannot-recognize).

## Validating a project

`stackdoctor validate` checks the same configuration against the
[rules below](#rules). It is deterministic and needs no AI API key.

```bash
stackdoctor validate                      # project in the current directory
stackdoctor validate path/to/project --json
stackdoctor validate --fail-on warning    # also fail on warnings (for CI)
stackdoctor validate --github --json-file report.json   # in GitHub Actions
```

It exits with code 1 when it finds an error, so it fits in CI. Problems that can be
intended, such as `localhost` in a database URL, are warnings and pass by default:
use `--fail-on warning` to fail on those too.

`--github` is for GitHub Actions. It prints each finding as an annotation on
the Compose file, without a line number because `docker compose config`
keeps none. Then it prints the report, with workflow commands turned off so
no configuration value can act as one, and adds tables of the findings and
the connections it couldn't check to the job summary. `--json-file` also saves the JSON report, whatever the output. The
[GitHub Action](github-action.md) does all of this for you.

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
[JSON Schema](schema/validation-report.schema.json).

### Connections it couldn't check

New in 1.1. Some connections cannot be judged from the Compose files. StackDoctor lists
them with the reason instead of guessing:

```text
Project: shop
No problems found in what could be checked. 1 connection couldn't be checked.

unchecked  api  DB_HOST -> postgress
  DB_HOST may not be a connection: it has no matching user or password setting.
  hint: Did you mean "postgres"?
  evidence: services.api.environment.DB_HOST = postgress
```

They are not problems: they never change the exit code, even with
`--fail-on warning`. In the JSON they are in `unchecked`, with their number in
`unchecked_count`. Each has one of these reasons:

| `reason` | Meaning |
|---|---|
| `inactive_profile` | The host is a service that only runs with a profile that is not active. |
| `external_network` | The service is on an `external` network, so the host may run in another project. |
| `network_mode` | The service's `network_mode` (such as `host`) looks names up outside this project. |
| `unclear_connection` | The setting may not be a connection. A bare `*_HOST` with no matching `*_USER` or `*_PASSWORD` can mean something else, as `VIRTUAL_HOST` does. So can a URL type StackDoctor does not know. |
| `profiles_unreadable` | The project uses profiles, but Compose could not list the services behind them. |
| `empty_host` | The address has a login and a port, but no host, often because a variable is not set. |
| `customized_postgres` | The user, password or database does not match the PostgreSQL service, but that service has init scripts, its own command or build, or an image other than the official one, and may be set up differently. |
| `hidden_address` | The address is hidden because its variable is named like a secret (`AUTH_URL`, `*_DSN`), or because a part of it may be a password. |
| `shared_variable` | Several services have the same variable with the same value, as with a shared `.env` file, and nothing shows that this one uses it. |
| `browser_or_container` | A web address on `localhost` is right for a browser on your machine, and wrong for another container. |

A host listed in the service's `extra_hosts` or `external_links` is known, and
is not reported. With `network_mode: service:<name>`, those of that service count
too. The names Compose gives containers, such as `shop-db-1`, are also known.

The last lines say how much was checked, and what was not:

```text
Checked: 3 services, 4 connections
Note: Services behind inactive profiles were not checked: debug. To check them too, add them to COMPOSE_PROFILES.
Note: 1 variable is not set, so Compose used an empty value: DB_HOST.
```

In the JSON these are `checked` and `notices`. Notes never change the exit code.
They also appear when there is no active service, when no connection was found,
and when the project has `jobs` or `pre_start` steps, which are not read yet.

**Strict checks against an old copy of the JSON Schema fail.** The schema allows
no unknown fields, so a copy from version 1.0.1 or earlier rejects `unchecked`,
`unchecked_count`, `checked` and `notices`. Update the copy.

### What it checks, and what it doesn't

`validate` reads connection URLs, connection strings (`Host=db;Port=5432;...`),
lists of Kafka brokers, and `*_HOST`, `*_ADDR` or `*_ADDRESS` variables. It reads
`*_SERVER`, `*_BROKER` and `*_HOSTNAME` only with a matching login, and judges only
those whose name says that it is a database, a mail server or a broker (`DB_SERVER`). It checks hosts, networks, ports, health check conditions and PostgreSQL logins.
It also checks host ports that are used twice, quotes in values, `$$NAME` in health
checks, and shared networks. "No problems found" covers only these. It does not see:

- addresses in other settings (`PGHOST`), commands or configuration files,
- wrong logins for other databases, such as MySQL.

### Rules

Each rule targets a configuration that `docker compose config` accepts but
that fails at runtime.

| Rule | Finds | Severity |
|---|---|---|
| SD101 | A connection URL, connection string or `*_HOST` naming a host no service answers to (with a hint) | error |
| SD102 | A service referring to another one it shares no network with | error |
| SD103 | A published host port used between containers (or PostgreSQL on an undeclared port) | error (warning) |
| SD104 | `localhost` used to reach another service, such as a database | warning |
| SD105 | `condition: service_healthy` on a service without a healthcheck | warning |
| SD106 | A PostgreSQL client whose password (compared without revealing it) or user differs from the server's | error (warning) |
| SD107 | The `postgres` image without a superuser password (for example from an unset variable) | warning |
| SD108 | A PostgreSQL client asking for a database the server does not create | warning |
| SD109 | Two services that publish the same port on the host | warning |
| SD110 | An address, number or boolean with quotes that became part of the value (`- PORT="80"`) | warning |
| SD111 | `$$NAME` in a health check that runs without a shell (`["CMD", ...]`) | warning |
| SD112 | A service in another one's network (`network_mode: service:...`) that has `ports` of its own, or that others call by its own name | error |

Each one is documented with its runtime symptom and the limits of its
detection in [fault-scenarios.md](fault-scenarios.md). All but SD110 and SD111
have been confirmed at runtime in an isolated environment. The rules were also run
against a [corpus of 39 real-world Compose projects](corpus-review.md).

### Checking the running project

```bash
stackdoctor validate --live
stackdoctor validate --live --probe --fail-on warning
```

`--live` also inspects the project's running containers, with eleven more
rules (SD201-SD211): whether they exited, never started, restart or are unhealthy
(with the last error in the log of one that stopped), whether they
are on the networks the configuration lists, whether published ports answer
on the host, and which known errors PostgreSQL logged, such as
`password authentication failed`. It never starts or changes the project's
containers and never reads their environment.

`--probe` also checks names, ports and PostgreSQL readiness from inside each
service's networks, with short-lived, hardened probe containers that receive
no credentials. See [live-checks.md](live-checks.md) for what is collected
and the limits.

## Diagnosing with AI

`stackdoctor diagnose` runs StackDoctor's own investigation agent: a small,
hand-written loop that uses the same read-only MCP tools external agents get.
The model decides which tools to call, then submits a root cause, findings and
a suggested fix, each citing the evidence the tools returned.

```bash
stackdoctor diagnose path/to/project      # gemini-3.5-flash-lite, low thinking level
stackdoctor diagnose --live               # also inspect the running containers
stackdoctor diagnose --json               # the diagnosis as JSON
stackdoctor diagnose -f compose.prod.yaml # Compose files, as for scan and validate
stackdoctor diagnose --provider groq
stackdoctor diagnose --provider ollama --model MODEL
stackdoctor diagnose --provider groq \
  --fallback groq:qwen/qwen3.8-27b --fallback gemini:gemini-3.5-flash-lite
```

StackDoctor checks every citation against the evidence it actually collected
in that run, and records the cited value. Claims whose citations do not
resolve are reported separately as unsupported. A resolvable citation shows
that the cited data exists; it does not prove the diagnosis, so check it. The
suggested fix is only text: nothing is changed.

What StackDoctor's own rules found, and what they couldn't check, is always
shown next to the AI's answer (`checks` in the JSON), also when the run stops
early. If the AI finds no problem but the rules do, the result says so.

Before it starts, `diagnose` says what is sent to whom and the run's limits, and
then prints each step. Both go to stderr, so `--json` output stays clean.

Installing a provider's extra, its key and the `.env` file are covered in
[providers.md](providers.md), with each provider's details. In short:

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

Data is redacted before it leaves StackDoctor (twice: in the engine, and
again before the provider), and API keys are never logged, stored or passed
to the MCP server. The redacted data is still sent to the provider you
choose (Google, Groq, Anthropic, or the server at `--base-url`); with Ollama
it stays on your machine. On the Gemini API free tier, Google may use what
it receives to improve its products.

### Limits, models and output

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

`--json` output follows the [Diagnosis JSON Schema](schema/diagnosis.schema.json).

## MCP server

`stackdoctor mcp` runs an [MCP](https://modelcontextprotocol.io) server over
stdio with three read-only tools:

| Tool | Returns |
|---|---|
| `discover_compose_project` | The same redacted result as `stackdoctor scan --json` |
| `validate_compose_project` | The same report as `stackdoctor validate --json` |
| `inspect_compose_runtime` | The live checks of `stackdoctor validate --live`; probe containers only with `--allow-probes` |

The tools only reach projects inside the allowed roots. Paths are resolved,
including `..` and symlinks, before they are checked. Clients may start servers
from any working directory, so always pass `--root`, as an absolute path (`~` is
not expanded).

**Claude Code:**

```bash
claude mcp add --transport stdio stackdoctor -- \
  uvx --from stackdoctor-cli stackdoctor mcp --root /absolute/path/to/your/projects
```

**Claude Desktop** (`claude_desktop_config.json`), and **VS Code** (`.mcp.json` in
the workspace, with `"type": "stdio"` added next to `command`):

```json
{
  "mcpServers": {
    "stackdoctor": {
      "command": "uvx",
      "args": [
        "--from", "stackdoctor-cli", "stackdoctor", "mcp",
        "--root", "/absolute/path/to/your/projects"
      ]
    }
  }
}
```

Most other clients use the same fields; see your client's documentation. From a
clone of the repository, use `"command": "uv"` with
`"args": ["--directory", "/absolute/path/to/stackdoctor", "run", "stackdoctor", "mcp", "--root", "..."]`
instead.

`--root` can be repeated. `--timeout` (default 30 seconds) bounds each
`docker compose config` call, and clients cannot change it. `--no-live-tools`
hides `inspect_compose_runtime` entirely, and `--log-level` (default INFO) sets
the server's stderr logging. If the client cannot find `uvx` or `uv`, use its
absolute path as `command`.

MCP clients usually start servers with only a few environment variables. If the
tool reports that the Docker CLI was not found, add its folder (`which docker`
shows it) to the server entry, for example
`"env": {"PATH": "/usr/local/bin:/usr/bin:/bin"}`. If the
tool reports that the Docker Compose plugin was not found, Docker cannot find it
in that environment. On Windows, add `"env": {"ProgramFiles": "C:\\Program Files"}`
to the server entry; Docker uses that variable to find
`C:\Program Files\Docker\cli-plugins`.

## Exit codes

| Code | `scan` | `validate` | `diagnose` |
|---|---|---|---|
| 0 | Success | No findings at or above `--fail-on` (default: `error`) | A diagnosis, or no problem found |
| 1 | | Findings at or above `--fail-on` | |
| 2 | Invalid usage | Invalid usage, or the `--json-file` could not be written | Invalid usage |
| 3 | Project could not be discovered | Project could not be discovered | Project could not be discovered |
| 4 | | `--live` checks could not run (for example, Docker is not running) | `--live` checks could not run |
| 5 | | | No supported diagnosis (a limit was reached, or the answer was invalid or unsupported) |
| 6 | | | The provider is not installed or configured, or it failed |
| 70 | Internal error, a bug in StackDoctor | Internal error | Internal error |

Errors go to stderr. With `--github` they are annotations on stdout.

## Troubleshooting

| Message | What to do |
|---|---|
| `The Docker Compose plugin was not found` | [Install the plugin](https://docs.docker.com/compose/install/), and check it with `docker compose version`. |
| `This version of Docker Compose is too old` | Update to Compose 2.3.4 or later. |
| `Compose file not found: ... is relative to the project directory` | Unlike `docker compose -f`, `-f` is looked up in the project directory you pass. |
| `docker compose config failed ...` | Compose itself cannot read the project. The text after it is Compose's own error; often a `.env` file or a required variable is missing. |
