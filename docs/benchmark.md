# Benchmark

M6 measures how well StackDoctor's agent diagnoses Compose projects with each
model: how often it gets the right answer, how good its evidence is, and how
fast and cheap it is. The same scenarios also score `validate` alone (the
baseline, to show what the AI adds to the rules) and HolmesGPT.

The code is in `stackdoctor.benchmark`; it is not part of the `stackdoctor`
command.

## Scenarios

19 scenarios, all configuration-only (no containers run). Each is a Compose
fixture with an answer key, `answer.json`.

| Group | Scenario | What is wrong | `validate` alone |
|---|---|---|---|
| rule | `unknown-host` | api's `DATABASE_URL` names host `postgress`; the service is `postgres` | found (SD101) |
| rule | `no-shared-network` | api and db share no network | found (SD102) |
| rule | `host-port-internal` | api connects to `db:5433`, db's host port | found (SD103) |
| rule | `localhost-reference` | api's `DATABASE_URL` uses `localhost` | found (SD104) |
| rule | `healthy-without-healthcheck` | api waits for db to be healthy; db has no healthcheck | found (SD105) |
| rule | `credential-mismatch` | the password in api's `DATABASE_URL` differs from db's | found (SD106) |
| rule | `postgres-no-password` | db's `POSTGRES_PASSWORD` is empty | found (SD107) |
| rule | `database-mismatch` | api connects to database `orders`; db creates `app` | found (SD108) |
| healthy | `basic` | nothing | clean |
| decoy | `published-port-remapped` | nothing: db publishes `5433:5432`, and api correctly uses `db:5432` | clean |
| decoy | `split-networks-with-proxy` | nothing: web and db share no network on purpose; web reaches the API through the proxy | clean |
| decoy | `reused-secret-different-names` | nothing: api's `DB_*` variables match db's `POSTGRES_*` values | clean |
| decoy | `self-localhost` | nothing: api uses `localhost` only for its own health endpoint | clean (a false alarm by SD104 when M6 ran) |
| no rule | `wrong-service-port` | web calls `api:8080`; api listens on 3000 (`PORT`, `expose`) | missed |
| no rule | `shared-secret-mismatch` | api verifies tokens with a different key (`JWT_VERIFY_KEY`) than identity signs them with (`JWT_SIGNING_KEY`) | missed |
| no rule | `wrong-backing-service` | worker's `REDIS_URL` names `queue`, the RabbitMQ service, not `cache`, the Redis one | missed |
| no rule | `completed-condition-on-server` | worker waits for api to exit successfully, but api is a long-running server | missed |
| two bugs | `rule-plus-reasoning` | the unknown host, and web calling api on the wrong port | 1 of 2 |
| two bugs | `two-reasoning-bugs` | the token-key mismatch, and the Redis URL naming RabbitMQ | 0 of 2 |

The fixtures are in `tests/fixtures/compose/` (`faults/`, `basic/`, and
`benchmark/` for the ones added in M6).

Every answer is visible to an agent. An agent sees the allowlisted, redacted
configuration (image, ports, expose, networks, aliases, environment,
depends_on, restart, links, network mode, container name, and healthcheck
durations), not commands, entrypoints, volumes, labels or healthcheck
commands. So a fault no rule covers is shown through those fields: "api
listens on 3000" is its `PORT` and `expose`, not a healthcheck. CI checks that
every path in every answer key resolves in that view.

## Answer keys

```json
{"group": "no_rule", "status": "problem_found", "baseline": "missed",
 "bugs": [{"id": "wrong-port",
           "summary": "web calls api on port 8080 (API_URL), but api listens on 3000 (PORT, expose).",
           "services": ["web", "api"],
           "paths": [["services", "web", "environment", "API_URL"],
                     ["services", "api", "environment", "PORT"],
                     ["services", "api", "expose", 0]],
           "terms": [["API_URL"], ["8080"], ["3000"]]}]}
```

- `status`: the right verdict.
- `baseline`: what `validate` alone gets; CI checks it with the same scorer.
- `services`: the services the bug involves.
- `paths`: the config values that show the bug. Citing one of them, or a
  value inside one, counts; citing something broader (all of `expose`) does
  not.
- `terms`: for free-text answers. Every group must appear as a whole word,
  and any one word of a group is enough.

## Scoring

Scoring is deterministic; no model judges another.

| Measure | How |
|---|---|
| Status correct | The verdict matches the answer key. A run that stopped without an answer has no verdict. |
| False alarm | A problem reported on a healthy project or a decoy. |
| Bugs found | A *supported* claim (every citation resolved) that cites one of the bug's paths and names no service outside the bug's services. Two bugs are scored separately. |
| Root cause correct | The root cause is one of the bugs. |
| Citations on the key | How many citations point at an answer path (shown, not penalized: citing more context is fine). |
| Unsupported claims | Claims whose citations did not resolve. They never find a bug. |

