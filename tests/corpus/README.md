# Real-world Compose corpus

Sanitized `docker compose config --format json` captures of real open-source
Compose projects. They let the unit tests check StackDoctor against real-world
configurations without Docker or network access. The review of every finding
is in [`docs/corpus-review.md`](../../docs/corpus-review.md).

`manifest.toml` lists each source, pinned to a full commit SHA, and its
projects. `scripts/corpus.py` fetches, runs and re-captures them:

```bash
uv run python scripts/corpus.py fetch     # clone the pinned commits into .corpus-cache/
uv run python scripts/corpus.py run       # run scan + validate through the CLI
uv run python scripts/corpus.py capture   # rewrite the captures below
```

Each `<source>/<project>/` holds `config.json` (the sanitized capture) and
`expected.json` (the reviewed findings and unchecked connections, in the same
shape as the fault fixtures). Only sources whose license allows redistributing derived files are
captured here.

## Sources and attribution

| Source | Repository | Commit | License |
|---|---|---|---|
| `awesome-compose` | [docker/awesome-compose](https://github.com/docker/awesome-compose) | `503c0dcef31b07fb77b2d4c5556bfafdf86f4f1a` | [CC0-1.0](https://github.com/docker/awesome-compose/blob/503c0dcef31b07fb77b2d4c5556bfafdf86f4f1a/LICENSE) |

The awesome-compose samples are dedicated to the public domain under CC0 1.0
Universal, which requires no attribution; the source is credited here anyway.
The captures are derived from the samples' `compose.yaml` files by running
Docker Compose v5.6.1, and are **modified** as described below.

## Modifications (sanitizing)

`scripts/corpus.py capture` changes each capture before writing it:

- **Host paths.** The project's absolute directory becomes
  `/corpus/<project>`, and the capturing user's home directory becomes
  `/home/user`. Absolute paths written in the project itself (such as
  `/etc/pihole/`) are kept.
- **Secrets.** Every value under a sensitive environment key, and every
  password in a connection URL, is replaced by a placeholder
  `SD_FAKE_SENTINEL_CORPUS_<n>`. The same original value always gets the same
  placeholder within a project, so whether two credentials match is
  preserved. Paths to secrets (`*_FILE` variables, `/run/secrets/...`) are kept.
- **Free text StackDoctor does not read** (`command`, `entrypoint`,
  `healthcheck.test`, `labels`): replaced secret values are replaced there too,
  and the text is passed through StackDoctor's `redact_text`.

Capture refuses to write a file that still contains a replaced value or a host
path. One exception is deliberate: a sample password that is also a non-secret
identifier in the same project cannot be removed without changing that
identifier. In `gitea-postgres`, `gitea` is the service, user, database and
password; the service and user name are kept.
