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
- **Seen in:** StackDoctor's own test projects, which name their token service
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
- The second word of an unquoted password in a setting that ends at a space:
  `host=db password=two words user=u`. PostgreSQL does not accept it either.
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

## What `why` gets wrong

- **A setup script that doesn't exist, then a missing table:** the app is blamed instead of the
  database ([#97](https://github.com/13husseinH/stackdoctor/issues/97)).
- **A server that listens only on 127.0.0.1:** the client is named instead of the server
  ([#98](https://github.com/13husseinH/stackdoctor/issues/98)).
- **A second start after a busy host port, on Linux:** Docker 29.4 then starts the same container
  without any network and reports success, so `why` sees a running container.
  `docker compose up -d --force-recreate` shows the error again.

- **Why it is left:** the command is experimental. Changing it needs new test cases, because the
  measured results belong to the code as it is.
