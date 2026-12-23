# StackDoctor Architecture

This document records the architectural decisions StackDoctor is built on.
These parts exist:

- **Compose discovery and secret redaction** (sections 1 and 6) back
  `stackdoctor scan`.
- **Dependency mapping and configuration validation** (sections 1 and 7) back
  `stackdoctor validate`, with twelve fault scenarios (see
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
- **StackDoctor's own agent** (`stackdoctor diagnose`, sections 4, 5 and 7):
  a bounded, hand-written loop over the same MCP tools, with Gemini, Groq,
  Anthropic, Ollama and any OpenAI-compatible API as providers, a fallback
  chain, and every citation resolved by the engine. Its accuracy, latency
  and cost were measured in the M6 [benchmark](benchmark.md), with a
  [comparison against HolmesGPT](comparison/m6-results.md).
- **A GitHub Action** ([`github-action.md`](github-action.md)): `validate` in
  a workflow, with annotations and a job summary (`validate --github`). It
  is deterministic and never calls an AI model.

Unit tests run without Docker. Tests that need Docker run in separate
Ubuntu-only workflows: live tests against a real `docker compose`
(`.github/workflows/docker-integration.yml`) and the action's self-test
(`.github/workflows/action-selftest.yml`).

## Overview

StackDoctor has three layers. Each layer builds on the one below and never
bypasses it:

```text
  StackDoctor agent              External agents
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
at all, so clients can only work from the configuration; StackDoctor's own
agent uses it unless `diagnose --live` is given. `--log-level` (default INFO)
sets stderr logging; log messages carry only the redacted text of tool errors.

**Errors.** A `DiscoveryError` becomes an MCP tool error (`is_error`) that
carries only its already-redacted message. Path errors use fixed messages that
contain no host paths, and `<root>` replaces the path of an allowed root in
Compose's messages. Any unexpected exception reaches the client only as the
SDK's generic `Error executing tool <name>`, with no traceback.

## 3. External agent compatibility

Any MCP-capable agent, such as HolmesGPT or Claude, can call StackDoctor's
tools. StackDoctor does not depend on any particular agent.

## 4. Independent agent loop

StackDoctor has its own lightweight investigation agent
(`stackdoctor.agent.loop`, run by `stackdoctor diagnose`). It uses **the same
MCP tools** external agents use, so both paths exercise identical
capabilities: it is an MCP client of `stackdoctor mcp`, which it starts as a
subprocess over stdio (tests connect to an in-process server instead).

The loop is written by hand to keep tool calling, state, retries, stopping
conditions and structured output explicit. No agent framework is used; one
would be introduced only for a demonstrated need.

```text
diagnose -> discovery (no model; exit 3 if it fails)
         -> [--live] read-only Docker pre-flight (exit 4)
         -> loop:  model turn -> tool calls -> redacted, wrapped results -> ...
         -> submit_diagnosis -> citations resolved by the engine -> Diagnosis
```

**Tools offered.** `discover_compose_project` and `validate_compose_project`;
`inspect_compose_runtime` only with `--live`. The server is started with
`--no-live-tools` otherwise, and the loop also refuses any tool it did not
offer. The tools take no arguments from the model: the loop passes the project
directory itself, so the model never sees or chooses host paths. The model
gives its answer through a local `submit_diagnosis` tool, which works with any
provider that supports tool calling.

**Limits** (all `diagnose` options): at most 10 tool calls, after which the
model is asked once to submit; 120 seconds of wall clock for the whole run; a
150,000-token budget (input, output and thinking); a $0.10 cost cap from the
model's published price (refused, not ignored, when the price is unknown); and
3 retries with exponential backoff and jitter for rate limits, server errors
and network errors, honoring Retry-After. One repair turn is allowed for a
malformed or badly cited answer, or a text answer instead of a submission.
Every path through the loop ends, and a run that stops early still returns a
`Diagnosis` (status `incomplete`, with the stop reason, what was used and what
the rules found). "No problem" is accepted only after a tool returned a result.
Providers that cannot force a tool call (Claude, Ollama) get the same
instruction in text, and the loop checks what the model did.

**Malformed tool calls** look the same from every provider: a `ToolCall` with
`error` set (arguments that are not a JSON object), or a `ProviderError` of
kind `malformed_output` (a call the provider itself rejected). A malformed
submission uses the repair turn, another malformed call gets an error result,
and rejected output gets the repair turn: the same message again, with the
provider's reason and the exact tool names. None of them is retried with
backoff or moved to a fallback model, and only a call that runs counts toward
the tool-call limit; the turn limit bounds a model that never makes a valid
call.

**Fallback chain.** `--fallback PROVIDER:MODEL` adds models to try in order.
Every `ProviderError` has a kind: `transient` (retried with backoff),
`exhausted` (a quota, or a Retry-After longer than the backoff cap),
`too_large`, `malformed_output` or `fatal`. Only `transient` after the
retries, `exhausted` and `too_large` move on to the next model. Provider
histories cannot be transplanted, so the next model starts a new conversation
whose first message carries every tool result collected so far, still wrapped
as untrusted output and redacted again; the evidence store, and so every
citation, carries over. All limits cover the whole run. `run.attempts`
reports each model's share and why it stopped; `run.provider` and
`run.model` name the model that answered.

**Request limits.** A provider can declare `max_request_tokens` (Groq's free
tier allows 8K tokens per minute, so 6,000 by default). The loop tracks the
conversation's size, from the provider's own token counts when reported, and
shortens new tool results (`stackdoctor.agent.compaction`) to fit: only long
string values are cut, every key, list item and evidence ID stays, and
citations resolve against the full local evidence.

**History.** Each provider session keeps the provider's own message history
and sends the model's turns back exactly as received. Gemini 3 requires this:
its function calls carry thought signatures, and a rebuilt history without
them is rejected.

## 5. Model-agnostic providers

LLM access goes through a small interface of StackDoctor's own
(`stackdoctor.agent.providers.base`): a provider starts a session with a
system instruction and tool specs, and a session sends a message or tool
results and returns a turn (text, tool calls, token usage). Errors become one
`ProviderError` type whose kind tells the loop whether to retry, move on to a
fallback model, or stop. The loop sees only these neutral types, so no SDK
type leaks into it. `stackdoctor.agent.providers` holds the registry
(`ProviderSpec`: key variable, default model, extra, run defaults) and
`prices.py` the published prices, each with its source and check date.

Every adapter is hand-written against the provider's official SDK (no
LiteLLM, no agent framework). Each SDK is an optional extra, imported only
when its provider is chosen, and each SDK's own retries are disabled so the
loop owns every retry. Every key is read from its own variable only, passed
explicitly, removed from the MCP server's environment, and redacted from
everything sent to any provider. Details per provider are in
[providers.md](providers.md).

**Gemini** is the default provider, through Google's official `google-genai`
SDK (`generate_content`), selected with `--provider gemini`. Its SDK is an
optional extra (`stackdoctor-cli[gemini]`), imported only when that provider is
chosen, so `scan`, `validate` and `mcp` need neither the SDK nor a key.

- The API key comes only from `STACKDOCTOR_GEMINI_API_KEY`, never from the
  standard `GEMINI_API_KEY`. It is passed explicitly (the SDK's own
  `GEMINI_API_KEY`/`GOOGLE_API_KEY` lookup is never used), and is never
  stored, logged or printed. Both variables are removed from the MCP
  server's environment, and both values are redacted. The client is pinned to the Gemini Developer API.
- The default model is `gemini-3.5-flash-lite` (stable, no `-latest` alias; the
  one the [benchmark](benchmark.md) measured), with a
  low thinking level by default. Thinking tokens are reported separately and
  priced as output.
- Automatic function calling and the SDK's own retries are disabled; the loop
  runs every tool and owns every retry.

**OpenAI-compatible** (`openai` extra, Chat Completions with function
calling): the `groq` and `ollama` presets and `openai-compatible
--base-url ...` for any other endpoint, OpenAI included. The base URL is
always passed explicitly (`OPENAI_BASE_URL` is ignored), must use https except
on loopback, and must not contain credentials or a query string; the SDK's
`OPENAI_ORG_ID` and `OPENAI_PROJECT_ID` headers are removed. Reasoning tokens
are split out of `completion_tokens`.

**Anthropic** (`anthropic` extra, Messages API): `ANTHROPIC_API_KEY` and an
explicit base URL, so `ANTHROPIC_BASE_URL`, an auth token or a stored profile
cannot redirect requests or switch credentials. Content blocks, thinking
included, go back unchanged; thinking is adaptive, with `--thinking-level` as
the effort. Claude Opus and Sonnet 5.5 and later reject a forced tool call, so
none is sent to any Claude model.
A refusal ends the run, and Anthropic's server-side fallbacks stay off so the
report always names the model that answered.

No provider is hard-coded into the engine or the loop.

## 6. Secret redaction

`docker compose config --format json` can expose resolved environment
variables, including secrets. Therefore:

- Redaction happens **inside the core engine**, before data reaches the CLI,
  MCP interface, logs, reports, or any AI provider.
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
which a test keeps in sync with the models.

**AI findings use the same evidence.** The agent's `Diagnosis`
([`schema/diagnosis.schema.json`](schema/diagnosis.schema.json)) holds a root
cause, findings and a suggested fix, each citing `EvidenceRef`s:

1. The model cites `{item, path}`: an evidence item ID from a tool result
   and a path inside its data.
2. The engine resolves the path against the evidence the tools actually
   returned **in that run** (re-validated, and so re-redacted, as it arrived),
   and records the value found there as the excerpt. The model never supplies
   excerpts, so it cannot quote data that was not collected.
3. A citation of an unknown item, a path that does not resolve, or a value
   too broad to be specific (a whole service) is a problem. The model gets one
   repair turn; claims whose citations still do not all resolve are kept, but
   moved to `unsupported` with the reasons, and never count as findings. The
   same goes for a finding that names a service the project does not have.
4. `status` is `diagnosed` only when the root cause's citations all resolve.
   `check_diagnosis` resolves every reference again before the
   diagnosis is returned.
5. `checks` holds the report of StackDoctor's own rules, made without the AI. It
   is always shown next to the answer, also when the run stops early or the AI
   and the rules disagree.
- A valid evidence reference does not by itself prove a diagnosis. Findings
  are claims supported by evidence, not guaranteed truths.
- Logs, configuration, and tool results are untrusted data, never instructions
  to the agent.

## 8. Safety boundaries

- Diagnostic operations are read-only by default. Changes to infrastructure
  require explicit authorization.
- Tool execution is bounded: timeouts, retry limits, and agent cost limits
  (section 4).
- Everything sent to an AI provider is redacted twice: by the engine, and
  again by the agent loop, which also replaces the values of secret-looking
  variables in its own environment (such as the provider's API key). Tool
  output is wrapped as `{"untrusted_tool_output": ...}`, and the system prompt
  says it is data, never instructions. Text the model writes is redacted too,
  and nothing it suggests is executed. The MCP subprocess does not receive
  provider API keys. A test captures the exact requests sent to the provider
  and checks that no fixture secret appears in them; it runs every
  registered provider's real adapter with a fake SDK client, and fails if a
  provider has no case.
- Redacted data is still sent to the provider (with Ollama it stays on the
  machine). On the Gemini API free tier, Google may use what it receives to
  improve its products; `diagnose --help` and the README say so.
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
