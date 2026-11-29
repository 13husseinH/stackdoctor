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
