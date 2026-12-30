# StackDoctor Architecture

This document records the architectural decisions StackDoctor is built on.
These parts exist:

- **Compose discovery and secret redaction** (sections 1 and 4) back
  `stackdoctor scan`.
- **Dependency mapping and configuration validation** (sections 1 and 5) back
  `stackdoctor validate`, with seventeen fault scenarios (see
  [`fault-scenarios.md`](fault-scenarios.md)).
- **Login rules** for PostgreSQL (SD106-SD108), and for MySQL, MariaDB and RabbitMQ
  (SD115), comparing secrets through equality labels (section 4).
- **Live checks** (`validate --live`, section 1): read-only container
  inspection, host port checks and PostgreSQL log events, plus hardened probe
  containers with `--probe` (section 6).
- **Structured evidence** (section 5), with a versioned JSON Schema.
- **The MCP server** (section 2) exposes all of it through `stackdoctor mcp`.
- **A real-world corpus** of 39 awesome-compose projects and **runtime
  confirmation** of every fault scenario, in isolation.
- **A GitHub Action** ([`github-action.md`](github-action.md)): `validate` in
  a workflow, with annotations and a job summary (`validate --github`). It
  is deterministic.

Nothing in StackDoctor calls an AI model. Versions 1.0 and 1.1 had an agent of their own;
[why it was removed](benchmark.md).

Unit tests run without Docker. Tests that need Docker run in separate
Ubuntu-only workflows: live tests against a real `docker compose`
(`.github/workflows/docker-integration.yml`) and the action's self-test
(`.github/workflows/action-selftest.yml`).

## Overview

StackDoctor is one engine with two ways in:

```text
     AI apps and agents
     (Claude, HolmesGPT, ...)
            |
  MCP interface (official SDK)        CLI (Typer), GitHub Action
            |                             |
            +--------------+--------------+
                           |
  Deterministic validation engine
  discovery, dependency map, config checks, connectivity,
  evidence collection, secret redaction (before any output)
```

## 1. Deterministic validation engine

A standalone Python engine that performs service discovery, dependency mapping,
configuration validation, connectivity checks, and evidence collection with
**no LLM involved**. `stackdoctor scan` and `stackdoctor validate` must work
without any AI API key.

Service discovery uses `docker compose config --format json` rather than a
custom YAML parser. Docker Compose already handles environment substitution,
file merging, profiles, and normalization, and reimplementing that would be
error-prone.

**Dependency mapping** (`stackdoctor.dependencies`) works on the
already-redacted model, so no secret value can reach the map. Redaction keeps
URL hosts and ports, so connection URLs still reveal their targets; a value
that was fully redacted (for example under a `*_DSN` key) is not analyzed.

- *Declared* dependencies come from `depends_on`, `links` and
  `network_mode: service:<name>`.
- *Inferred* dependencies come from environment variables: URLs anywhere in a
  value, connection strings, lists of Kafka brokers, and `*_HOST` / `*_ADDR`
  variables with an optional matching `*_PORT`.
  Bind and listen variables, and a bare `HOST`, are ignored, because they name
  the server's own address.
- A host matches a service by service name, network alias, container name, or
  a `links` alias of the referring service. Matching ignores case, as DNS does.
- Each record keeps only names, the variable name, scheme and port, never a
  value.
- Hosts that match no service are kept as host references, classified as
  loopback, IP, external (contains a dot) or unknown, for validation to use.

**What can be judged** (`stackdoctor.references`) is decided in one place,
before any rule runs. Each reference to an unknown or loopback host gets a
verdict: a problem, fine, or unchecked with a reason. SD101, SD104, the
report's `unchecked` list and the choice of hosts to probe all use it. An
unchecked connection is not a finding with a lower severity, because everything
that reads findings would treat it as a problem. A variable that several
services share, usually from one `env_file`, says little about which of them uses
it, so without another sign it is unchecked too. A false error costs more trust
than a missed problem, and a gap is always stated.

**Apps outside Docker** (`stackdoctor.appenv`). The `.env` files of an app that runs on the host join
Compose's output as one more service before it is redacted, so their passwords are only compared
through the same equality labels (section 4). Compose reads a `.env` too, so its output depends on
which one is there. It is run again with `--env-file`, for each setup that a file can belong to:

