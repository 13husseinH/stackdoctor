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

A URL such as `http://api:8080/@scope/pkg` is hidden after `://`, because `8080/`
could also be the start of a password. It is then listed as a connection that
couldn't be checked. The same goes
for `http://api/users/me@example.com`: `api/users/me` could be a token.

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

## Secrets that redaction cannot recognize

- A secret in a variable with an ordinary name and without a known form, such as
  `GREETING=hunter2`, or a password in a command (`psql -pSECRET`,
  `curl -u user:SECRET`, `redis-cli -a SECRET`).
- The part of an inline password after a separator that looks like the next
  setting: in `password=A;B=x`, `B=x` can be either.
- A multi-line value under a key in embedded YAML, or a value in embedded XML.
- A weak secret from the caller's environment (a short lowercase word, a number)
  that the project inserts into an ordinary variable. Hiding `postgres`
  everywhere would also hide hosts and users.
- A token in a URL with a raw `/` and a dot before it
  (`https://to.ken/part@host`): it looks like a host and a path.
- `user:password@host` without a scheme: it looks like an image digest
  (`postgres:17@sha256:...`). The MySQL form `user:password@tcp(host)` is hidden.
- A password that starts with a port-like number and a space
  (`postgres://u:1234 rest@db`).
- In the error line that `validate --live` shows of a stopped container: a secret
  that the Compose configuration does not have (from a file, or a secret store), has
  fewer than four characters, or is written in another form, if it looks like
  ordinary text.

- **Why it is left:** hiding these would also hide many ordinary values.
- **Avoiding it:** percent-encode special characters in URL passwords, as the
  URL standard requires, or use a separate `*_PASSWORD` variable.

## Groq can reject requests for their expected output

**Fixed after M6** (kept here because the M6 write-up links to it).

Without an output cap, Groq estimates each request's output itself, checks
that estimate against the model's output-tokens-per-minute (OTPM) limit, and
rejects a request estimated above it with HTTP 429 "Request too large".
Waiting does not help.

- **Seen in:** the M6 benchmark on `groq:qwen/qwen3.8-27b`, whose free-tier
  OTPM limit is 1,000. Requests were estimated at 1,006 and 1,220 tokens and
  rejected, so the model was dropped from the benchmark after 3 of 19 runs.
- **Now:** "Request too large" counts as a request too large, not a rate
  limit: it is not retried, and the next `--fallback` model takes over at
  once. `--max-output-tokens N` (off by default) caps every reply, sent as
  `max_completion_tokens` (`max_tokens` on Ollama). On such a model, set it
  below the OTPM limit, for example `--max-output-tokens 900`. A reply cut
  short by the cap gets the usual repair turn. The benchmark takes the same
  option (`run --max-output-tokens N`); M6 ran without it.

## The agent reports problems on healthy projects

On the healthy project and the decoys (projects that look wrong but work),
the agent sometimes reports a problem that is not there: for example a
`localhost` URL a service uses to reach itself, or a design it would do
differently.

- **Seen in:** M6, 3 of 15 runs for `gemini:gemini-3.5-flash-lite` and 6 of
  15 for `groq:openai/gpt-oss-120b`; 1 of 5 for gemini-lite in the post-M6
  spot check (`self-localhost`).
- **Why it is left:** for after v1.0. Tuning the prompt against these five
  scenarios would fit the benchmark, not the problem; it needs more varied
  healthy projects to measure against first. Every claim is still checked
  against collected evidence, so a false alarm cites real configuration.
- **Fixing it** probably means guidance on what counts as a problem (it
  breaks an integration), more healthy and decoy scenarios, and a benchmark
  run on the new prompt.

## gpt-oss on Groq often fails to submit a no-problem answer

After the post-M6 fix for `null` arguments, `groq:openai/gpt-oss-120b` still
gave 1 right verdict in 5 on the no-problem scenarios: it sent
`"root_cause": {}` (an empty object, which Groq's schema check rejects), or
answered in text instead of calling `submit_diagnosis`, even after the repair
turn.

- **Seen in:** the post-M6 spot check (4 of 5 runs;
  [benchmark.md](benchmark.md#post-m6-spot-check-no-problem-scenarios)).
- **Why it is left:** for after v1.0. Accepting an empty object needs a
  schema change (for example `anyOf`) that has to be tried against Groq
  first: a schema Groq refuses would break every Groq run.
- **Fixing it** means testing such a schema live, reading `{}` as absent, and
  finding out what the text answers say (the run files keep only the stop
  reason).
