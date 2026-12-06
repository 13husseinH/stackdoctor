# Known issues and later work

Issues that are known, judged safe to leave for now, and kept here so they
are not forgotten. Each says why it was left and what fixing it involves.

## Redaction matches too much after a sensitive word

`redact_text` (`stackdoctor.redaction`) reads text shaped like `KEY: value`
or `KEY=value` and redacts the value when the key looks sensitive. Because
the key check also matches substrings such as `auth` and whole segments such
as `key`, it redacts values that are not secrets:

| Text | Becomes |
|---|---|
| `example/auth:1.0` (an image name) | `example/auth:[REDACTED]` |
| `KeyError: 'choices'` (an error message) | `KeyError: '[REDACTED]'` |

A service named `auth` also gets its URL variables (`AUTH_URL`) treated as
secrets, with equality labels instead of values.

- **Why it is left:** it errs on the safe side. Nothing secret is exposed;
  some harmless context is hidden. Changing what counts as sensitive is a
  security decision.
- **Seen in:** the M6 benchmark scenarios, which name their token service
  `identity` instead of `auth` for this reason.
- **Fixing it** means narrowing the free-text pattern (for example, not
  treating `name:tag` inside an image reference, or an exception name, as a
  key), with tests that every fixture secret is still redacted.

## Groq can reject requests for their expected output

The OpenAI-compatible adapter (`stackdoctor.agent.providers.openai_compat`)
does not set `max_tokens`, so the provider estimates each request's output
itself. Groq checks that estimate against the model's output-tokens-per-minute
(OTPM) limit and rejects a request estimated above it with HTTP 429 "Request
too large". On a Groq model with a low output limit, `diagnose` can fail this
way at any model call, and waiting does not help.

- **Seen in:** the M6 benchmark on `groq:qwen/qwen3.8-27b`, whose free-tier
  OTPM limit is 1,000. Requests were estimated at 1,006 and 1,220 tokens and
  rejected, so the model was dropped from the benchmark after 3 of 19 runs.
- **Why it is left:** it needs a decision on the cap. A cap low enough for
  such models can cut a reasoning model's answer short, and changing the
  agent's settings changes what M6 measured. To be decided in M7.
- **Fixing it** means an optional output cap for the adapter (for example,
  `max_completion_tokens` per provider or model, with a `diagnose` option),
  and telling "Request too large" apart from a 429 worth retrying.
