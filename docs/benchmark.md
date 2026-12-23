# The removed AI diagnosis

Until version 1.1, `stackdoctor diagnose` let an AI model investigate a project and
explain the cause. Version 2.0 removed it. This page keeps its test results and the
reason.

The code, its documentation and the full write-ups are still in the
[`v1.1.0` tag](https://github.com/13husseinH/stackdoctor/tree/v1.1.0):
[providers](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/providers.md),
[benchmark](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/benchmark.md) and
[comparison with HolmesGPT](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/comparison/m6-results.md).

## Why it was removed

StackDoctor now has one job: careful, offline checks for Docker Compose. A small tool
is easier to trust, explain and maintain. `diagnose` usually needed an API key and
sent the redacted configuration to a provider, could answer differently each time, and meant keeping up
with several providers, their models and their prices.

It was not removed because it found nothing: it found faults that no rule covers. If you
want an AI's help, connect your own AI app to the [MCP server](usage.md#mcp-server). It
gets the same redacted results.

## The results

Measured from 2026-11-29 to 2026-12-04 on 19 small test projects made for this
benchmark: 14 with faults (16 faults in all) and 5 without. StackDoctor's agent ran three
times per project and model, the others once.

| | Right verdict | Faults found | False alarms on projects without a fault |
|---|---|---|---|
| `validate` alone, no AI | 13 of 19 | 9 of 16 | 1 of 5 |
| `diagnose`, gemini-3.5-flash-lite | 50 of 57 | 42 of 48 | 3 of 15 |
| HolmesGPT, gemini-3.5-flash-lite | 17 of 19 | 13 of 16 | 1 of 5 |
| `diagnose`, gpt-oss-120b | 38 of 57 | 34 of 48 | 6 of 15 |
| HolmesGPT, gpt-oss-120b | 13 of 19 | 10 of 16 | 1 of 5 |

- On the four projects whose fault no rule detects, `validate` found none.
  `diagnose` found 11 of 12 with the better model and 5 of 12 with the other.
- On projects without a fault, `diagnose` was right in 9 of 15 runs with the better
  model and in 1 of 15 with the other. Some of those answers were rejected for their
  form, not wrong.
- A later check of only those five projects, with changed instructions and one run
  each, gave 4 of 5 and 1 of 5.

**Limits.** The projects were small and written by StackDoctor's author, eight of them
for faults its rules already covered, so the numbers say little about real projects.
HolmesGPT's answers are free text and were scored by matching words, which can count a
wrong answer as right. The instructions changed again in 1.1 and were not measured.

Every recorded run is in
[`benchmarks/results/`](https://github.com/13husseinH/stackdoctor/tree/main/benchmarks/results),
unchanged. How they were scored is on the
[benchmark page of 1.1](https://github.com/13husseinH/stackdoctor/blob/v1.1.0/docs/benchmark.md).