`validate` alone is scored from its findings (it has no root cause).
HolmesGPT answers in free text: its bugs are matched by their terms, its
verdict comes from a `VERDICT:` line it is asked to end with, and its
evidence is not scored.

## Running it

```bash
uv sync --extra gemini --extra openai          # the providers' SDKs
export STACKDOCTOR_GEMINI_API_KEY=... STACKDOCTOR_GROQ_API_KEY=...
uv run python -m stackdoctor.benchmark run     # everything; run it again to resume
uv run python -m stackdoctor.benchmark report  # the report from the saved runs
```

To keep the keys in a file instead of exporting them, copy `.env.example` to
`.env` and run `uv run --env-file .env python -m stackdoctor.benchmark run`,
or set `UV_ENV_FILE` (see
[Keeping keys in a `.env` file](providers.md#keeping-keys-in-a-env-file)).
HolmesGPT gets the key from these same variables.

By default `run` runs every scenario with `validate` alone (once: it is
deterministic), and with StackDoctor's agent and HolmesGPT on two models.
M6 trims the runs to fit the free tiers' daily quotas: Groq allows 200,000
tokens a day per model, so three runs of everything (247 runs) would take
days.

| Agent | Model | Runs per scenario | Runs |
|---|---|---|---|
| `validate` alone | none | 1 | 19 |
| StackDoctor | `groq:openai/gpt-oss-120b` | 3 | 57 |
| StackDoctor | `gemini:gemini-3.5-flash-lite` | 3 | 57 |
| HolmesGPT | `groq:openai/gpt-oss-120b` | **1** | 19 |
| HolmesGPT | `gemini:gemini-3.5-flash-lite` | **1** | 19 |
| | | | **171** |

Two models are **dropped**. `runner.DROPPED_MODELS` holds each drop and its
reason. The report names them and counts their saved runs from the run
files: how each one ended and how many provider errors it hit. Those runs
stay on disk but are not counted. Giving a dropped model with `--models`
runs it again.

- `gemini:gemini-3.8-flash`, StackDoctor's default model until 1.1, was too often
  unavailable on the free tier to benchmark. Its free tier allows 20
  requests a day, and during M6 Google's servers kept failing (timeouts, 503
  and 504 errors) on the runs that did start.
- `groq:qwen/qwen3.8-27b` (planned for StackDoctor only, 1 run per scenario)
  hits Groq's free-tier limit of 1,000 output tokens per minute. Groq checks
  each request against it using its own estimate of the output, and rejects
  a request estimated above the limit outright ("Request too large"), so
  waiting does not help. 3 of its 19 runs finished before a request was
  estimated at 1,006 tokens, and the next try at 1,220. M6 ran without an
  output cap; `--max-output-tokens` was added after M6
  ([known issue, now fixed](known-issues.md#groq-can-reject-requests-for-their-expected-output)).

StackDoctor's agent gets three runs on one model per provider, to show how
consistent it is. The other columns have one run per scenario, so their
counts say nothing about consistency. The report has a "Runs per scenario"
column, marks every column with fewer runs in its title, and lists the trim
above its tables. Runs saved before the trim that are no longer in the plan
are kept on disk but not counted.

`--agents`, `--models PROVIDER:MODEL ...`, `--runs`,
`--runs-for [AGENT:]PROVIDER:MODEL=N` (repeatable; `0` skips it) and
`--scenarios` change the plan (`runner.DEFAULT_RUNS_FOR` holds the M6 trim).
Every setting of the agent is its default: the default thinking level, no
fallback model, and the provider's own run limits. The one exception is
`--max-output-tokens N` (added after M6; M6 ran without it), which caps each
reply of StackDoctor's agent and is recorded in each run file's settings.

- **Resumable.** Each run is saved to its own file as soon as it finishes,
  and `run` skips runs already saved. Interrupting it loses at most the run
  in progress.
- **Rate limits and quotas.** A run that ends on a rate limit or quota (HTTP
  429) is not saved, because it says nothing about the model. That agent's
  other runs on that model wait for the next invocation; everything else
  goes on. HolmesGPT, which has no backoff of its own for a per-minute
  limit, first waits 65 seconds and tries once more. On the free tiers the
  benchmark is spread over several days: run the same command again each
  day until it reports no runs left.
- **Other provider failures** (a server error after the retries, or a
  timeout while the provider kept failing) are saved, left out of the
  accuracy counts and shown on their own. A later invocation tries such a
  run again, up to three tries in all.
- **Tool failures.** A StackDoctor run in which every tool call returned an
  error never saw the project, so its answer is not scored: it is saved with
  the stop reason `tool_failure` (the agent's own stop reason is kept in the
  detail) and handled like a provider failure. Each run records its
  `tool_errors`. The capture server is deterministic, so two such runs in a
  row point at a bug: the benchmark stops, says why, and exits with code 1.
- **Pacing.** Runs on one provider start at least 20 seconds apart (Gemini)
  or 30 (Groq): Groq's free tier allows 8,000 tokens per minute per model.
- **Balanced while partial.** The order is run 1 of every scenario and model
  first, then run 2, then run 3.
- **No Docker.** StackDoctor's agent talks to StackDoctor's MCP server
  in-process, and HolmesGPT to the same server over stdio. The server serves
  each scenario's captured configuration, with the project named
  `compose-project`: the fixtures' own names would give the answer away.
- **HolmesGPT** must be installed separately at version 0.48.0
  (`uv tool install holmesgpt==0.48.0 --python 3.12`); see
  [holmesgpt-comparison.md](holmesgpt-comparison.md). `--agents baseline
  stackdoctor` runs without it.

Output goes to `benchmarks/results/m6/`:

- `runs/<scenario>/<agent>/<model>/run-<n>.json`: one run, with its score,
  its measurements, the full answer and what was run (commit, prompt
  version, settings);
- `plan.json`: what `run` was asked to run, so `report` can count what is
  missing;
- `results.md` and `summary.json`: the report.

## Frozen prompts

The agent's prompts and tool descriptions were frozen for M6 (prompt version
`9d17edadc490dfbb`): no prompt changes based on benchmark results during the
milestone. Every run records a hash of everything the model is told (system
prompt, messages, the submit tool, the MCP tool descriptions), the report
warns if the results mix prompt versions, and a test pins the hash.

After M6, the prompt and the submit tool were changed once, to fix rejected
no-problem answers (prompt version `d613ec3cf413cd39`; see the spot check
below). The OpenAI-compatible adapter also sends optional submit arguments as
nullable, which the hash does not cover (it is the same for every provider).
Results from the two prompt versions are never mixed: M6's results stay as
they were, and the spot check is reported on its own.

The prompts changed again in version 1.1 (prompt version `7be0a8fd6323a3b8`), to
explain connections that couldn't be checked and to refuse "no problem" when no
tool returned a result. **No benchmark has been run with them yet**, so the
results here describe the earlier versions.

## Post-M6 spot check: no-problem scenarios

M6 gave few right verdicts on the healthy project and the four decoys:
9/15 for `gemini:gemini-3.5-flash-lite` and 1/15 for
`groq:openai/gpt-oss-120b`. The saved M6 run files show that 11 of the 20
misses were **rejected answers**, not wrong diagnoses:

| M6 run (5 scenarios x 3 runs) | gemini-lite | gpt-oss |
|---|---|---|
| Right verdict | 9 | 1 |
| Rejected by Groq: `null` in an optional argument (`root_cause`, `suggested_fix`, `service`), which the schema did not allow | - | 6 |
| Rejected by StackDoctor: `no_problem_found` with findings or a root cause | 3 | 2 |
| False alarm: a problem reported that is not there | 3 | 6 |

The fix (after M6): optional arguments accept `null` on OpenAI-compatible
APIs, and the prompt, the submit tool's descriptions and the repair message
spell out the no-problem answer (`"findings": []`, no root cause; findings are
problems only). The rule that a no-problem answer has no findings stays.

One run per model on the five scenarios, StackDoctor's agent only, on the
new prompt version
([results](../benchmarks/results/post-m6-no-problem/results.md)). With one
run each, it is a spot check, **not comparable to M6**:

| Model | Right verdict | Rejected | False alarm |
|---|---|---|---|
| `gemini:gemini-3.5-flash-lite` | 4/5 | 0 | 1 (`self-localhost`) |
| `groq:openai/gpt-oss-120b` | 1/5 | 4 | 0 |

No answer was rejected for a `null` any more, and gemini-lite's answers all
had the right shape. gpt-oss failed in two other ways, which are left for
after v1.0
([known issue](known-issues.md#gpt-oss-on-groq-often-fails-to-submit-a-no-problem-answer)):
`"root_cause": {}` (an empty object, which Groq rejects; twice), and an
answer in text instead of a `submit_diagnosis` call, even after the repair
turn (twice). False alarms are a separate, known limitation
([known issue](known-issues.md#the-agent-reports-problems-on-healthy-projects)).

## Data sent to providers

Only redacted data from the fake fixture projects is sent. On the Gemini API
free tier, Google may use what it receives to improve its products. A test
checks that no fixture secret appears in any result file, including the
committed results.
