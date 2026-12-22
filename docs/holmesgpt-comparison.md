# StackDoctor's agent compared with HolmesGPT

[HolmesGPT](https://github.com/HolmesGPT/holmesgpt) is an open-source
investigation agent. M6's [benchmark](benchmark.md) runs it as a third agent,
next to StackDoctor's own agent and `validate` alone, on the same 19
scenarios, with the same tools and budget. Results are in
`benchmarks/results/m6/results.md`, and the comparison is written up in
[comparison/m6-results.md](comparison/m6-results.md).

To fit the free tiers' daily quotas, M6 runs HolmesGPT once per scenario on
both of its models, `groq:openai/gpt-oss-120b` and
`gemini:gemini-3.5-flash-lite`, the same models StackDoctor's agent runs
three times. `gemini-3.8-flash` and `qwen3.8-27b` were dropped from the
benchmark (see [the benchmark's runs table](benchmark.md#running-it)). So HolmesGPT's
numbers come from one run per scenario and say nothing about how
consistent it is.

HolmesGPT is used as an independent reference agent. It is installed
separately and is not a StackDoctor dependency; no HolmesGPT code is used or
copied. HolmesGPT is Apache-2.0 licensed.

## Setup

```bash
uv tool install holmesgpt==0.48.0 --python 3.12   # HolmesGPT needs Python 3.10-3.13
uv run python -m stackdoctor.benchmark run --agents holmesgpt
```

The benchmark checks that `holmes version` is exactly 0.48.0 before any run,
and finds `holmes` on `PATH` or where `uv tool install` puts it. It writes
HolmesGPT's configuration for each run; to run HolmesGPT by hand, start from
[holmes-config.example.yaml](comparison/holmes-config.example.yaml).

## What is the same, and what differs

| | StackDoctor (`run_agent`) | HolmesGPT (`holmes ask`) |
|---|---|---|
| Tools | StackDoctor's MCP server, in-process: `discover_compose_project`, `validate_compose_project` | The same server over stdio (`python -m stackdoctor.benchmark mcp DIRECTORY`) |
| Data | The scenario's captured configuration, redacted by the engine, project named `compose-project` | Identical |
| Other tools | None | None: every built-in toolset is disabled except `core_investigation`, HolmesGPT's own planning tool |
| Model | Each benchmark model, through StackDoctor's adapters | The same model through LiteLLM (`gemini/...`, `groq/...`) |
| Budget | 10 tool calls; the provider's run time | `--max-steps 10`; the provider's run time plus 60 s for HolmesGPT to start |
| Prompt | StackDoctor's frozen prompts | A short prompt that names no scenario, passes `project_dir='.'`, and asks for a final `VERDICT:` line |
| Answer | A structured `Diagnosis`, every citation resolved by the engine | Free text |
| Scoring | Bugs by cited config paths; evidence scored | Bugs by their terms in the text; verdict from the `VERDICT:` line; evidence "n/a" |
| Cost | Estimated from the token counts at the published price | The same estimate from HolmesGPT's token counts (not LiteLLM's price table) |

HolmesGPT's prompt:

> Diagnose the integration problems in the Docker Compose project with the
> stackdoctor MCP tools (pass project_dir='.'). Find the root cause, cite the
> evidence (evidence item id and path) that supports it, and suggest a fix a
> person could apply. Do not change anything. If no problem is found, say so.
> End your answer with exactly one line: 'VERDICT: problem_found' or
> 'VERDICT: no_problem_found'.

Without the `VERDICT:` line a free-text answer could not be scored for false
alarms on the healthy scenarios. An answer without one has no verdict.

## Safety and fairness

- **No other tools.** By default HolmesGPT enables its Docker, Kubernetes,
  internet, shell and other toolsets. On a developer machine those could
  read real containers and send them to the model, and the comparison would
  no longer be about the same tools. The generated config disables every
  built-in toolset of 0.48.0, and after every run the benchmark reads
  HolmesGPT's toolset status (`~/.holmes/toolsets_status.json`) and stops if
  anything besides `stackdoctor` and `core_investigation` was enabled.
- **No hints.** The fixtures' own project names (such as
  `stackdoctor-bench-wrong-service-port`) would give the answer away, so the
  served configuration names every project `compose-project`, for both
  agents, and the prompt names no scenario or path.
- **Keys.** HolmesGPT reads only the standard names, `GEMINI_API_KEY` or
  `GROQ_API_KEY`, from its environment through LiteLLM; StackDoctor reads
  only `STACKDOCTOR_GEMINI_API_KEY` and `STACKDOCTOR_GROQ_API_KEY`. The
  benchmark starts HolmesGPT with every known key variable removed (standard
  names included), then sets only the run's provider key, the value of its
  `STACKDOCTOR_*` variable, under LiteLLM's name, in the subprocess's
  environment only. It is never printed.
  Its output is not redacted by StackDoctor's engine, so the benchmark redacts every known key variable's value from
  the answer and error text it saves.
- **Rate limits.** A run that ends on a rate limit or quota is not saved and
  runs again when the benchmark resumes, as for StackDoctor's agent. A run
  that fails on a provider error (such as Gemini's "503 high demand", which
  LiteLLM retries until it gives up) is saved as a provider failure. Any
  other run without an answer is saved as `agent_error` or `timeout` and
  counts as a wrong answer.

## Limits of the comparison

- Token counts are not perfectly comparable: StackDoctor reports thinking
  tokens separately; for HolmesGPT they are split out of LiteLLM's
  completion tokens when LiteLLM reports them.
- HolmesGPT is designed mainly for Kubernetes and cloud observability;
  Compose projects are outside its main focus.
- Term matching can miss a correct answer worded differently, or credit one
  that mentions the right words for the wrong reason. The structured scoring
  of StackDoctor's agent has neither problem, which favors it; the report
  says which scoring each column uses.
