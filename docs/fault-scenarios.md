# Fault scenarios

Each scenario is a Docker Compose configuration that `docker compose config`
**accepts** but that **breaks at runtime**: every service can look correct on
its own while the integration between them fails. `stackdoctor validate`
detects each one statically, from the discovered configuration, and every
finding cites the configuration it is based on.

Each scenario has a fixture under `tests/fixtures/compose/faults/<name>/`:

- `compose.yaml`: the broken project, with fake `SD_FAKE_SENTINEL_` credentials;
- `config.json`: its `docker compose config --format json` output, captured
  with Docker Compose v5.6.1;
- `expected.json`: exactly the findings StackDoctor must report.

The fixtures are only ever parsed, never started. Confirming each failure live,
by starting the project in an isolated environment, is planned for M3.

| Rule | Scenario | Fixture | Severity |
|---|---|---|---|
| SD101 | Unknown host | `unknown-host` | error |
| SD102 | No shared network | `no-shared-network` | error |
| SD103 | Host port used between containers | `host-port-internal` | error (warning variant) |
| SD104 | `localhost` between services | `localhost-reference` | warning |
| SD105 | Healthy condition without a healthcheck | `healthy-without-healthcheck` | warning |

## SD101: Unknown host

- **Configuration.** `api` has `DATABASE_URL=postgres://…@postgress:5432/app`.
  The database service is called `postgres`.
- **Runtime symptom.** The name lookup fails inside `api`, and connections
  fail with an error like "could not translate host name" or "Name or service
  not known".
- **Why Compose accepts it.** Environment values are opaque strings to
  Compose.
- **Detection.** The rule fires for a host in a connection URL or a
  `*_HOST` / `*_ADDR` variable that is a single label (no dot), is not
  loopback or an IP address, and matches no service name, network alias,
  container name or `links` alias. When a close match exists, the hint
  suggests it ("Did you mean postgres?").
- **Evidence.** The environment variable.
- **Limits.** Names provided by `extra_hosts` or `external_links` are not
  modeled yet and would be reported. Hosts with a dot are treated as external
  and ignored.

## SD102: No shared network

- **Configuration.** `api` is only on `frontend`, `db` is only on `backend`,
  and `api` has `DATABASE_URL=…@db:5432/app`.
- **Runtime symptom.** Inside `api`, `db` does not resolve (Compose's DNS only
  answers for services on a shared network).
- **Why Compose accepts it.** Network membership is valid on its own.
- **Detection.** The rule fires for every pair of services where one refers to
  the other in its environment and they share no network. It follows
  `network_mode: service:<name>`. It also fires when the caller uses
  `network_mode: host` (no service DNS), or when the target uses `host` or
  `none` (no service name). Unmodeled modes (`container:<id>`, loops) are
  skipped.
- **Evidence.** The referring variables, plus both services' `networks` (or
  `network_mode`).

## SD103: Host port used between containers

- **Configuration.** `db` publishes `5433:5432`, and `api` connects to
  `db:5433`.
- **Runtime symptom.** Connection refused: inside the network, `db` listens on
  5432. 5433 only exists on the Docker host.
- **Why Compose accepts it.** The port mapping and the URL are each valid.
- **Detection.**
  - *Error:* the referenced port is one of the target's published ports, and
    not one of its container ports (`ports` targets, `expose`).
  - *Warning:* the target runs a PostgreSQL image (which listens on 5432
    unless `PGPORT` or another declared port says otherwise), and the
    referenced port is none of those.
  - Other images whose listening port is unknown are not judged.
- **Evidence.** The variable, plus the port mapping (or the image, for the
  warning).

## SD104: `localhost` between services

- **Configuration.** `api` has `DATABASE_URL=…@localhost:5432/app` while the
  database runs in the `db` service.
- **Runtime symptom.** Connection refused: inside a container, `localhost` is
  that container itself.
- **Why Compose accepts it.** It is a valid string, and correct for
  processes outside containers, which is why it is a common migration mistake.
- **Detection.** The rule fires for a URL or `*_HOST` / `*_ADDR` value of
  `localhost`, `127.0.0.0/8` or `::1`. It is skipped when the service uses
  `network_mode: host`, `service:<name>` or `container:<id>`, where localhost
  really is shared. Bind and listen variables (`BIND_*`, `LISTEN_*`, a bare
  `HOST`) are never considered. When exactly one other service listens on the
  port, the hint names it.
- **Severity.** Warning, because sidecar patterns can make it intentional.
- **Evidence.** The environment variable.

## SD105: Healthy condition without a healthcheck

- **Configuration.** `api` has
  `depends_on: { db: { condition: service_healthy } }`, but `db` defines no
  healthcheck (or disables it).
- **Runtime symptom.** `docker compose up` cannot start `api`, because `db`
  never reports healthy.
- **Why Compose accepts it.** `docker compose config` does not check it.
  Verified with Compose v5.6.1.
- **Detection.** The rule fires for a `service_healthy` condition on a target
  whose Compose healthcheck is missing or disabled.
- **Severity.** Warning, because the target's image may define its own
  `HEALTHCHECK`, which the Compose configuration does not show.
- **Evidence.** The `depends_on` condition, plus the target's `healthcheck`
  (`(none)`).

## Not covered yet

- **Credential mismatch** (a URL's password differs from the database's) needs
  a way to compare secret values without exposing them. Planned with the M3
  PostgreSQL diagnostics.
- **Reverse proxy upstreams** need proxy configuration files, which are not
  part of `docker compose config` output.
- **A published host port used by two services** (`docker compose config`
  accepts it) is a candidate for a later rule.
