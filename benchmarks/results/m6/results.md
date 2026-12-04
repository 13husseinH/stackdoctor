# Benchmark results

Finished runs: 171 of 190 planned.
Run between 2026-11-29 and 2026-12-04 (UTC).
Prompt version: `9d17edadc490dfbb`.
StackDoctor commits: `0f68e02`, `3066d7f`, `6c3a79a`, `9abf75f`, `a96d00d`.
Saved runs no longer in the plan, not counted: 4.

**Fewer runs.** Most columns ran 3 times per scenario; these ran fewer, to fit the free tiers' daily quotas (Groq, for one, allows 200,000 tokens a day per model): stackdoctor on `groq:qwen/qwen3.8-27b` (1), holmesgpt on `gemini:gemini-3.5-flash-lite` (1), holmesgpt on `groq:openai/gpt-oss-120b` (1). Their counts are out of fewer runs, so they say less about how consistent each one is.

**Not run**, for the same reason: holmesgpt on `groq:qwen/qwen3.8-27b`.

**Dropped:** `gemini:gemini-3.8-flash`, too often unavailable on the free tier to benchmark. Its 4 saved runs, not counted: 0 finished, 4 failed (provider_error 1, timeout 3), with 13 provider errors in all. Runs a rate limit or quota stopped are not saved, so they are not in these counts.

