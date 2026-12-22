# Benchmark scenario fixtures (M6)

The benchmark's own scenarios: healthy decoys, faults no rule detects, and
projects with two faults. The catalog and the scoring are in
[`docs/benchmark.md`](../../../../docs/benchmark.md). The benchmark also uses
the eight fault scenarios in [`../faults`](../faults) and the healthy
[`../basic`](../basic) project.

Each directory holds, like the fault fixtures:

- `compose.yaml`: the project, with an explicit `name:`, only fake
  `SD_FAKE_SENTINEL_` credentials, and no `build:`, bind mounts or
  `env_file:`. Never start these outside an isolated test environment.
- `config.json`: `docker compose config --format json` output, captured with
  **Docker Compose v5.7.1** (which reproduces the v5.6.1 captures of the other
  fixtures byte for byte), plus a final newline.
- `expected.json`: the exact findings `stackdoctor validate` reports. For a
  scenario no rule covers that is an empty list. `self-localhost` also lists
  the connection `validate` couldn't check.
- `answer.json`: the answer key the benchmark scores against.

To recapture after editing a `compose.yaml`, run this in its directory:

```bash
docker compose config --format json > config.json
```

Then add the final newline, update `expected.json` if the findings changed,
check the file for host paths and usernames, and review the diff.
