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
| decoy | `self-localhost` | nothing: api uses `localhost` only for its own health endpoint | **false alarm** (SD104) |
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