**Pending** (note added by hand; regenerating the report removes it): the 19
stackdoctor runs on `groq:qwen/qwen3.8-27b`. Groq's free tier allows 200,000
tokens a day (TPD) per model, refilled continuously at 2.3148 tokens a second.
On 2026-12-04 every attempt failed with HTTP 429 on that limit: 198,869 used
when a call requested 5,085, 198,589 used for 1,636, and 197,158 used for
3,138. No request was too large for the model. A qwen run needs about 10,000
tokens, so the 19 runs need about 190,000, 95% of a day's quota. Details:
[docs/comparison/m6-results.md](../../../docs/comparison/m6-results.md#pending-groqqwenqwen38-27b).

## Totals

| Agent and model | Runs per scenario | Right verdict | Bugs found | Right root cause | False alarms | Citations on the key | Unsupported claims | Provider failures | Median time | Median tokens | Median cost |
|---|---|---|---|---|---|---|---|---|---|---|---|
| validate (rules only) | 1 | 13/19 (68%) | 9/16 (56%) | - | 1/5 (20%) | 15/16 (94%) | 0 | 0 | 0.0 s | 0 | $0.0000 |
| stackdoctor: gemini:gemini-3.5-flash-lite | 3 | 50/57 (88%) | 42/48 (88%) | 41/42 (98%) | 3/15 (20%) | 137/153 (90%) | 0 | 0 | 8.8 s | 5,316 | $0.0028 |
| stackdoctor: groq:openai/gpt-oss-120b | 3 | 38/57 (67%) | 34/48 (71%) | 32/42 (76%) | 6/15 (40%) | 113/164 (69%) | 3 | 0 | 2.8 s | 5,239 | $0.0011 |
| stackdoctor: groq:qwen/qwen3.8-27b (1 run per scenario, not 3) | 1 | - | - | - | - | n/a | 0 | 0 | - | - | - |
| holmesgpt: gemini:gemini-3.5-flash-lite (1 run per scenario, not 3) | 1 | 17/19 (89%) | 13/16 (81%) | 13/14 (93%) | 1/5 (20%) | n/a | n/a | 0 | 20.4 s | 10,938 | $0.0038 |
| holmesgpt: groq:openai/gpt-oss-120b (1 run per scenario, not 3) | 1 | 13/19 (68%) | 10/16 (62%) | 10/14 (71%) | 1/5 (20%) | n/a | n/a | 0 | 33.2 s | 10,142 | $0.0017 |

## By group

Bugs found for groups with faults, correct verdicts for healthy groups. The rules-only column is what `validate` alone gets.

| Group | validate (rules only) | stackdoctor: gemini:gemini-3.5-flash-lite | stackdoctor: groq:openai/gpt-oss-120b | stackdoctor: groq:qwen/qwen3.8-27b (1 run per scenario, not 3) | holmesgpt: gemini:gemini-3.5-flash-lite (1 run per scenario, not 3) | holmesgpt: groq:openai/gpt-oss-120b (1 run per scenario, not 3) |
|---|---|---|---|---|---|---|
| Faults a rule detects | 8/8 | 24/24 | 24/24 | - | 8/8 | 8/8 |
| Healthy project | 1/1 | 2/3 | 0/3 | - | 1/1 | 1/1 |
| Healthy decoys | 3/4 | 7/12 | 1/12 | - | 3/4 | 3/4 |
| Faults no rule detects | 0/4 | 11/12 | 5/12 | - | 3/4 | 1/4 |
| Two faults in one project | 1/4 | 7/12 | 5/12 | - | 2/4 | 1/4 |

## By scenario

| Scenario | Group | validate (rules only) | stackdoctor: gemini:gemini-3.5-flash-lite | stackdoctor: groq:openai/gpt-oss-120b | stackdoctor: groq:qwen/qwen3.8-27b (1 run per scenario, not 3) | holmesgpt: gemini:gemini-3.5-flash-lite (1 run per scenario, not 3) | holmesgpt: groq:openai/gpt-oss-120b (1 run per scenario, not 3) |
|---|---|---|---|---|---|---|---|
| `basic` | healthy | 1/1 | 2/3 | 0/3 | - | 1/1 | 1/1 |
| `completed-condition-on-server` | no_rule | 0/1 | 3/3 | 0/3 | - | 1/1 | 0/1 |
| `credential-mismatch` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `database-mismatch` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `healthy-without-healthcheck` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `host-port-internal` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `localhost-reference` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `no-shared-network` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `postgres-no-password` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `published-port-remapped` | decoy | 1/1 | 0/3 | 0/3 | - | 1/1 | 1/1 |
| `reused-secret-different-names` | decoy | 1/1 | 3/3 | 0/3 | - | 1/1 | 1/1 |
| `rule-plus-reasoning` | two_bugs | 1/2 | 4/6 | 3/6 | - | 1/2 | 1/2 |
| `self-localhost` | decoy | 0/1 | 1/3 | 0/3 | - | 0/1 | 0/1 |
| `shared-secret-mismatch` | no_rule | 0/1 | 2/3 | 0/3 | - | 0/1 | 0/1 |
| `split-networks-with-proxy` | decoy | 1/1 | 3/3 | 1/3 | - | 1/1 | 1/1 |
| `two-reasoning-bugs` | two_bugs | 0/2 | 3/6 | 2/6 | - | 1/2 | 0/2 |
| `unknown-host` | rule | 1/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `wrong-backing-service` | no_rule | 0/1 | 3/3 | 3/3 | - | 1/1 | 1/1 |
| `wrong-service-port` | no_rule | 0/1 | 3/3 | 2/3 | - | 1/1 | 0/1 |

## Stop reasons

| Agent and model | Stop reasons |
|---|---|
| validate (rules only) | completed 19 |
| stackdoctor: gemini:gemini-3.5-flash-lite | invalid_output 4, submitted 53 |
| stackdoctor: groq:openai/gpt-oss-120b | invalid_output 10, submitted 47 |
| stackdoctor: groq:qwen/qwen3.8-27b (1 run per scenario, not 3) | - |
| holmesgpt: gemini:gemini-3.5-flash-lite (1 run per scenario, not 3) | answered 19 |
| holmesgpt: groq:openai/gpt-oss-120b (1 run per scenario, not 3) | answered 19 |

## How to read this

- **Right verdict:** problem found when there is one, none when there is
  none. A run that stopped without an answer has no verdict.
- **Bugs found:** a supported claim cites one of the bug's config paths and
  names no service outside it. Two-fault scenarios count each fault.
- **Right root cause:** the root cause is one of the bugs (the rules-only
  baseline has no root cause).
- **False alarms:** problems reported on a healthy project or a decoy.
- **Citations on the key:** citations that point at an answer path; citing
  more context is not penalized.
- **Provider failures** (provider or server errors) are left out of every
  accuracy count. Runs a rate limit or quota stopped are not saved; they run
  again when the benchmark resumes.
- **Cost** is estimated at the paid price, even for free-tier runs.

Scoring is described in [docs/benchmark.md](../../../docs/benchmark.md).
