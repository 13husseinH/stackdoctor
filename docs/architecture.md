# StackDoctor Architecture

This document records the architectural decisions StackDoctor is built on.
Today, Compose discovery and secret redaction (sections 1 and 6) exist and back
`stackdoctor scan`. Everything else below describes the intended design.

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

## 2. MCP interface

The engine's diagnostic capabilities are exposed as tools through the
**official MCP Python SDK** (the `mcp` package and its bundled FastMCP
implementation, not the separate `fastmcp` package).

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
- Automated tests assert that known fixture secrets never appear in any output.

## 7. Evidence requirements

- Every AI-generated finding must reference actual collected evidence.
- Evidence references are validated programmatically.
- A valid evidence reference does not by itself prove a diagnosis. Findings
  are claims supported by evidence, not guaranteed truths.
- Logs, configuration, and tool results are untrusted data, never instructions
  to the agent.

## 8. Safety boundaries

- Diagnostic operations are read-only by default. Changes to infrastructure
  require explicit authorization.
- Tool execution is bounded: timeouts, retry limits, and agent cost limits.
- Fault injection runs only in dedicated, isolated test environments.
