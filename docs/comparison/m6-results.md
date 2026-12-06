# M6 benchmark: StackDoctor's agent compared with HolmesGPT

> **All 171 planned runs finished.** Two models were dropped from the plan:
> `gemini-3.8-flash` (too often unavailable on the free tier) and
> `qwen3.8-27b` (see [Dropped: qwen3.8-27b](#dropped-groqqwenqwen38-27b)).
> qwen's 3 saved runs are shown as extras, not counted in the comparison.
> This write-up replaces M4's hand-scored template: the M6 benchmark scores
> every run itself.

The generated report, with every table per scenario, is
[`benchmarks/results/m6/results.md`](../../benchmarks/results/m6/results.md).
How the benchmark works is in [benchmark.md](../benchmark.md), and how
HolmesGPT is set up and kept to the same tools is in
[holmesgpt-comparison.md](../holmesgpt-comparison.md).

## Run details

| | |
|---|---|
| Dates (UTC) | 2026-11-29 to 2026-12-04; qwen extras 2026-12-06 |
| StackDoctor commits | `0f68e02`, `6c3a79a`, `9abf75f`, `a96d00d`, `3066d7f`; qwen extras `f6a7bd5` (one prompt version for all runs: `9d17edadc490dfbb`) |
| HolmesGPT version (`holmes version`) | 0.48.0 |
| Models | `gemini:gemini-3.5-flash-lite`, `groq:openai/gpt-oss-120b`; dropped: `gemini:gemini-3.8-flash`, `groq:qwen/qwen3.8-27b` |
| Runs per scenario | StackDoctor 3 per model; HolmesGPT 1 per model; `validate` alone 1 |
| StackDoctor settings | Defaults: `reasoning_effort` low, 10 tool calls |
| HolmesGPT settings | `--max-steps 10`, every built-in toolset disabled except `core_investigation` |
| Tiers | Free tiers of Gemini and Groq; cost is estimated at the paid price |
| Live checks | No: configuration only, served from captures, no Docker |
| Scenarios | 19: 8 a rule detects, 4 no rule detects, 2 with two faults, 1 healthy, 4 healthy decoys |

## Results

Scoring is automatic. "Right root cause" replaces the template's hand-graded
"correct root cause". "Citations on the key" replaces "evidence quality": it
counts StackDoctor's citations that point at an answer-key path. It is "n/a"
for HolmesGPT, whose free-text answers are scored by their terms.

### Totals

StackDoctor columns have 57 runs (3 per scenario) and HolmesGPT columns 19,
so compare the rates and the per-run medians, not the totals.

| Agent and model | Runs | Right verdict | Bugs found | Right root cause | False alarms | Citations on the key | Unsupported claims |
|---|---|---|---|---|---|---|---|
| `validate` alone | 19 | 13/19 (68%) | 9/16 (56%) | - | 1/5 (20%) | 15/16 (94%) | 0 |
| StackDoctor, gemini-3.5-flash-lite | 57 | 50/57 (88%) | 42/48 (88%) | 41/42 (98%) | 3/15 (20%) | 137/153 (90%) | 0 |
| HolmesGPT, gemini-3.5-flash-lite | 19 | 17/19 (89%) | 13/16 (81%) | 13/14 (93%) | 1/5 (20%) | n/a | n/a |
| StackDoctor, gpt-oss-120b | 57 | 38/57 (67%) | 34/48 (71%) | 32/42 (76%) | 6/15 (40%) | 113/164 (69%) | 3 |
| HolmesGPT, gpt-oss-120b | 19 | 13/19 (68%) | 10/16 (62%) | 10/14 (71%) | 1/5 (20%) | n/a | n/a |

| Agent and model | Tool calls (total / median) | Model calls (median) | Time (total / median) | Tokens (total / median) | Cost, estimated (total / median) |
|---|---|---|---|---|---|
| StackDoctor, gemini-3.5-flash-lite | 110 / 2 | 3 | 551 s / 8.8 s | 313,424 / 5,316 | $0.1692 / $0.0028 |
| HolmesGPT, gemini-3.5-flash-lite | 40 / 2 | 2 | 416 s / 20.4 s | 227,529 / 10,938 | $0.0776 / $0.0038 |
| StackDoctor, gpt-oss-120b | 57 / 1 | 3 | 182 s / 2.8 s | 277,521 / 5,239 | $0.0610 / $0.0011 |
| HolmesGPT, gpt-oss-120b | 19 / 1 | 2 | 663 s / 33.2 s | 191,834 / 10,142 | $0.0322 / $0.0017 |

### By group, same model side by side

Bugs found for groups with faults; right verdicts for the healthy groups.

| Group | `validate` alone | StackDoctor, gemini-lite | HolmesGPT, gemini-lite | StackDoctor, gpt-oss | HolmesGPT, gpt-oss |
|---|---|---|---|---|---|
| Faults a rule detects | 8/8 | 24/24 | 8/8 | 24/24 | 8/8 |
| Faults no rule detects | 0/4 | 11/12 | 3/4 | 5/12 | 1/4 |
| Two faults in one project | 1/4 | 7/12 | 2/4 | 5/12 | 1/4 |
| Healthy project | 1/1 | 2/3 | 1/1 | 0/3 | 1/1 |
| Healthy decoys | 3/4 | 7/12 | 3/4 | 1/12 | 3/4 |

### What the numbers say

- **Finding bugs.** On the same model, StackDoctor's agent finds more bugs
  than HolmesGPT (88% against 81% on gemini-lite, 71% against 62% on
  gpt-oss), most clearly on the faults no rule detects. Both agents find every
  fault a rule detects.
- **Healthy projects and decoys.** Here HolmesGPT does better: it gets the
  verdict right on 4 of 5 no-problem scenarios with either model, while
  StackDoctor gets 9 of 15 with gemini-lite and 1 of 15 with gpt-oss. Most of
  StackDoctor's losses here are rejected answers, not wrong diagnoses (see the
  next section).
- **Speed and size.** A StackDoctor run uses about half the tokens of a
  HolmesGPT run on the same model and finishes faster: a median of 8.8 s
  against 20.4 s on gemini-lite, and 2.8 s against 33.2 s on gpt-oss.
  HolmesGPT's time includes starting its process and the MCP server.
- **The model matters more than the agent.** Both agents do much better on
  gemini-3.5-flash-lite than on gpt-oss-120b.

## Observations

### Why StackDoctor gets a no-problem verdict wrong

| Agent and model | Wrong verdicts | Answer rejected (`invalid_output`) | False alarm | Said "no problem" on a fault |
|---|---|---|---|---|
| StackDoctor, gemini-lite | 7 | 4 (3 on no-problem scenarios) | 3 | 0 |
| StackDoctor, gpt-oss | 19 | 10 (8 on no-problem scenarios) | 6 | 3 |
| HolmesGPT, gemini-lite | 2 | 0 | 1 | 1 |
| HolmesGPT, gpt-oss | 6 | 0 | 1 | 5 |

A rejected answer has no verdict, so it counts as wrong. Two checks reject
them:

- **StackDoctor's own `Diagnosis` model** rejects `no_problem_found` with a
  root cause or findings attached ("status no_problem_found must not have a
  root_cause or findings"): 7 runs. All 3 gemini-lite runs on
  `published-port-remapped` ended this way.
- **Groq's server-side check of tool arguments** rejects `submit_diagnosis`
  calls with `null` for `root_cause` and `suggested_fix` ("expected object,
  but got null"): 7 gpt-oss runs. Nulls in both fields are what a
  no-problem answer would send.

So on the no-problem scenarios, 11 of StackDoctor's 20 wrong verdicts were
rejected answers. Most of them were probably reaching for the right verdict;
a rejected answer cannot be scored, so this is an inference, not a measurement.
HolmesGPT answers in free text and has no such check.

### Other differences

- **`self-localhost` is a false alarm for almost everyone.** `validate`'s
  SD104 flags api's `HEALTH_URL=http://localhost...`, its own health
  endpoint. Every agent and model calls it a problem too, except one of three
  StackDoctor runs on gemini-lite.
- **`published-port-remapped`** (db publishes `5433:5432`, api correctly uses
  `db:5432`): HolmesGPT gets it right with both models; StackDoctor gets 0 of
  6 (4 rejected answers, 2 false alarms on gpt-oss).
- **Tool use.** With gpt-oss, both agents made exactly one tool call per run.
  With gemini-lite, both usually made two.
- **Unsupported claims.** StackDoctor's engine checks every citation; 3
  gpt-oss claims cited something that did not resolve, and none found a bug.
  HolmesGPT's evidence is not checked.

### Failures and retries

- **No provider failures** in any counted run. Provider errors that the
  agent retried within a run: 14 on gemini-lite and 10 on gpt-oss; none
  ended a run. No tool failures.
- **Rate limits.** A run a rate limit stopped is not saved and runs again
  later, so it never appears in the counts. During the last session,
  HolmesGPT on gpt-oss hit a Groq rate limit 3 times (its log does not say
  which limit) and each run finished after the 65 s wait. Earlier sessions'
  logs were not kept.
- **`gemini-3.8-flash` was dropped.** Its 4 saved runs all failed (1 provider
  error, 3 timeouts, 13 provider errors in all); see the report.
- **`qwen3.8-27b` was dropped** after 3 of its 19 runs, on Groq's limit of
  output tokens per minute; see
  [Dropped: qwen3.8-27b](#dropped-groqqwenqwen38-27b).

### What should change after M6

The prompts are frozen for M6, so these belong to a later milestone, which
benchmarks again with a new prompt version:

- Accept a no-problem answer whatever the model puts in the problem fields,
  or send the validation error back once so the model can correct it. Of
  StackDoctor's 114 counted runs, 14 ended as rejected answers.
- Teach SD104 that a service reaching `localhost` on its own exposed port is
  not an integration fault. Both agents can call `validate_compose_project`,
  which reports SD104 here, and all but one of their runs on this scenario
  reported the same false alarm.

## Dropped: `groq:qwen/qwen3.8-27b`

The plan had 19 StackDoctor runs on qwen3.8-27b (1 per scenario; HolmesGPT
was never planned on it). On 2026-12-06, 3 finished; then Groq rejected the
rest on its free-tier limit of **1,000 output tokens per minute (OTPM)** for
this model. This is not the 200,000 tokens-a-day limit that an earlier draft
of this write-up blamed.

Groq checks each request against the OTPM limit using its own estimate of
the request's output, and rejects a request estimated above the limit
outright, with HTTP 429 "Request too large":

| Attempt (2026-12-06, UTC) | Scenario | Limit | Estimated output |
|---|---|---|---|
| 06:38, after 3 runs had finished | `database-mismatch` | 1,000 | 1,006 |
| 06:39, resumed at once, 1st model call | `database-mismatch` | 1,000 | 1,220 |

- **Waiting does not help.** A request estimated above the limit itself is
  rejected however much of the minute's budget is left, and its estimate
  is Groq's, not ours: the second try of the same scenario came out higher.
- **The cause is on StackDoctor's side too.** The OpenAI-compatible adapter
  does not set `max_tokens`, so Groq estimates the output from its own
  defaults. Capping it would change the agent's settings mid-benchmark, and
  a 1,000-token cap could cut a reasoning model's answer short, so the model
  was dropped instead. The fix is left for M7
  ([known issue](../known-issues.md#groq-can-reject-requests-for-their-expected-output)).
- **The finished runs also met the limit,** as 429s that the agent retried
  and got past: 7 provider errors over the 3 runs.

### Extras: the 3 saved qwen runs (n=3, not counted)

These runs are not in any total or comparison above. Three runs on three
different scenarios say nothing about the model's accuracy; they are listed
only so the saved data is accounted for.

| Scenario | Group | Ended | Verdict | Bugs found | Right root cause | Citations on the key | Time | Tokens |
|---|---|---|---|---|---|---|---|---|
| `basic` | Healthy project | `invalid_output` | wrong (no verdict) | - | - | - | 19.9 s | 5,852 |
| `completed-condition-on-server` | Fault no rule detects | submitted | right | 1/1 | yes | 3/7 | 13.8 s | 5,720 |
| `credential-mismatch` | Fault a rule detects | submitted | right | 1/1 | yes | 5/5 | 9.5 s | 5,046 |

- `basic` was rejected for a different reason from the ones above: the
  answer listed three findings with no evidence, which StackDoctor's
  `Diagnosis` model refuses, and the one repair turn did not fix it. On a
  healthy project, that was heading for a false alarm.
- Each run made 2 tool calls and 2 model calls, with no unsupported claims.
  Together they took 43.2 s and 16,618 tokens, an estimated $0.0270 at the
  paid price.
