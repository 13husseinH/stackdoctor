# `basic` Compose fixture

Three services (`web` → `api` → `db`) on two networks, with a healthcheck,
a `service_healthy` dependency, a published port bound to `127.0.0.1`, and
credentials in several forms: a URL with a password, mixed-case and `_KEY`
variable names, and a secret inside the healthcheck command.

All credentials are fake `SD_FAKE_SENTINEL_` values. The tests assert that
none of them appear in any StackDoctor output.

- `compose.yaml`: the source file.
- `config.json`: the output of `docker compose config --format json` for it,
  captured with **Docker Compose v5.6.1**. Unit tests parse this file so CI
  does not need Docker. The live test (`uv run pytest --run-docker`) runs real
  Compose and fails if its output no longer matches this capture.

To recapture after changing `compose.yaml`, run this in this directory:

```bash
docker compose config --format json > config.json
```

Then add a final newline and check the file for host-specific paths and
usernames before committing. The fixture avoids `build:`, bind mounts and
`env_file:` so that Compose has no reason to emit absolute paths.
