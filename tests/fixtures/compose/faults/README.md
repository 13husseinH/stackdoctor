# Fault scenario fixtures

One directory per fault scenario. The catalog is in
[`docs/fault-scenarios.md`](../../../../docs/fault-scenarios.md). These
projects are broken on purpose and must never be started outside an isolated
test environment. The unit tests only parse them; the runtime tests
(`--run-runtime`) start them through `tests/runtime_harness.py`, which isolates
every run.

Each directory holds:

- `compose.yaml`: the broken project. It uses an explicit `name:`, only fake
  `SD_FAKE_SENTINEL_` credentials, and no `build:`, bind mounts or `env_file:`,
  so the capture contains no host-specific paths.
- `config.json`: `docker compose config --format json` output for it, captured
  with **Docker Compose v5.6.1**, plus a final newline.
- `expected.json`: the exact findings (rule ID, severity, service, evidence
  paths) that `stackdoctor validate` must report.

Unit tests parse `config.json`, so CI needs no Docker. The live tests
(`uv run pytest --run-docker`) run real Compose on `compose.yaml` and fail if
its output no longer matches the capture, or if the findings differ from
`expected.json`.

To recapture after editing a `compose.yaml`, run this in its directory:

```bash
docker compose config --format json > config.json
```

Then add the final newline, check the file for host paths and usernames, and
review the diff before committing.
