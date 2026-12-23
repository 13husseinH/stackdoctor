# Harder test projects

Projects that look wrong but work, faults no rule detects, and projects with two
faults. They were made for the benchmark of the
[removed AI diagnosis](../../../../docs/benchmark.md), and still test what `validate`
reports, and that it stays quiet when it should.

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

To recapture after editing a `compose.yaml`, run this in its directory:

```bash
docker compose config --format json > config.json
```

Then add the final newline, update `expected.json` if the findings changed,
check the file for host paths and usernames, and review the diff.