| File | Compose with |
|---|---|
| `.env` next to the Compose file | its own choice |
| an example next to it | that example |
| another file next to it (`.env.local`) | its own choice, and that file |
| an example in another folder | the examples next to the Compose file. Without one: its own choice, or no comparison if there is a `.env` |
| another file in another folder | its own choice, a file with the same name next to the Compose file and, without a `.env`, the examples |

Only a problem that all of them have is reported. A setup that Compose refuses is left out. The MCP
server does not read these files.

**Scope.** A report also says how many services and connections were checked, and
has notices about what was not looked at (`stackdoctor.scope`): inactive
profiles, `jobs`, `pre_start` steps and variables that are not set. The names of
those variables come from Compose's warnings. A name that could be a part of a
password (`pa$word`) is counted, not shown.

**Inactive profiles.** Compose leaves out services behind inactive profiles.
`discover()` runs `config --profiles` to name them. Only when a host matches
nothing and the project has any, it also runs `--profile '*' config`. From that
output, which
contains the secrets of every service, only names and profiles are read. A
failure never fails the run: if there are profiles that cannot be read, the
connection is unchecked, and if Compose cannot say whether there are any, the
error stays.

**Live checks** (`stackdoctor.live`, `validate --live`) inspect a running
project read-only: allowlisted container state from `docker inspect` (through a
Go template, so the container environment is never returned), and TCP
connections from the host to published ports. Live rules (SD2xx) turn the
snapshot into findings that cite `container_inspect` and `host_probe` evidence
items. Every Docker command is time-limited, the whole collection has a budget,
and there are no retries. PostgreSQL containers' newest log lines are read
for three known connection errors; only normalized events are kept, never raw
lines. Of a container that stopped, the command line also shows one redacted line
of its log (`stackdoctor.errorlog`); the MCP server never reads it. With `--probe`, short-lived probe containers check names, ports and
`pg_isready` from inside each service's networks. See
[`live-checks.md`](live-checks.md).

## 2. MCP interface

The engine's diagnostic capabilities are exposed as tools through the
**official MCP Python SDK** (the `mcp` package, v2) and its bundled
high-level server, `MCPServer`. It was called FastMCP before SDK v2, and it is
not the separate `fastmcp` package. `stackdoctor mcp` serves it over stdio.

The MCP layer adds no diagnostic logic: each tool calls the same engine
function the CLI uses and returns the same redacted model. There are three
tools, all annotated as read-only, non-destructive and idempotent (with
`--allow-probes`, `inspect_compose_runtime` is not read-only):

- `discover_compose_project` wraps `discover()` and returns the
  `ComposeProject` that `stackdoctor scan --json` prints.
- `validate_compose_project` wraps `discover()` and `validate_project()`, and
  returns the `ValidationReport` that `stackdoctor validate --json` prints.
- `inspect_compose_runtime` also runs the live checks and returns the report
  that `stackdoctor validate --live --json` prints. Its time budget, like the
  command timeout, is fixed when the server starts.

All three share one path-checking discovery function, so they cannot drift apart in
what they allow.

**Path restriction.** The caller is an agent, not the person who started the
server, so tools may only reach directories under allowed roots: the
`--root` options, or the current directory by default. The project directory
and every Compose file are resolved (following `..` and symlinks) before they
are compared with the roots, which are resolved at startup. The root check runs
before any existence check, so the tool cannot be used to probe for paths
outside the roots. Compose's own `include:`, `extends:` and `env_file:` entries
are part of the project's definition and are not restricted.

**Bounded execution.** The `docker compose config` timeout is set when the
server starts (`--timeout`, default 30 seconds) and is not a tool argument, so a
client cannot raise it.

**Server options.** `--no-live-tools` does not register `inspect_compose_runtime`
at all, so clients can only work from the configuration. `--log-level` (default INFO)
sets stderr logging; log messages carry only the redacted text of tool errors.

**Errors.** A `DiscoveryError` becomes an MCP tool error (`is_error`) that
carries only its already-redacted message. Path errors use fixed messages that
contain no host paths, and `<root>` replaces the path of an allowed root in
Compose's messages. Any unexpected exception reaches the client only as the
SDK's generic `Error executing tool <name>`, with no traceback.

## 3. External agent compatibility

Any MCP-capable agent, such as HolmesGPT or Claude, can call StackDoctor's
tools. StackDoctor does not depend on any particular agent.

## 4. Secret redaction

