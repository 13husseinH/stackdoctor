# Changelog

All notable changes to StackDoctor. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Pull request numbers refer to
this repository.

## [Unreleased]

A project that passed with 2.2.0 can now fail, because of the new error SD117.

### Added

- `validate` finds the `.env` files of apps that run outside Docker, also examples, and compares
  their `localhost` addresses with Compose. SD116, a warning: a port that Compose does not publish.
  SD117, an error: another password than the server's, or a warning if the file may be for another
  server. `--app-env` adds a file, and `--no-app-env` (`app-env: false` in the GitHub Action) turns
  the search off.

### Fixed

- `why` names a server that listens only on 127.0.0.1, not the client that it refuses, if the
  server's log says so. If the log doesn't, and the port is one that the server's image or settings
  name, it lists both (#98).
- `why` no longer says that a server was ready too late when it still refuses connections
  afterwards (#98).
- A project can be read when a secret in your shell looks like `secret-1` (#112).

## [2.2.0] - 2026-12-29

A project that passed with 2.1.0 can now fail, because of new errors from SD106, SD113 and SD115.

### Added

- SD113, an error: the `postgres` image from version 18 with a volume at
  `/var/lib/postgresql/data`, where it does not start (#104).
- SD114, a warning: the `mysql` or `mariadb` image without a root password. With an empty volume,
  it does not start (#105).
- SD115: a login that the `mysql`, `mariadb` or `rabbitmq` image does not accept. A different
  password is an error, an unknown user a warning. Logins to customized servers are listed as
  not checked, with the new reason `customized_server` in the JSON report (#108).

### Changed

- `why` names the settings that differ when MySQL, MariaDB or RabbitMQ refuses a login (#108).

### Fixed

- SD106 and SD108 also compare logins in URLs that name a driver, such as
  `postgresql+asyncpg://` (#107).
- `why` names the database, not the app, when a table is missing because the database's setup
  script doesn't exist, and says how to correct it, also for MySQL and MariaDB (#97).
- `why` says that the data is from another version when a database refuses the volume of
  another major version, not that a setting was not accepted (#100).

## [2.1.0] - 2026-12-25

### Added

- Experimental: `stackdoctor why` shows on one screen what probably broke first in a
  running project, with the log line, the setting it is about and the services it
  affects. It needs a running project, is read-only and offline, and the MCP server doesn't
  offer it. It was right in 12 of 15 and then 5 of 7 rebuilt real problems; in the second
  test, plain logs did as well ([results](docs/accuracy.md#what-broke-first)) (#96).

### Changed

- Reading and redacting long logs with many repeated lines is faster (#96).

## [2.0.0] - 2026-12-23

StackDoctor is now one thing: careful, offline checks for Docker Compose, with no AI and
no API key. `diagnose` is gone. `scan`, `validate`, `--live`, the JSON output, the GitHub
Action and the MCP server stay.
[How well it works](docs/accuracy.md) was measured on real problems, misses included, with
1.1.0 and a version just before 2.0.

### Upgrading from 1.x

- **You use `diagnose`:** use `validate`, or connect your own AI app to the
  [MCP server](docs/usage.md#mcp-server). To keep `diagnose`, stay on
  `stackdoctor-cli==1.1.0`; it gets no further updates.
- **You install an extra** (`stackdoctor-cli[gemini]`, `[openai]`, `[anthropic]`): install
  `stackdoctor-cli`. The extras no longer exist, and no API key is
  read any more, such as `STACKDOCTOR_GEMINI_API_KEY`. Delete keys that you made only for this.
- **You fail CI on findings:** a project that passed can now fail.
  - New errors: SD101, SD102, SD103, SD106 and SD112; with `--live` also SD201 and SD211;
    with `--probe` also SD205 to SD207.
  - New warnings, which only fail with `--fail-on warning`: SD104, SD109, SD110 and SD111.
  - Fewer errors: an address from a shared `.env` file may now be listed as couldn't be
    checked, and a stopped container is a warning.
- **You use the GitHub Action:** its inputs and outputs are the same, but it can report
  the new findings above. With `live: true` it also shows the last error line of a stopped
  container in the log, the annotations and the job summary. Recognized secrets are
  hidden, but not every secret is recognized: think of that in a public repository.
- **You read the JSON:** `schema_version` stays 1 and no field was removed. New are the
  rule IDs SD109 to SD112 and SD211; in `unchecked`, the reasons `shared_variable` and
  `custom_dns` and the rule SD102; in `notices`, the kind `remote_docker`; and fields in
  the services of `scan --json` and in the live evidence. Update a copy of the JSON Schema.

### Removed

- `stackdoctor diagnose` and everything that belongs to it: the AI providers, their
  settings, keys and prices, the extras `gemini`, `openai` and `anthropic`, exit codes 5
  and 6, the diagnosis JSON Schema and the benchmark. The command now only says so.
  Use `validate`, or connect your own AI app to the MCP server.
  [Why, and the old results](docs/benchmark.md).

### Added

- `validate` finds four more mistakes: the same host port used twice (SD109),
  quotes that became part of an address, number or boolean (SD110), `$$NAME` in a
  health check that runs without a shell (SD111), and a service in another one's
  network that has `ports` or is called by its own name (SD112).
- `validate --live` shows the last error in the log of a container that stopped,
  with secrets hidden. The MCP server doesn't read it.
- `validate --live` reports a container that never started, with Docker's reason or
  the service it waits for (SD201), and one that lost the network it shares with a
  restarted or replaced container (SD211).
- `validate` reads addresses in more places: connection strings
  (`Host=db;Port=5432;...`), lists of Kafka brokers, and `*_SERVER` and
  `*_BROKER` variables of a database, mail server or broker with a matching login. Others,
  and `*_HOSTNAME`, are listed as couldn't be checked if no service has that name.

### Fixed

- An address in a variable that several services share, for example from one `.env`
  file, is no longer an error for services that may not use it (SD101, SD102 and
  live probes). It is listed as couldn't be checked, with the new reason
  `shared_variable`.
- `validate` and `--live` no longer report these as problems: an unknown host of a
  service with a private `dns` server or a `dns_search` domain (couldn't be checked, with
  the new reason `custom_dns`), published ports of a Docker on another machine (a note), and a host name
  whose lookup took too long (a note).
- A container that was stopped, for example with `docker compose stop`, is now a warning
  instead of an error (SD201, exit codes 130, 137 and 143), so on
  its own it no longer makes `validate --live` exit with 1. It stays an error after an `on-failure` policy gave up.
- A very long value of a variable no longer slows `validate` down.

### Security

- A password with spaces or quotes in a connection string (`Password=two words;`) is now
  hidden completely.
- MySQL logins for Go without a protocol, `user:password@(db:3306)`, are now
  redacted.

## [1.1.0] - 2026-12-22

`validate` no longer fails working projects because of a connection it cannot
judge. It now says that it couldn't check it, why, and what to do.

### Security

- `diagnose` no longer runs Python files from the project it checks. Before, a
  `stackdoctor` folder or a file such as `secrets.py` in the current directory
  was imported by the server that `diagnose` starts, with the user's
  environment. `validate`, `scan` and `mcp` were not affected.
- The GitHub Action no longer imports a `json.py` from the checked repository.
- Passwords containing an unescaped `/`, `?`, `#` or space in a connection URL
  are now redacted. Before, such a password was shown in full in every output,
  including what `diagnose` sends to an AI provider. If it is unclear where the
  login ends, everything after `://` is hidden, and the URL is listed as a
  connection that couldn't be checked.
- A common word as a secret in the caller's environment, such as
  `POSTGRES_PASSWORD=postgres`, no longer stops other secrets from being
  recognized. Before, a password that Compose quoted in an error could be shown.
- Tokens with an unescaped `/` in a URL (`https://TOKEN/REST@host`), MySQL
  logins such as `user:password@tcp(db:3306)`, Oracle JDBC logins, and
  passwords with a line break or `://` in them are now redacted.
- Redacting a long crafted value no longer takes minutes.
- Secrets in inline options such as `--password=...` are now also redacted after
  a `,`, `;`, `&`, quote or escaped space in them, in `--password VALUE`, and in
  escaped JSON. Some unusual shapes [remain](docs/known-issues.md).
- More secrets are recognized: the token after `Bearer` or `Basic`, tokens with a
  known form (GitHub, AWS, Slack and others), JSON Web Tokens, private keys,
  webhook URLs, and variables named like `COOKIE`, `JWT`, `SALT`, `WEBHOOK`,
  `CREDS`, `KEYS`, `PW`, `PAT`, `PIN`, `OTP`, `SAS` or `SEED`.
- Compose errors no longer show the value they are about, for example from a
  `.env` file with a missing quote.
- An image or network name can no longer add options to the probe's
  `docker run` command, or connect a probe to the host's network.
- `inspect_compose_runtime` is no longer marked as read-only if the MCP server
  was started with `--allow-probes`.
- A value with a line break can no longer print a line that looks like a finding.
  It is shown as `\n`.
- With `--github`, a Compose error can no longer contain workflow commands.
- The GitHub Action no longer downloads an unpinned build tool.
- A hint no longer suggests plain `docker inspect`, which prints all secrets.
- A project can no longer show secrets from the caller's environment by
  inserting them into an ordinary setting (`FOO: ${MY_API_TOKEN}`). This matters
  most for `stackdoctor mcp`.

### Added

- `validate` lists connections it couldn't check, each with a reason, a hint
  and its evidence, and gives their number. They never affect the exit code,
  even with `--fail-on warning`. A clean result with such connections reads
  "No problems found in what could be checked."
- `validate` says how many services and connections it checked, and notes what it
  did not check: services behind inactive profiles, and Compose `jobs` and
  `pre_start` steps. It also names variables that are not set, as Compose does.
  Notes never affect the exit code.
- `validate --live` warns if a running service connects to one that is not running
  (SD201), and notes other services that are not running, copies of a service
  that were not checked, logs it could not read, and why a probe could not run.
  The GitHub Action shows what the live checks did in the job summary, and a
  warning if nothing was running.
- The JSON report has new fields: `unchecked`, `unchecked_count`, `checked` and
  `notices`. Existing fields and exit codes keep their meaning, and `schema_version` stays
  1. `scan --json` has new fields too: `extra_hosts` and `external_links` for
  each service (names only), `inactive_services` and `profile_lookup`.
- The GitHub Action has an `unchecked` output, one notice with the number, and
  a table in the job summary.
- When a host matches nothing, `scan`, `validate` and the MCP tools ask Compose
  about services behind inactive profiles. This takes one or two more read-only
  `docker compose config` commands (one, to list the profiles, always runs).
- An unknown-host error (SD101) with no similar name now names the service that
  is probably meant, or the services there are, and suggests `extra_hosts`, for a
  device outside the project.
- `diagnose` always shows what StackDoctor's own rules found, and what they
  couldn't check, next to the AI's answer (`checks` in the JSON), also when the
  run stops early.
- `diagnose` says what it sends to whom and the run's limits before it starts, and
  prints each step, on stderr.
- `-h` for help.
- Setup for Claude Code and VS Code in the MCP guide.
- Tested on macOS and Python 3.14.
- Prices for `claude-sonnet-5-6` and `claude-opus-5-6`.

### Changed

- The default Gemini model of `diagnose` is `gemini-3.5-flash-lite`, the one the
  benchmark measured. `gemini-3.8-flash` was often unavailable on the free tier;
  choose it with `--model`.
- `diagnose` calls its result "the AI's most likely cause; check the citations"
  instead of "supported by the cited evidence".

What `validate` reports now, compared with 1.0.1:

| Case | Before | Now |
|---|---|---|
| Unknown host, service on an external network | error | couldn't check |
| Host is a service behind an inactive profile | error | couldn't check |
| Unknown host, service with `network_mode` other than `none`, such as `host` or `container:` | error | couldn't check |
| Unknown host in a bare `*_HOST`, `*_ADDR` or `*_ADDRESS` with no user or password setting | error | couldn't check |
| Unknown host in a URL of an unrecognized type | error | couldn't check |
| Unknown host in a project whose profiles exist but cannot be read | error | couldn't check |
| `localhost` in an `http`, `https`, `ws` or `wss` URL | warning | couldn't check |
| `localhost` in a bare `*_HOST`, `*_ADDR` or `*_ADDRESS` with no user or password setting | warning | couldn't check |
| `localhost` in a URL of an unrecognized type | warning | couldn't check |
| Another user or database than PostgreSQL creates, if it has init scripts | warning | couldn't check |
| The same, or another password, if it is not the official image or has its own command | warning or error | couldn't check |
| Another password than PostgreSQL has, if the client's user is unknown | error | warning |
| Host listed in `extra_hosts` or `external_links`, also of the service whose network is used (`network_mode: service:`) | error | not reported |
| Default container name of a service, such as `shop-db-1` | error | not reported |
| Bucket or path in an `s3`-style or `file` URL | error or warning | not reported |
| With `--probe`: SD205 for any case above, except a clear connection on an external network, which is still probed | error | couldn't check, or not reported |

### Fixed

- A crash no longer exits with 1, which means "problems found", or prints a
  traceback. An internal error exits with 70, a Docker command that cannot be
  started with 3, and a `--json-file` that cannot be written with 2, after the
  report was printed. Time limits are at most 3600 seconds.
- Long Compose errors keep their end, where the cause is, and repeated warnings
  are left out.
- Clear messages for a file given as the directory, `-f` relative to the wrong
  directory, and a missing or too old Compose plugin.
- The GitHub Action explains every failure in an annotation, and the job summary
  has the hints. It no longer uses the job's `UV_PYTHON` and
  `UV_PROJECT_ENVIRONMENT`.
- `diagnose` no longer reports "no problem" if nothing was checked, or without
  saying that StackDoctor's own rules found one.
- `diagnose` no longer accepts a finding about a service that does not exist.
- The price of `openai/gpt-oss-120b` on Groq was out of date, so a run could cost
  up to 2.2 times its cost cap.
- On Groq, `diagnose` leaves out a result that is too large instead of stopping,
  if the model has another one. If it must stop, it names the options.
- Ollama models are found without their `:latest` tag.
- If a run of `diagnose` takes too long, the provider's last error is shown.
- A database user with a name like `authentik` or `supabase_auth_admin` is no
  longer reported as an unknown host, and a host named like `auth` keeps its
  port, so SD103 can check it.
- `FEATURE_HOST=true`, `none`, numbers and similar values are no longer listed as
  hosts.
- Two alternative services with the same `container_name` no longer keep
  StackDoctor from reading the services behind profiles.
- A user name is no longer taken as the host when a URL has no host. With a login
  and a port, the connection is listed as one that couldn't be checked.
- A URL of an unknown type, such as `discord://TOKEN@123` or `docker://node:16`,
  is no longer reported as an unknown host.
- A name in the service's `extra_hosts` is no longer reported as unreachable when
  a service has the same name.
- A container's `hostname` is known as a name of its service.
- If services on different networks share an alias, the one the caller can reach
  is used.
- A service that names its own published port, or `localhost` on its own port, is
  no longer reported. Neither are `*_ROOT_HOST` and advertised addresses.
- A password, user or database that is encoded in a URL, as `%40` for `@`, is
  compared with the plain value (SD106, SD108).
- The PostgreSQL rules no longer warn about the built-in databases, a user or
  database given in a file, a client that uses the `postgres` image, or a port
  set in the command. With several URLs in one variable, each is compared with its
  own user and database.
- The hint for services without a shared network (SD102) fits their
  `network_mode`. Before, it suggested a change that Compose refuses.
- Names are no longer called similar because of a shared prefix or two common
  letters (`mail` and `main`). Upper and lower case no longer matter, and the hint
  says if the service is behind an inactive profile.
- `validate --live` no longer crashes when Docker publishes a port for both IPv4
  and IPv6, which is the default.
- PostgreSQL errors in the log (SD208 to SD210) only fail the run if they are
  recent and about a name that a service uses. Old ones, and those that a health
  check or another program causes, are warnings. Text in a logged SQL statement no
  longer counts, and names that do not look like one are hidden.
- `--probe` no longer makes PostgreSQL log an error that the next run reports.
- A service that is still starting is no longer an error (SD206, SD207).
- `--probe` no longer tests UDP ports with TCP, and it checks a `links` alias by
  the service's own name.
- If Docker does not answer, `validate --live` still prints the configuration
  report, and exits with 4.
- `--live-timeout` now limits each command too, and Ctrl-C removes a running probe.
- Every host in a URL such as `mongodb://a,b` is checked, and so are URLs in
  quotes, lists and brackets.
- Compose errors show the project's path again instead of `[REDACTED]`.

### Known limits

- With a remote Docker host, the published-port checks connect to your own
  machine.
- "No problems found" covers only the settings StackDoctor reads: connection
  URLs and `*_HOST`, `*_ADDR` or `*_ADDRESS` variables. A wrong host in
  `PGHOST` or in a command is not seen.
- A tool that checks the JSON strictly against an old copy of the
  [JSON Schema](docs/schema/validation-report.schema.json) rejects the new
  fields. Update the copy.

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
- [M6 results and HolmesGPT comparison](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/comparison/m6-results.md) (#49),
  and a post-M6 spot check of the no-problem scenarios (#53).

### GitHub Actions (M7)

- `validate --github`: findings as workflow annotations, escaped, with the
  report printed with workflow commands turned off, and a job summary;
  `--json-file` saves the JSON report (#54).
- A [GitHub Action](docs/github-action.md) for deterministic validation,
  with optional live checks, tested by its own self-test workflow (#55).

### Known issues

See the [known issues of 1.1](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/known-issues.md): false alarms on healthy
projects, and gpt-oss on Groq often failing to submit a no-problem answer,
are left for after v1.0.

[Unreleased]: https://github.com/13husseinH/stackdoctor/compare/v2.2.0...HEAD
[2.2.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v2.2.0
[2.1.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v2.1.0
[2.0.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v2.0.0
[1.1.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v1.1.0
[1.0.1]: https://github.com/13husseinH/stackdoctor/releases/tag/v1.0.1
[1.0.0]: https://github.com/13husseinH/stackdoctor/releases/tag/v1.0.0
