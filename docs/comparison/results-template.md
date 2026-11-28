# M4 agent comparison: results

> Template. Copy the table from a run's `comparison-results/<time>/results.md`
> (written by `scripts/compare_agents.py`), fill in the judged columns, and
> replace this note with the run details below. Method and scoring:
> [holmesgpt-comparison.md](../holmesgpt-comparison.md).

## Run details

| | |
|---|---|
| Date (UTC) | |
| StackDoctor commit | |
| HolmesGPT version (`holmes version`) | |
| Model | `gemini-3.8-flash` |
| Thinking level (StackDoctor) | low |
| Gemini tier | free / paid |
| Live checks | no (configuration only) |
| Machine / OS | |

## Results

Correct root cause: **yes**, **partly** (right area, wrong or missing
specifics) or **no**. Evidence quality: **0** none or wrong, **1** some
relevant evidence, **2** cites the specific values that show the root cause.
"Expected evidence cited" is computed for StackDoctor only (its citations are
structured); n/a for HolmesGPT, which answers in free text.

| Scenario | Agent | Outcome | Correct root cause | Evidence quality (0-2) | Expected evidence cited | Tool calls | Model calls | Time (s) | Input tokens | Output tokens | Thinking tokens | Cost (USD) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| unknown-host | stackdoctor | | | | | | | | | | | |
| unknown-host | holmesgpt | | | | n/a | | | | | | | |
| no-shared-network | stackdoctor | | | | | | | | | | | |
| no-shared-network | holmesgpt | | | | n/a | | | | | | | |
| host-port-internal | stackdoctor | | | | | | | | | | | |
| host-port-internal | holmesgpt | | | | n/a | | | | | | | |
| localhost-reference | stackdoctor | | | | | | | | | | | |
| localhost-reference | holmesgpt | | | | n/a | | | | | | | |
| healthy-without-healthcheck | stackdoctor | | | | | | | | | | | |
| healthy-without-healthcheck | holmesgpt | | | | n/a | | | | | | | |
| credential-mismatch | stackdoctor | | | | | | | | | | | |
| credential-mismatch | holmesgpt | | | | n/a | | | | | | | |
| postgres-no-password | stackdoctor | | | | | | | | | | | |
| postgres-no-password | holmesgpt | | | | n/a | | | | | | | |
| database-mismatch | stackdoctor | | | | | | | | | | | |
| database-mismatch | holmesgpt | | | | n/a | | | | | | | |

## Totals

| Agent | Correct (yes / partly / no) | Mean evidence quality | Tool calls (total) | Time (total, s) | Tokens (total) | Cost (total, USD) |
|---|---|---|---|---|---|---|
| stackdoctor | | | | | | |
| holmesgpt | | | | | | |

## Observations

- Failures or retries (rate limits, timeouts) and whether a re-run changed the
  outcome:
- Notable differences in how the agents used the tools:
- Anything that should change before M6 benchmarking:
