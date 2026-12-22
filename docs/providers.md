# LLM providers

`stackdoctor diagnose` works with several LLM providers through hand-written
adapters behind one small interface (`stackdoctor.agent.providers.base`). Each
provider's SDK is an optional extra, imported only when that provider is
chosen, so `scan`, `validate` and `mcp` need no SDK and no key.

| `--provider` | Extra | API key | Default model | Notes |
|---|---|---|---|---|
| `gemini` (default) | `gemini` | `STACKDOCTOR_GEMINI_API_KEY` | `gemini-3.5-flash-lite` | Google's `google-genai` SDK |
| `groq` | `openai` | `STACKDOCTOR_GROQ_API_KEY` | `openai/gpt-oss-120b` | Slow on the free tier (see below) |
| `anthropic` | `anthropic` | `ANTHROPIC_API_KEY` | `claude-haiku-5-5` | Anthropic's `anthropic` SDK |
| `ollama` | `openai` | none | `--model` required | A local server; nothing leaves the machine |
| `openai-compatible` | `openai` | `--api-key-env NAME` (optional) | `--model` required | Any OpenAI-compatible endpoint, with `--base-url` |

StackDoctor's package on PyPI is `stackdoctor-cli` (the `stackdoctor`
package there is a different project). Install it with the extras you need:

```bash
uv tool install "stackdoctor-cli[gemini,openai,anthropic]"  # the stackdoctor command, all providers
uv sync --extra openai                     # in a clone, for uv run
```

Every key is read only from its own environment variables, passed to the SDK
explicitly, removed from the MCP server's environment, and redacted from
everything sent to any provider. A key is never given on the command line.
Gemini's and Groq's keys are read only from StackDoctor's own names,
`STACKDOCTOR_GEMINI_API_KEY` and `STACKDOCTOR_GROQ_API_KEY`. A key exported
for other tools under the standard names, `GEMINI_API_KEY` and
`GROQ_API_KEY`, is never used (setting only that one gives a "Set
STACKDOCTOR_..." error), but it is still removed from the MCP server's
environment and redacted. `ANTHROPIC_API_KEY` is read as before, and
`OPENAI_API_KEY` only when named with `--api-key-env`.

## Keeping keys in a `.env` file

StackDoctor itself never reads a `.env` file; uv can load one into the
environment of the command it runs. The repository has a template:

```bash
cp .env.example .env               # then fill in the keys you have
uv run --env-file .env stackdoctor diagnose path/to/project
uv run --env-file .env python -m stackdoctor.benchmark run
```

With StackDoctor installed as a tool rather than in a clone, `uvx` loads the
file the same way:

```bash
uvx --env-file .env --from "stackdoctor-cli[gemini]" stackdoctor diagnose path/to/project
```

Or set `UV_ENV_FILE` once per device, to the file's absolute path, and every
`uv run` loads it. A relative path is resolved against the current directory,
and uv stops with an error if the file is missing there.

- `.env` is gitignored; `.env.example` is committed and holds no values.
- Empty values count as unset. A variable already set in the shell wins over
  the file.
- Keep this `.env` out of any Compose project folder (a folder you pass to
  `scan`, `validate` or `diagnose`): Compose reads `.env` from the project
  folder to fill in `${...}` variables, so the keys could end up in the
  configuration StackDoctor collects. The repository root is not a Compose
  project.
- `OPENAI_BASE_URL` is ignored on purpose (see below); give the endpoint with
  `--base-url`.

## Gemini

```bash
export STACKDOCTOR_GEMINI_API_KEY=...  # https://aistudio.google.com/apikey
stackdoctor diagnose path/to/project
```

The default, `gemini-3.5-flash-lite`, is the model the
[benchmark](benchmark.md) measured. `gemini-3.8-flash` was often unavailable on
the free tier; choose it with `--model`.

`--thinking-level` sets Gemini's thinking level. On the Gemini API free tier,
Google may use what it receives to improve its products.

## Groq

```bash
export STACKDOCTOR_GROQ_API_KEY=...  # https://console.groq.com/keys
stackdoctor diagnose path/to/project --provider groq
stackdoctor diagnose path/to/project --provider groq --model qwen/qwen3.8-27b
```

Both models support tool calling on Groq. `--thinking-level` is sent as the
request's `reasoning_effort`. After a tool call, the model's reasoning is sent
back with the conversation, as gpt-oss requires (OpenAI's
[harmony guide](https://developers.openai.com/cookbook/articles/openai-harmony)):
without it, `openai/gpt-oss-120b` at low effort often names its next tool
call `json` or `commentary`, which Groq rejects. It is dropped again once the
model answers without a tool call. The reasoning comes from Groq's own model,
which saw only redacted data.

**The free tier is slow.** It allows 8,000 tokens per minute, and every
request carries the whole conversation, so a run waits for the per-minute
limit to reset (Groq says how long, up to a minute) several times and can take
a few minutes. The `groq` preset therefore has its own defaults: 600 seconds
for the whole run and a 65-second backoff cap, and a 6,000-token request
limit. Tool results are shortened to fit that limit (see
[Request limits](#request-limits)). A daily limit cannot be waited out: the
run stops, or moves on to a fallback model.

## Anthropic

```bash
export ANTHROPIC_API_KEY=...         # https://platform.claude.com/settings/keys
stackdoctor diagnose path/to/project --provider anthropic
stackdoctor diagnose path/to/project --provider anthropic --model claude-opus-5-5 --max-cost 1
```

The default, `claude-haiku-5-5`, fits the default $0.10 cost cap. Larger
models need a higher `--max-cost`: `claude-opus-5-5` costs $4 / $20 per
million input / output tokens, so a single run can exceed $0.10.

Thinking is adaptive, with `--thinking-level` as the effort. Claude Opus and
Sonnet 5.5 and later do not accept a forced tool call, so for every Claude model
the agent asks the model in text
to submit its diagnosis, and checks that it did. A refusal ends the run; it is
not retried with another model. Anthropic's server-side fallbacks are not
used, because the report must name the model that produced the answer.

The Anthropic adapter is tested with fake clients and a mock transport only;
`pytest --run-anthropic` runs a live check when `ANTHROPIC_API_KEY` is set.

## Ollama

```bash
ollama pull MODEL                    # a model that supports tool calling
stackdoctor diagnose path/to/project --provider ollama --model MODEL
```

StackDoctor checks that the server answers at `http://localhost:11434/v1` and
has the model before the run starts (`--base-url` for another address on this
machine). A model without a tag means `:latest`, as in Ollama. The price is
zero, and the run defaults to 600 seconds because local models can be slow.
Ollama does not support forced tool calls, so the agent asks in text, as for
Anthropic. Small local models may not follow the tool protocol well; the run
still ends within its limits. If the server does not report token usage, the
token budget cannot be enforced for that run.

**Give the model enough context.** With less than 24 GiB of video memory,
Ollama starts a model with only about 4,000 tokens of context, which is too
little for a run: the model may then miss part of the project without any
error. Start the server with more, for example
`OLLAMA_CONTEXT_LENGTH=64000 ollama serve`, as [Ollama recommends](https://docs.ollama.com/context-length)
for agents, or as much as the machine's memory allows.

## Any other OpenAI-compatible endpoint (OpenAI, OpenRouter, vLLM, ...)

```bash
export OPENAI_API_KEY=...
stackdoctor diagnose path/to/project --provider openai-compatible \
  --base-url https://api.openai.com/v1 --api-key-env OPENAI_API_KEY --model MODEL \
  --price-input INPUT_USD_PER_MILLION --price-output OUTPUT_USD_PER_MILLION
```

There is no `openai` preset yet; use `openai-compatible` for OpenAI. The
adapter uses the Chat Completions API with function calling. On OpenAI, check
that the model supports function calling there: some current OpenAI models
support tool calling only through the Responses API, or only with reasoning
turned off.

- `--base-url` must use `https`, except for a server on this machine
  (`localhost`, `127.0.0.1`, `::1`). It must not contain credentials or a
  query string. Reports show only its scheme, host and port.
- `--api-key-env` names the variable that holds the key. That variable is
  removed from the MCP server's environment and redacted like any key.
- StackDoctor does not know the price of an arbitrary model, so give it with
  `--price-input` and `--price-output` (USD per million tokens), or run with
  `--no-cost-cap`.
- `--max-request-tokens` sets a request limit for small providers.
- `--max-output-tokens` caps each reply (see [Output cap](#output-cap)).
- The SDK's `OPENAI_BASE_URL`, `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID` are
  never used: requests go only to `--base-url`, without OpenAI account
  headers.

## Fallback models

```bash
stackdoctor diagnose path/to/project --provider groq \
  --fallback groq:qwen/qwen3.8-27b --fallback gemini:gemini-3.5-flash-lite
```

`--fallback PROVIDER:MODEL` (repeatable) names models to try, in order, when
the current one fails with a provider problem:

- overload, server errors and rate limits that the retries did not clear;
- an exhausted quota, including a wait longer than the backoff cap;
- a request too large for the provider, even after shortening, including
  Groq's 429 "Request too large" for a reply expected to exceed the model's
  output tokens per minute.

A fallback is **never** used for invalid output (a malformed or unsupported
answer), a refusal, or a configuration error such as a bad key: another model
would not fix those, and an answer must not be replaced by a different
model's. The providers allowed are `gemini`, `groq`, `anthropic` and `ollama`.

Every fallback is created before the run, so a missing key or SDK is reported
before any tokens are spent, and with a cost cap every model in the chain
needs a known price. Tool calls, time, tokens, repairs and cost are limits on
the whole run, not on each model; cost adds up each model at its own price.

A fallback model starts a new conversation (providers cannot continue each
other's). Its first message carries every tool result collected so far, still
wrapped as untrusted tool output and redacted again, so it can cite that
evidence without collecting it again. The report names the model that
produced the answer and lists every model tried, with its calls, tokens, cost
and why it stopped (`run.attempts` in the JSON).

## Request limits

A provider can have a request-size limit (`groq`: 6,000 tokens by default;
`--max-request-tokens` for any OpenAI-compatible provider). The agent keeps
track of the conversation's size, from the provider's own token counts when it
reports them. When new tool results would go over the limit, it shortens them
before sending:

- only long text values are cut, each with a `…[truncated N chars]` marker;
- every key, every list item and every evidence ID is kept, so every path the
  model could cite still exists;
- citations are checked against the full evidence kept locally, so excerpts in
  the diagnosis are never shortened.

If the results do not fit even shortened, whole results are left out, the least
useful first, and the model is told. If the model would have no result at all,
the run moves on to the next fallback model, or stops with a provider error. On
Groq's free tier this happens with projects of about a dozen services. If your
account allows larger requests, raise `--max-request-tokens`; otherwise add a
model with `--fallback`. What StackDoctor's own rules found is shown either way.

## Output cap

By default no output cap is sent, and each provider uses its own.
`--max-output-tokens N` (at least 100) caps every reply of every model in the
run, fallbacks included, and the report records it in the run's settings:

| Provider | Sent as |
|---|---|
| `gemini` | `max_output_tokens` |
| `anthropic` | `max_tokens`, only when lower than StackDoctor's 16,000 |
| `groq`, `openai-compatible` | `max_completion_tokens` |
| `ollama` | `max_tokens` |

Thinking counts toward the cap on Anthropic, and may on the others. A reply
cut short by the cap is usually a malformed or missing submission, which gets
the single repair turn.

The cap matters on Groq models with a low limit on **output tokens per
minute** (for example 1,000 on the free tier for some models). Groq checks
each request's expected output against that limit and rejects a request
expected to go over it with a 429 "Request too large", which waiting does not
fix. StackDoctor does not retry it and moves on to the next fallback model; a
cap below the limit (for example `--max-output-tokens 900`) avoids it.

## Malformed tool calls

Every provider reports a malformed tool call the same way: arguments that are
not a JSON object, or a call the provider itself rejected (Groq returns a 400
with `failed_generation`). A malformed submission gets the single repair
turn; a malformed call to another tool gets an error result; a call the
provider rejected gets the repair turn too: the same message again, with the
provider's reason and the exact tool names. A second rejection stops the run
as `invalid_output`. None of them is retried with backoff or moved to a
fallback model, and a call that did not run does not count as a tool call.

## Prices

The cost cap uses each model's published standard (paid) price, in USD per
million tokens. Thinking tokens are billed as output.

| Provider | Model | Input | Output | Source (checked 2026-12-22) |
|---|---|---|---|---|
| gemini | `gemini-3.8-flash` | $0.75 (from 2027-01-01: $1.50) | $3.75 (from 2027-01-01: $7.50) | [Gemini API pricing](https://aistudio.google.com/docs/pricing) |
| gemini | `gemini-3.5-flash-lite` | $0.30 | $2.50 | [Gemini API pricing](https://aistudio.google.com/docs/pricing) |
| groq | `openai/gpt-oss-120b` | $0.33 | $0.71 | [Groq model page](https://console.groq.com/docs/model/openai/gpt-oss-120b) |
| groq | `qwen/qwen3.8-27b` | $0.80 | $4.00 | [Groq model page](https://console.groq.com/docs/model/qwen/qwen3.8-27b) |
| anthropic | `claude-haiku-5-5` | $0.10 | $0.50 | [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| anthropic | `claude-sonnet-5-5` | $2.00 | $10.00 | [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| anthropic | `claude-sonnet-5-6` | $2.00 | $10.00 | [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| anthropic | `claude-opus-5-5` | $4.00 | $20.00 | [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| anthropic | `claude-opus-5-6` | $4.00 | $20.00 | [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| ollama | any | $0 | $0 | Runs locally |

Claude Haiku 5.5 costs more for a prompt over 100,000 tokens ($0.50 /
$2.50); StackDoctor's requests stay far below that. For any other model, give
the price with `--price-input` and `--price-output`, or use `--no-cost-cap`.
The table lives in `src/stackdoctor/agent/providers/prices.py`, where every
entry records its source and check date.

## Live tests

Live tests call real providers with redacted fixture data only. They are
skipped unless their option is given and their key or server is available,
and they never run in CI.

| Option | Needs |
|---|---|
| `--run-gemini` | `STACKDOCTOR_GEMINI_API_KEY` |
| `--run-groq` | `STACKDOCTOR_GROQ_API_KEY` (tests both Groq models) |
| `--run-anthropic` | `ANTHROPIC_API_KEY` |
| `--run-ollama` | An Ollama server at `localhost:11434` (`STACKDOCTOR_OLLAMA_MODEL` picks the model) |
| `--run-openai-compatible` | `STACKDOCTOR_LIVE_BASE_URL`, `STACKDOCTOR_LIVE_MODEL`, and optionally `STACKDOCTOR_LIVE_API_KEY_ENV` |

```bash
uv run pytest tests/test_groq_live.py --run-groq
```
