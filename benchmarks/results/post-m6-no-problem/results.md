# Benchmark results

Finished runs: 10 of 10 planned.
Run between 2026-12-06 and 2026-12-06 (UTC).
Prompt version: `d613ec3cf413cd39`.
StackDoctor commits: `605d4d8`.

**Dropped:** `gemini:gemini-3.8-flash`, too often unavailable on the free tier to benchmark. None of its runs were saved.

**Dropped:** `groq:qwen/qwen3.8-27b`, rejected by Groq's free-tier limit of 1,000 output tokens per minute, which it applies to each request's expected output. None of its runs were saved.

## Totals

| Agent and model | Runs per scenario | Right verdict | Bugs found | Right root cause | False alarms | Citations on the key | Unsupported claims | Provider failures | Median time | Median tokens | Median cost |
|---|---|---|---|---|---|---|---|---|---|---|---|
| stackdoctor: gemini:gemini-3.5-flash-lite | 1 | 4/5 (80%) | - | - | 1/5 (20%) | 0/2 (0%) | 0 | 0 | 2.3 s | 5,739 | $0.0018 |
| stackdoctor: groq:openai/gpt-oss-120b | 1 | 1/5 (20%) | - | - | 0/5 (0%) | - | 0 | 0 | 1.6 s | 2,994 | $0.0006 |

## By group

Bugs found for groups with faults, correct verdicts for healthy groups. The rules-only column is what `validate` alone gets.

| Group | stackdoctor: gemini:gemini-3.5-flash-lite | stackdoctor: groq:openai/gpt-oss-120b |
|---|---|---|
| Healthy project | 1/1 | 0/1 |
| Healthy decoys | 3/4 | 1/4 |

## By scenario

| Scenario | Group | stackdoctor: gemini:gemini-3.5-flash-lite | stackdoctor: groq:openai/gpt-oss-120b |
|---|---|---|---|
| `basic` | healthy | 1/1 | 0/1 |
| `published-port-remapped` | decoy | 1/1 | 0/1 |
| `reused-secret-different-names` | decoy | 1/1 | 1/1 |
| `self-localhost` | decoy | 0/1 | 0/1 |
| `split-networks-with-proxy` | decoy | 1/1 | 0/1 |

## Stop reasons

| Agent and model | Stop reasons |
|---|---|
| stackdoctor: gemini:gemini-3.5-flash-lite | submitted 5 |
| stackdoctor: groq:openai/gpt-oss-120b | invalid_output 4, submitted 1 |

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