`docker compose config --format json` can expose resolved environment
variables, including secrets. Therefore:

- Redaction happens **inside the core engine**, before data reaches the CLI,
  MCP interface, logs or reports.
- Secret-key detection is case-insensitive.
- Credentials in connection URLs are removed while host and port are kept. A
  password may contain unescaped `/`, `?`, `#` or spaces. If it is unclear where
  the login ends, everything after `://` is removed.
- Tokens with a known form (GitHub, AWS, Slack and others), JSON Web Tokens,
  private keys and the secret part of webhook URLs are hidden whatever the
  variable is called.
- Secrets from the caller's environment are hidden wherever the project inserts
  them with `${NAME}`, unless the value is an ordinary word, number or URL.
- Everything to hide is found in the original text and then replaced at once.
  Replacing one secret first could make another unrecognizable.
- Diagnostic outputs use **allowlisted fields** rather than raw configuration.
- Empty values are not secrets and are kept (`""`), because an empty
  password is a common misconfiguration.
- **Equality labels.** Rules sometimes need to know whether two secrets are
  equal (a client's database password and the server's). Discovery, the only
  code that sees raw values, assigns each secret a per-project label before
  redaction (`secret-1`, ...); equal values share a label. Only labels are
  stored, never values or hashes, and the model rejects anything that is not a
  label. They reveal which secrets are equal, and nothing else.
- **Known secrets.** To hide the project's secrets in a log line, `ComposeProject`
  keeps their values in a private `KnownSecrets` object. It can only hide them in a
  text: it is in no output, and printing it shows a count.
- Automated tests assert that known fixture secrets never appear in any output.

## 5. Evidence requirements

Every finding must reference actual collected evidence, and the references are
validated in code. `stackdoctor validate`
runs deterministic rules (`stackdoctor.rules`), which are plain functions from
a redacted `ComposeProject` to findings.

Collected data is stored as **evidence items** (`EvidenceItem`). Each has:

- an `id`, unique within the report. The discovered configuration is the item
  `config`; live checks add items such as `inspect:db`;
- a `source`: `compose_config`, `container_inspect`, `host_probe`,
  `network_probe`, `container_log` or `env_file`;
- a fixed `description` of how it was collected, and `collected_at` for data
  that depends on time;
- `data`: allowlisted, already-redacted fields. Every string in it is
  redacted once more when the item is created, as a last line of defense.

Each `Finding` must cite at least one `EvidenceRef`: an `item` ID, a `path`
into that item's data, addressed by key (for example
`("services", "api", "environment", "DATABASE_URL")`; a tuple, because service
names may contain dots), and the redacted `excerpt` found there.

Validation is enforced at three points:

1. Rules create references with `make_evidence` / `make_item_evidence`, which
   resolve the path first.
2. A `ValidationReport` carries every item its findings cite, and rejects a
   reference to an item it does not hold.
3. `validate_project` resolves every reference again against the report's
   own items (`check_report`) before returning it. A rule that cites data that
   is missing or says something else raises instead of producing a finding.
   Tests do the same for every rule on every fixture.

The report's JSON shape is versioned (`schema_version`) and published as
[`schema/validation-report.schema.json`](schema/validation-report.schema.json),
which a test keeps in sync with the models.

- A valid evidence reference does not by itself prove a diagnosis. Findings
  are claims supported by evidence, not guaranteed truths.
- Logs, configuration, and tool results are untrusted data, never instructions.

## 6. Safety boundaries

- Diagnostic operations are read-only by default. Changes to infrastructure
  require explicit authorization.
- Tool execution is bounded by time limits.
- MCP results go to the AI app that asked, and so usually to its provider. They are
  redacted, and the server never sends anything anywhere itself.
- Live checks are opt-in (`--live`) and read-only. The only live check that
  creates anything is `--probe`: probe containers that are removed when they
  finish, hardened (read-only, no capabilities, unprivileged, resource
  limits, no environment) and bounded (timeouts, at most 20 per call). They
  send no credentials, and external hosts are never probed. The MCP tool runs
  probes only when the server operator allows them (`--allow-probes`).
- Fault injection runs only in dedicated, isolated test environments. The
  runtime fault tests (`--run-runtime`) start broken fixtures under unique
  project names, on internal networks, without published ports, with pinned
  images, and always tear them down with their volumes
  (`tests/runtime_harness.py`). In CI they run on disposable GitHub runners.
