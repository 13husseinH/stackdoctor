# Changelog

All notable changes to StackDoctor. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Pull request numbers refer to
this repository.

## [Unreleased]

## [1.0.1] - 2026-12-06

StackDoctor is now on PyPI, as `stackdoctor-cli`. It works as in 1.0.0.

### Changed

- The distribution is renamed from `stackdoctor` to `stackdoctor-cli`, its
  name on PyPI: the `stackdoctor` package there is an unrelated project. The
  import package, the `stackdoctor` command, `python -m stackdoctor` and the
  extras (`gemini`, `openai`, `anthropic`) keep their names. Install with
  `uv tool install stackdoctor-cli` (#59).
- `diagnose` install hints and help name `stackdoctor-cli[<extra>]`.
- The version is read from the `stackdoctor-cli` metadata, so another
  installed package named `stackdoctor` can never be reported as
  StackDoctor's version (#59).

### Added

- The release workflow uploads the release's wheel and sdist to PyPI with
  trusted publishing (no API token), after a reviewer approves the `pypi`
  environment. The files are checked against the release's `SHA256SUMS`
  first (#59).

### Documentation

- The README is rewritten for users, and is also the PyPI project page: its
  links and images are absolute, and a test checks that they point to files
  on `main`. The command reference moved to `docs/usage.md`, and development
  notes to `CONTRIBUTING.md` (#60).

### Upgrading from 1.0.0

1.0.0 was installed from Git under the name `stackdoctor`. If you installed
it as a uv tool, run `uv tool uninstall stackdoctor` before
`uv tool install stackdoctor-cli`; uv refuses to install the second one
while the first still provides the `stackdoctor` command.

## [1.0.0] - 2026-12-06

The first release: StackDoctor's core, milestones M0 to M7.

### Discovery and validation (M1-M3)

- `stackdoctor scan`: Docker Compose discovery through
  `docker compose config --format json`, with secrets redacted inside the
  engine (case-insensitive key detection, passwords removed from connection
  URLs, equality labels instead of values) (#3).
- Dependency mapping: dependencies declared with `depends_on` and inferred
  from connection URLs and `*_HOST` variables (#7).
- `stackdoctor validate`: deterministic rules SD101-SD108 for unknown hosts,
  missing shared networks, host ports used between containers, `localhost`,
  health conditions without a healthcheck, and PostgreSQL credential,
  password and database mismatches, each finding with checked evidence
  (#10, #11, #13).
- `validate --live`: read-only checks of the running project, SD201-SD210,
  including PostgreSQL log diagnostics, and `--probe` for short-lived,
  hardened probe containers on the project's networks (#15, #16).
- A versioned JSON Schema for the `--json` report (#11), fault scenarios
  confirmed at runtime in isolation (#14), and a corpus of 39 real-world
  Compose projects (#12).

### MCP and the AI agent (M1, M4, M5)

- `stackdoctor mcp`: an MCP server (official `mcp` SDK v2) with the same
  read-only tools, for Claude, HolmesGPT and other clients (#5).
- `stackdoctor diagnose`: StackDoctor's own bounded agent loop over those
  tools. Every claim must cite collected evidence, and citations are checked
  in code. Runs are bounded by tool calls, time, tokens, retries and a cost
  cap (#19, #21).
- Providers behind hand-written adapters: Gemini, Groq, Anthropic, Ollama and
  any OpenAI-compatible API, with fallback models and request-size
  compaction (#20, #28-#31, #33).
- Keys are read only from `STACKDOCTOR_GEMINI_API_KEY`,
  `STACKDOCTOR_GROQ_API_KEY`, `ANTHROPIC_API_KEY` or a variable named with
  `--api-key-env`, and are never passed to the MCP server (#43, #51).
- `--max-output-tokens` caps each reply. Groq's "Request too large" is no
  longer retried and moves on to the next fallback model, and provider errors
  no longer name the account's organization (#52).
- No-problem answers are accepted from models that send `null` for optional
  arguments, and the prompt spells out their shape (#53).

### Benchmark (M6)

- A resumable benchmark of StackDoctor's agent, `validate` alone and
  HolmesGPT on 19 scenarios with answer keys and a deterministic scorer
  (#34-#42, #47, #48, #50).
- [M6 results and HolmesGPT comparison](docs/comparison/m6-results.md) (#49),
  and a post-M6 spot check of the no-problem scenarios (#53).

### GitHub Actions (M7)

- `validate --github`: findings as workflow annotations, escaped, with the
  report printed with workflow commands turned off, and a job summary;
  `--json-file` saves the JSON report (#54).
- A [GitHub Action](docs/github-action.md) for deterministic validation,
  with optional live checks, tested by its own self-test workflow (#55).

### Known issues

See [docs/known-issues.md](docs/known-issues.md): false alarms on healthy
projects, and gpt-oss on Groq often failing to submit a no-problem answer,
are left for after v1.0.

[Unreleased]: https://github.com/13husseinH/stackdoctor/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/13husseinH/stackdoctor/releases/tag/v1.0.1
[1.0.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v1.0.0
