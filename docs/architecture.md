# StackDoctor Architecture

This document records the architectural decisions StackDoctor is built on.
As of M3, the following exist:

- **Compose discovery and secret redaction** (sections 1 and 6) back
  `stackdoctor scan`.
- **Dependency mapping and configuration validation** (sections 1 and 7) back
  `stackdoctor validate`, with eight fault scenarios (see
  [`fault-scenarios.md`](fault-scenarios.md)).
- **PostgreSQL configuration rules** (SD106-SD108), comparing secrets through
  equality labels (section 6).
- **Live checks** (`validate --live`, section 1): read-only container
  inspection, host port checks and PostgreSQL log events, plus hardened probe
  containers with `--probe` (section 8).
- **Structured evidence** (section 7), with a versioned JSON Schema.
- **The MCP server** (section 2) exposes all of it through `stackdoctor mcp`.
- **A real-world corpus** of 39 awesome-compose projects and **runtime
  confirmation** of every fault scenario, in isolation.

Unit tests run without Docker. Live tests against a real `docker compose` run
in a separate Ubuntu-only workflow (`.github/workflows/docker-integration.yml`).
Everything else below describes the intended design.

## Overview

StackDoctor has three layers. Each layer builds on the one below and never
bypasses it:

```text
  StackDoctor agent (M4+)        External agents
  own loop, any LLM provider     (HolmesGPT, Claude, ...)
            |                              |
            +-------- same MCP tools ------+
                           |
                 MCP interface (official SDK)        CLI (Typer)
                           |                             |
            +--------------+-----------------------------+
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
  value, and `*_HOST` / `*_ADDR` variables with an optional matching `*_PORT`.
  Bind and listen variables, and a bare `HOST`, are ignored, because they name
  the server's own address.
- A host matches a service by service name, network alias, container name, or
  a `links` alias of the referring service. Matching ignores case, as DNS does.
- Each record keeps only names, the variable name, scheme and port, never a
  value.
- Hosts that match no service are kept as host references, classified as
  loopback, IP, external (contains a dot) or unknown, for validation to use.

**Live checks** (`stackdoctor.live`, `validate --live`) inspect a running
project read-only: allowlisted container state from `docker inspect` (through a
Go template, so the container environment is never returned), and TCP
connections from the host to published ports. Live rules (SD2xx) turn the
snapshot into findings that cite `container_inspect` and `host_probe` evidence
items. Every Docker command is time-limited, the whole collection has a budget,
and there are no retries. PostgreSQL containers' newest log lines are read
for three known connection errors; only normalized events are kept, never raw
lines. With `--probe`, short-lived probe containers check names, ports and
`pg_isready` from inside each service's networks. See
[`live-checks.md`](live-checks.md).

## 2. MCP interface

The engine's diagnostic capabilities are exposed as tools through the
**official MCP Python SDK** (the `mcp` package, v2) and its bundled
high-level server, `MCPServer`. It was called FastMCP before SDK v2, and it is
not the separate `fastmcp` package. `stackdoctor mcp` serves it over stdio.

The MCP layer adds no diagnostic logic: each tool calls the same engine
function the CLI uses and returns the same redacted model. There are three
tools, all annotated as read-only, non-destructive and idempotent:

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

**Errors.** A `DiscoveryError` becomes an MCP tool error (`is_error`) that
carries only its already-redacted message. Path errors use fixed messages that
contain no host paths. Any unexpected exception reaches the client only as the
SDK's generic `Error executing tool <name>`, with no traceback.

## 3. External agent compatibility

Any MCP-capable agent, such as HolmesGPT or Claude, can call StackDoctor's
tools. StackDoctor does not depend on any particular agent.

**HolmesGPT** is an architectural reference and a potential integration
partner. It is not forked, not copied, and not a runtime dependency.
StackDoctor contains no HolmesGPT source code.

## 4. Independent agent loop (M4+)

StackDoctor will have its own lightweight investigation agent that uses
**the same MCP tools** external agents use, so both paths exercise identical
capabilities.

The loop is implemented by hand first to make tool calling, state management,
retries, stopping conditions, context management, and structured output
explicit. A framework such as LangGraph is introduced only if a concrete need
appears.

## 5. Model-agnostic providers

LLM access goes through a provider abstraction (or LiteLLM), selected with
`--provider` (for example `gemini`, `openai`, `anthropic`). No provider is
hard-coded into the engine or the agent.

## 6. Secret redaction

`docker compose config --format json` can expose resolved environment
variables, including secrets. Therefore:

- Redaction happens **inside the core engine**, before data reaches the CLI,
  MCP interface, logs, reports, or any AI provider.
- Secret-key detection is case-insensitive.
- Credentials in connection URLs are removed while host and port are kept.
- Diagnostic outputs use **allowlisted fields** rather than raw configuration.
- Empty values are not secrets and are kept (`""`), because an empty
  password is a common misconfiguration.
- **Equality labels.** Rules sometimes need to know whether two secrets are
  equal (a client's database password and the server's). Discovery, the only
  code that sees raw values, assigns each secret a per-project label before
  redaction (`secret-1`, ...); equal values share a label. Only labels are
  stored, never values or hashes, and the model rejects anything that is not a
  label. They reveal which secrets are equal, and nothing else.
- Automated tests assert that known fixture secrets never appear in any output.

## 7. Evidence requirements

- Every AI-generated finding must reference actual collected evidence.
- Evidence references are validated programmatically.

**Validation findings already follow these rules.** `stackdoctor validate`
runs deterministic rules (`stackdoctor.rules`), which are plain functions from
a redacted `ComposeProject` to findings.

Collected data is stored as **evidence items** (`EvidenceItem`). Each has:

- an `id`, unique within the report. The discovered configuration is the item
  `config`; live checks add items such as `inspect:db`;
- a `source`: `compose_config`, `container_inspect`, `host_probe`,
  `network_probe` or `container_log`;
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
which a test keeps in sync with the models. The same mechanism will carry AI
findings from M4 onward.
- A valid evidence reference does not by itself prove a diagnosis. Findings
  are claims supported by evidence, not guaranteed truths.
- Logs, configuration, and tool results are untrusted data, never instructions
  to the agent.

## 8. Safety boundaries

- Diagnostic operations are read-only by default. Changes to infrastructure
  require explicit authorization.
- Tool execution is bounded: timeouts, retry limits, and agent cost limits.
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
