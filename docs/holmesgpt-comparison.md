# StackDoctor's agent compared with HolmesGPT

> **Status:** this comparison is planned for M6, as part of benchmarking.
> The tooling is ready: the runner (`scripts/compare_agents.py`), the
> HolmesGPT config example and the results template. No results yet.

M4 adds StackDoctor's own investigation agent (`stackdoctor diagnose`). This
page describes a small, repeatable comparison with
[HolmesGPT](https://github.com/HolmesGPT/holmesgpt), an open-source
investigation agent, on StackDoctor's eight fault scenarios. It is
deliberately light: one run per scenario and agent, scored by hand.
Rigorous benchmarking (repeated runs, variance, more scenarios) is M6.

HolmesGPT is used here as an independent reference agent. It is installed
separately and is not a StackDoctor dependency; no HolmesGPT code is used or
copied. HolmesGPT is Apache-2.0 licensed.

Results go in [`comparison/results-template.md`](comparison/results-template.md).

## What is compared

Both agents get the **same tools, model and data**, so the comparison is
about the agents themselves:

| | StackDoctor (`diagnose`) | HolmesGPT (`holmes ask`) |
|---|---|---|
| Tools | StackDoctor's MCP server: `discover_compose_project`, `validate_compose_project` | The same MCP server over stdio, with `--no-live-tools` |
| Model | `gemini-3.8-flash` through google-genai | `gemini/gemini-3.8-flash` through LiteLLM |
| Tool budget | 10 tool calls | `--max-steps 10` |
| Data | Redacted by StackDoctor's engine | The same redacted tool results |
| Project choice | The loop passes the project; the model never sees paths | The prompt names the scenario directory; the model passes it as `project_dir` |
| Answer | A structured `Diagnosis`, every citation resolved by the engine | Free text |
| Other tools | None | HolmesGPT's built-in toolsets may also load; bash is denied (`--bash-always-deny`) |

Live checks are off for both, so no containers need to run: every fault is
visible in the configuration. A live comparison (running the scenarios in
isolation through `tests/runtime_harness.py`) is a candidate for M6.

### A fairness caveat

`validate_compose_project` runs StackDoctor's deterministic rules, which
already detect every one of these scenarios. A careful agent of either kind
can therefore find each root cause in one tool call. The comparison measures
how reliably and cheaply each agent uses the tools, reads the evidence and
explains it, not whether an LLM can discover these faults unaided. Harder,
live-only scenarios belong in M6.

## Running it

Prerequisites:

- `GEMINI_API_KEY` set (a free-tier key works; see the data note below);
- the Docker CLI with the Compose plugin (only `docker compose config` runs);
- StackDoctor's dev environment (`uv sync`), which includes google-genai;
- for HolmesGPT: the `holmes` CLI on `PATH`, installed separately, for
  example `pipx install holmesgpt` (checked with HolmesGPT 0.48.0, which needs
  Python 3.10 to 3.13).

```bash
uv run python scripts/compare_agents.py                        # both agents, all 8 scenarios
uv run python scripts/compare_agents.py --agents stackdoctor   # without HolmesGPT
uv run python scripts/compare_agents.py --scenarios unknown-host database-mismatch
```

The script runs, per scenario:

```bash
python -m stackdoctor diagnose tests/fixtures/compose/faults/<scenario> --json --model <model>

holmes ask "<prompt>" --config <generated config> --model gemini/<model> \
  --no-interactive --json-output-file <file> --max-steps 10 --bash-always-deny
```

HolmesGPT gets this prompt (the scenario name differs):

> Investigate the Docker Compose project in directory 'unknown-host' with the
> stackdoctor MCP tools (pass project_dir='unknown-host'). Its services may
> start, but an integration between them is broken. Find the root cause, cite
> the evidence (evidence item id and path) that supports it, and suggest a
> fix. Do not change anything.

StackDoctor uses its built-in prompt (`stackdoctor.agent.prompts`). The
generated HolmesGPT config follows
[`comparison/holmes-config.example.yaml`](comparison/holmes-config.example.yaml),
in the stdio format of HolmesGPT 0.48.0. The script also sets
`TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS=true` for HolmesGPT, as its docs
recommend for Gemini.

Output goes to `comparison-results/<UTC time>/` (git-ignored): `results.md`
with the measured columns filled in, `results.json`, and `raw/` with each
agent's full output. Copy the table into the results template and fill in the
judged columns.

## What is recorded

| Column | How |
|---|---|
| Correct root cause | **Judged**: yes / partly / no, against the expected root cause the script prints under each answer |
| Evidence quality | **Judged**: 0 none or wrong, 1 some relevant evidence, 2 the specific values that show the root cause |
| Expected evidence cited | StackDoctor only: whether any engine-resolved citation is one the scenario's rule cites (`expected.json`) |
| Tool calls, model calls | StackDoctor's `run` stats; HolmesGPT's `tool_calls` and `num_llm_calls` |
| Time | Wall clock of the whole command, measured by the script |
| Input, output, thinking tokens | StackDoctor's `run` stats; HolmesGPT's `prompt_tokens`, `completion_tokens`, `reasoning_tokens` |
| Cost | StackDoctor's estimate from the published price; HolmesGPT's `total_cost` (from LiteLLM) |

Token counts are not perfectly comparable: StackDoctor reports thinking
tokens separately from output tokens, while LiteLLM may include reasoning in
`completion_tokens`. On the free tier, both costs are estimates of what the
paid tier would charge; nothing is billed.

"Expected evidence cited" is a mechanical hint, not a score: a citation that
resolves shows that the cited data exists, not that the diagnosis is right.

## Data sent to Google

Both agents send only data that StackDoctor's engine has redacted, from fake
fixture projects with `SD_FAKE_SENTINEL_` credentials. On the Gemini API free
tier, Google may use the content it receives to improve its products; use a
paid-tier key if that matters for your own projects.

## Limits of this comparison

- One run per scenario and agent; LLM output varies between runs.
- Eight small, configuration-only scenarios that StackDoctor's rules already
  detect.
- The judged columns are one person's judgement.
- HolmesGPT is designed mainly for Kubernetes and cloud observability;
  Compose projects are outside its main focus.
- Rate limits and overload (429, 503, 504) on a free-tier key can make a run
  fail or slow down; note re-runs in the results.
