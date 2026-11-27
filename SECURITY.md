# Security Policy

## Project status

StackDoctor is under active development and has no stable release yet. There
are no supported release lines or established response timelines. Reports are
handled on a best-effort basis by the maintainer.

## Reporting a vulnerability

Please **do not** open a public issue for security problems.

Report vulnerabilities privately through GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability):
open the repository's **Security** tab and choose **Report a vulnerability**.

> This option is available only when private vulnerability reporting is
> enabled in the repository settings. If you cannot find it, open a public
> issue that asks for a private contact channel *without* including any
> vulnerability details.

Helpful details include the affected version or commit, reproduction steps,
and the potential impact.

## Never share sensitive data publicly

Do not include credentials, passwords, tokens, API keys, private keys,
connection strings, unredacted environment variables, or diagnostic output from
real systems in issues, pull requests, discussions, or logs. Replace such
values with obvious placeholders before sharing anything.

## Intended security model

These are design goals that the implementation is being built toward:

- **Read-only by default.** Diagnostic operations inspect; they do not modify
  infrastructure. Any action that changes a system requires explicit user
  authorization.
- **Redaction in the core engine.** Secrets are redacted before information
  reaches the CLI, MCP interface, logs, reports, or an AI provider. This
  includes resolved environment variables from `docker compose config` and
  passwords embedded in connection URLs.
- **No raw secrets to LLMs.** Credentials and sensitive environment values are
  never sent to an AI provider.
- **Untrusted input.** Logs, configuration contents, and tool results are
  treated as data, never as instructions.
- **Live checks are opt-in.** `validate --live` only reads: allowlisted
  container state (the container environment is never requested), host
  connections to published ports, and normalized PostgreSQL log events (never
  raw lines). `--probe` additionally runs short-lived, hardened probe
  containers, sends no credentials, and never probes external hosts. See
  [`docs/live-checks.md`](docs/live-checks.md).
- **Isolated fault injection.** Fault injection only runs in dedicated,
  isolated test environments.
