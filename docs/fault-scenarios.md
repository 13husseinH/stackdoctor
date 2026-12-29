# Fault scenarios

Each scenario is a Docker Compose configuration that `docker compose config`
**accepts** but that **breaks at runtime**: every service can look correct on
its own while the integration between them fails. `stackdoctor validate`
detects each one statically, from the discovered configuration, and every
finding cites the configuration it is based on.

Each scenario has a fixture under `tests/fixtures/compose/faults/<name>/` (SD109
to SD115: `tests/fixtures/checks/<name>/`):

- `compose.yaml`: the broken project, with fake `SD_FAKE_SENTINEL_` credentials;
- `config.json`: its `docker compose config --format json` output, captured
  with Docker Compose v5.6.1;
- `expected.json`: exactly the findings StackDoctor must report.

Unit tests only parse the fixtures. **SD101 to SD108 are also confirmed at
runtime**: `tests/test_fault_runtime.py` starts each fixture in an isolated,
disposable environment and checks that it fails with the symptom documented
below (see [Runtime confirmation](#runtime-confirmation)).

| Rule | Scenario | Fixture | Severity |
|---|---|---|---|
| SD101 | Unknown host | `unknown-host` | error |
| SD102 | No shared network | `no-shared-network` | error |
| SD103 | Host port used between containers | `host-port-internal` | error (warning variant) |
| SD104 | `localhost` between services | `localhost-reference` | warning |
| SD105 | Healthy condition without a healthcheck | `healthy-without-healthcheck` | warning |
| SD106 | PostgreSQL credential mismatch | `credential-mismatch` | error (warning for an unknown user) |
| SD107 | PostgreSQL without a superuser password | `postgres-no-password` | warning |
| SD108 | PostgreSQL database name mismatch | `database-mismatch` | warning |
| SD109 | The same host port twice | `host-port-twice` | warning |
| SD110 | Quotes in a value | `quotes-in-value` | warning |
| SD111 | `$$NAME` in a health check without a shell | `variable-without-shell` | warning |
| SD112 | A service in another one's network | `shared-network` | error |
| SD113 | PostgreSQL 18 or later with a volume at the old path | `postgres-18-volume` | error |
| SD114 | MySQL or MariaDB without a root password | `mysql-no-root-password` | warning |
| SD115 | A login that MySQL, MariaDB or RabbitMQ rejects | `rejected-login` | error (warning for an unknown user) |
| SD116 | A port in an app's `.env` file that Compose does not publish | `tests/test_app_env.py` | warning |
| SD117 | Another password in an app's `.env` file | `tests/test_app_env.py` | error (warning if the file may be for another server) |

## SD101: Unknown host

- **Configuration.** `api` has `DATABASE_URL=postgres://…@postgress:5432/app`.
  The database service is called `postgres`.
- **Runtime symptom.** The name lookup fails inside `api`, and connections
  fail with an error like "could not translate host name" or "Name or service
  not known".
- **Why Compose accepts it.** Environment values are opaque strings to
  Compose.
- **Detection.** The rule fires for a host in a connection URL or a
  `*_HOST` / `*_ADDR` variable (or another [setting it
  reads](usage.md#what-it-checks-and-what-it-doesnt)) that is a single label (no dot), is not
  loopback or an IP address, and matches no service name, network alias,
  container name, `hostname` or `links` alias. In a URL with several hosts, each
  one is checked.
- **Hint.** A similar name ("Did you mean postgres?"), or the service with that
  port or type, or the names of the other services. Without a similar name, or
  with a short one, it also mentions `extra_hosts`, for a device outside the
  project.
- **Not an error.** The connection is listed as
  ["couldn't check"](usage.md#connections-it-couldnt-check) when the host may
  exist anyway (an inactive profile, an `external` network, `network_mode`, or a private
  `dns` server or a `dns_search` domain),
  when several services have the same variable with the same value, or
  when the setting is not clearly a connection. A URL is clear if it has a known
  type (`docker://node:16` is an image, not a connection); a bare `*_HOST` is
  clear if the service also has a matching user or password variable. Names from `extra_hosts` and
  `external_links`, default container names such as `shop-db-1`, and buckets in
  URLs such as `s3://`, are not reported.
- **Shared variables.** Compose copies all variables of an `env_file` into each
  service that has it, so having an address does not mean using it. Then only a
  service that needs the one that is probably meant (`depends_on` or `links`) gets
  the error. None does if the name works for another service that has the variable.
- **Evidence.** The environment variable.
- **Limits.** Hosts with a dot are treated as external and ignored. A name that
  only a container of another project provides, which that project
  attaches to a network that is not `external` here, is still reported.
  So is a service behind an inactive profile if Compose cannot say whether the
  project uses profiles. For a default container name, the network and port are
  not checked.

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
  skipped, and so is a name that the caller maps itself in `extra_hosts` or
  `external_links`. If several services answer to a name, the one on a common
  network counts. A variable that several services share is only reported for one
  that has `depends_on` or `links` to the target, as for SD101.
- **Hint.** A shared network, or what fits the `network_mode`, because Compose
  refuses `networks` next to it: a published port, `host.docker.internal`, or
  removing `none`.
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
  - Other images whose listening port is unknown are not judged. Neither is a
    service that refers to itself.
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
  really is shared. It is listed as
  ["couldn't check"](usage.md#connections-it-couldnt-check) for `http`, `https`,
  `ws` and `wss` URLs, which a browser on the user's machine may use, and for
  settings that are not clearly a connection (as for SD101). It is right, and not
  reported, on a port that only the service itself declares. Bind, listen and
  advertised addresses (`BIND_*`, `LISTEN_*`, `*_ADVERTISED_*`, a bare `HOST`) and
  `*_ROOT_HOST` are never considered. When exactly one other service listens on the
  port, or runs the image for that type of URL, the hint names it.
- **Severity.** Warning, because sidecar patterns can make it intentional.
- **Evidence.** The environment variable.

## SD105: Healthy condition without a healthcheck

- **Configuration.** `api` has
  `depends_on: { db: { condition: service_healthy } }`, but `db` defines no
  healthcheck (or disables it).
- **Runtime symptom.** `docker compose up` fails at once, without waiting:
  `dependency failed to start: container <db> has no healthcheck configured`,
  and `api` is created but never started.
- **Why Compose accepts it.** `docker compose config` does not check it; only
  `up` does. Verified with Compose v5.6.1.
- **Detection.** The rule fires for a `service_healthy` condition on a target
  whose Compose healthcheck is missing or disabled.
- **Severity.** Warning, because the target's image may define its own
  `HEALTHCHECK`, which the Compose configuration does not show.
- **Evidence.** The `depends_on` condition, plus the target's `healthcheck`
  (`(none)`).

## PostgreSQL scenarios (SD106-SD108)

These rules model the official `postgres` image. On first start, with an empty
data directory, its entrypoint creates the superuser `POSTGRES_USER` (default
`postgres`) with the password `POSTGRES_PASSWORD`, and the database
`POSTGRES_DB` (default: the user name). **These variables are ignored once the
data directory is initialized.** A configuration that matches can therefore
still fail when an existing volume was created with other values, and one that
does not match can still work. The live checks (`validate --live`) detect the
runtime failure from the server's own log messages.

A client is a service with a connection URL to a PostgreSQL service, or a
`<P>_HOST` variable naming one, together with optional `<P>_USER`,
`<P>_PASSWORD` (or `_PASS`, `_PASSWD`, `_PWD`) and `<P>_NAME` (or `_DB`,
`_DATABASE`, `_DBNAME`) variables, for example `DB_HOST`, `DB_USER`,
`DB_PASSWORD`, `DB_NAME`. If a variable has several URLs, each has its own user
and database, and their passwords are not compared.

SD106 to SD108 only judge the official `postgres` image. A service with a
`build`, another image named `postgres` (such as `supabase/postgres`), or its own
entrypoint or program may create other users and databases. So may files in
`/docker-entrypoint-initdb.d/`. A login that does not match such a service is
listed as one that couldn't be checked (`customized_postgres`), except for a
wrong password next to init scripts, which rarely change it. A user or database
given with `POSTGRES_USER_FILE` or `POSTGRES_DB_FILE` is unknown and not compared.

### Comparing passwords without seeing them

Discovery gives each secret value an **equality label** before redaction
(`Service.secret_labels`): the password in a connection URL, or the whole
value of a sensitive variable. Equal values anywhere in the project share a
label (`secret-1`, `secret-2`, ...). Only the labels are stored, never the
values or hashes of them, so they reveal which credentials are equal and
nothing else. Empty values and `*_FILE` paths get no label.

## SD106: Credential mismatch

- **Configuration.** `api` has `DATABASE_URL=postgres://app:<A>@db:5432/app`,
  and `db` has `POSTGRES_USER=app` and `POSTGRES_PASSWORD=<B>`.
- **Runtime symptom.** The connection is refused with
  `FATAL: password authentication failed for user "app"`.
- **Why Compose accepts it.** Compose does not know the two values are related.
- **Detection.** For each client, if its user differs from the user the server
  creates, the rule reports a **warning** (an earlier setup may have created that
  user) and does not compare passwords, which would be meaningless. Otherwise,
  if the client's password label differs from the label of the server's
  `POSTGRES_PASSWORD`, it reports an **error**, or a **warning** if the client's
  user is unknown. URLs are decoded first, so `%40` equals `@`.
- **Evidence.** Both equality labels (`services.api.secret_labels.DATABASE_URL`
  and `services.db.secret_labels.POSTGRES_PASSWORD`), or both user settings.
- **Limits.** No comparison when the server uses `POSTGRES_PASSWORD_FILE`
  (the file contents are not read) or sets `POSTGRES_HOST_AUTH_METHOD` (its
  value is redacted, because the key contains "auth", so `trust` cannot be
  told apart from a password method). A user given in a URL without a password
  is redacted as a possible token, so it is treated as unknown.

## SD107: No superuser password

- **Configuration.** `db` runs `postgres` with `POSTGRES_PASSWORD` interpolated
  from a variable that is not set, so it is empty.
- **Runtime symptom.** With an empty data directory, the container exits:
  "Database is uninitialized and superuser password is not specified."
- **Why Compose accepts it.** An empty or missing variable is valid Compose.
- **Detection.** An official `postgres` image (by name) where
  `POSTGRES_PASSWORD` is missing or empty, and neither `POSTGRES_PASSWORD_FILE`
  nor `POSTGRES_HOST_AUTH_METHOD` is set.
- **Severity.** Warning: an already-initialized data volume starts without it.
- **Evidence.** The empty `POSTGRES_PASSWORD` (shown as `""`; empty values are
  not secrets and are not redacted), or the environment without it.

## SD108: Database name mismatch

- **Configuration.** `api` connects to `postgres://app:...@db:5432/orders`,
  but `db` has `POSTGRES_DB=app`.
- **Runtime symptom.** `FATAL: database "orders" does not exist`.
- **Why Compose accepts it.** The names are opaque strings to Compose.
- **Detection.** A client's database (URL path or `<P>_NAME` variable) differs
  from the database the server creates. Skipped when the user is also unknown
  (SD106 reports that).
  The built-in databases `postgres` and `template1` always exist.
- **Severity.** Warning: an earlier setup may have created more databases.
- **Evidence.** The client's database setting, and the server's `POSTGRES_DB`
  (or its environment, when the default applies).

## SD109: The same host port twice

- **Configuration.** Two services publish the same port on the host, for example
  `3306:3306` and `127.0.0.1:3306:3306`.
- **Runtime symptom.** The second container is created but does not start:
  `Bind for 0.0.0.0:3306 failed: port is already allocated`.
- **Detection.** The same port, protocol and an address that overlaps: no address
  means all of them. Not reported: TCP next to UDP, two different addresses, an
  IPv6 address next to none, a range Docker chooses from (`8000-8010:80`),
  services with `scale: 0`, behind an inactive profile or on another network
  mode, and jobs that another service waits for to finish.
- **Severity.** Warning: you may start only one of the two.
- **Evidence.** The port of each service.

## SD110: Quotes in a value

- **Configuration.** A list entry such as `- PORT="8080"`. Compose keeps the quotes.
- **Runtime symptom.** The program receives `"8080"` with the quotes, and cannot
  read the number or connect to the address.
- **Detection.** The whole value is in quotes, and is an address, a number or a
  boolean. Other text is not reported, because the quotes can be meant, can be the
  same on both sides (a password) or are removed by a start script (`JAVA_OPTS`).
- **Severity.** Warning, because a program may remove them.
- **Evidence.** The variable.

## SD111: `$$NAME` in a health check without a shell

- **Configuration.** `test: ["CMD", "sqlcmd", "-P", "$$SA_PASSWORD"]`.
- **Runtime symptom.** Nothing replaces `$SA_PASSWORD`, so the check logs in with
  that text as the password, and the service stays unhealthy.
- **Detection.** The test is a `CMD` list without a shell or another interpreter
  in it, and the name is a variable of the service. Only such names are kept from
  the test.
- **Severity.** Warning, because some checks succeed anyway (`pg_isready`).
- **Evidence.** The name of the variable.

## SD112: A service in another one's network

- **Configuration.** `cache` has `network_mode: service:vpn`, and has `ports`, or
  another service uses `redis://cache:6379`.
- **Runtime symptom.** With `ports`, Docker does not create the container
  (`conflicting options: port publishing and the container type network mode`). The
  name `cache` does not resolve, also not inside the shared network.
- **Detection.** As above, unless `vpn` has the name as an alias, or the client maps
  it with `extra_hosts`.
- **Severity.** Error.
- **Evidence.** The network mode, and the ports or the variable.

## SD113: PostgreSQL 18 or later with a volume at the old path

- **Configuration.** `db` runs `postgres:18` with a volume at `/var/lib/postgresql/data`,
  as most examples for older versions have it.
- **Runtime symptom.** The container exits, also with an empty volume: "in 18+, these Docker
  images are configured to store database data in a format which is compatible with
  pg_ctlcluster". It lists the path as an "unused mount/volume".
- **Why Compose accepts it.** Compose does not know what an image expects at a path.
- **Detection.** The official image, with 18 or more in its tag, and a volume, bind mount or
  `tmpfs` at that path. Not reported: a tag without a version (`postgres`, `latest`), because
  Docker may have an older one; `PGDATA`, with which the path works; another mount at or below
  `/var/lib/postgresql`; an own build, entrypoint or program; and `scale: 0`.
- **Severity.** Error.
- **Evidence.** The image, and that the path is mounted. Other mounts are not kept.
- **Hint.** `/var/lib/postgresql` is right for a new volume. Data of an older version needs a
  backup and an upgrade, not only another path.

## SD114: No MySQL or MariaDB root password

- **Configuration.** `db` runs `mysql` or `mariadb`, and `MYSQL_ROOT_PASSWORD` is missing, or
  empty because it comes from a variable that is not set. A `MYSQL_USER` with a password is
  not enough.
- **Runtime symptom.** With an empty data directory, the container exits: "Database is
  uninitialized and password option is not specified".
- **Why Compose accepts it.** An empty or missing variable is valid Compose.
- **Detection.** The official image without any of the settings it accepts instead: a
  password, its `_FILE`, a random or an empty one, or for MariaDB a hash. MariaDB reads the
  `MYSQL_` names too, but MySQL does not read the `MARIADB_` ones. Not reported: an own build,
  entrypoint or program (such as a `mysql` client), and `scale: 0`.
- **Severity.** Warning: an already-initialized data volume starts without it.
- **Evidence.** The empty variable, or the environment without it.

## SD115: Rejected login

- **Configuration.** `rabbitmq` creates the user `shop`, but the default in the URL of `orders`
  is `guest`. Its password for `db` also differs from `MYSQL_PASSWORD`.
- **Runtime symptom.** The server refuses the login: "Access denied for user" (MySQL and
  MariaDB) or "invalid credentials" (RabbitMQ).
- **Why Compose accepts it.** Compose does not know that the values are related.
- **Detection.** Clients are found as for PostgreSQL, in `mysql://` and `amqp://` URLs or next to
  a `*_HOST` variable. Passwords are compared by their labels. What the official images create:
  - MySQL and MariaDB: `root`, and `MYSQL_USER` if `MYSQL_PASSWORD` is set too. For MariaDB, the
    `MARIADB_` names win over the `MYSQL_` ones;
  - RabbitMQ: one user. Its name and password are `guest` where they are not set.
- **Severity.** Error for another password, warning for an unknown user, which an earlier setup
  may have created.
- **Evidence.** Both labels, or both user settings.
- **Limits.** Not compared: a client without a user, a password from a file or a hash, a random
  root password, and a root that may not log in from everywhere. RabbitMQ's virtual hosts and
  the databases of MySQL are not checked. A login that does not match is listed as one that
  couldn't be checked (`customized_server`) if the server has its own build, entrypoint or
  program, or its own RabbitMQ configuration. For an unknown user, init scripts count too.

## SD116: Wrong port in an app's .env file

- **Configuration.** The app runs outside Docker. Its `.env` has
  `DATABASE_URL=postgres://…@localhost:5432/app`, but Compose publishes `db` on 5433, or not at all.
- **Runtime symptom.** "Connection refused", or a login error from another server on that port.
- **Why Compose accepts it.** It never reads the app's file.
- **Detection.** A local address with a scheme, a name (`REDIS_HOST`) or a usual port that tells
  the kind of server, if the project has such a server and no service publishes the port.
- **Severity.** Warning: the address can be right for a server outside Compose.
- **Not reported.** Random ports and port ranges, a server on the host network or on another address
  than `localhost`, a port that another Compose file publishes, and a server that services in
  Compose use too, unless the file has another address that reaches Compose. The file may then be
  for an app with its own servers.
- **Evidence.** The redacted address, and the ports of the server on the computer.

## SD117: Another password in an app's .env file

- **Configuration.** The app's `.env` logs in to `localhost:5432` as `shop` with another password
  than `POSTGRES_PASSWORD` of the service on that port.
- **Runtime symptom.** "password authentication failed", or "Access denied for user".
- **Why Compose accepts it.** It never reads the app's file.
- **Detection.** The same user, and passwords with different equality labels, for the official
  images of PostgreSQL, MySQL, MariaDB and RabbitMQ.
- **Severity.** Error. Warning if services in Compose use the server too, or if the file is for
  tests, because it may then be for another server.
- **Not reported.** Another user, a server with its own build or command, two services on the same
  port, and a placeholder (`change_me`) in an example or in an unedited copy of one.
- **Limits.** A volume from an earlier start keeps its first password. StackDoctor cannot see that.

For both, a problem counts only if every setup of Compose that the file can belong to has it: see
[architecture.md](architecture.md#1-deterministic-validation-engine).

The fixtures of SD109 to SD115 are in `tests/fixtures/checks/`.
`tests/test_starts_runtime.py` confirms SD109 and SD112 to SD115 on a real Docker.

## Runtime confirmation

`uv run pytest --run-runtime -m runtime` starts every fixture and checks the
runtime symptom. It also runs in the Docker integration workflow on GitHub's
disposable runners. **These tests start deliberately broken containers**, so
the harness (`tests/runtime_harness.py`) isolates every run:

- a unique project name (`sdrt-<fixture>-<random>`), so nothing is shared with
  other projects;
- every network is `internal: true` (no internet or host network access), and
  published host ports are removed;
- every container is labeled `dev.stackdoctor.test=runtime`;
- the PostgreSQL image is pinned by digest;
- `docker compose down --volumes --remove-orphans` always runs at the end;
- every command has a timeout.

The fixtures' `api` image (`example/api:1.0`) does not exist. The harness
replaces it with a client from the same pinned PostgreSQL image that runs
`psql "$DATABASE_URL" -c 'select 1'` once: the connection the real service
would make. A positive control (`tests/fixtures/runtime/control/`) uses the
same client and server, correctly configured, and must connect; it also checks
that the networks really are internal and nothing is published. Observed with
Docker Engine 29.9 and Compose v5.6.1:

| Rule | Fixture | Observed runtime failure |
|---|---|---|
| SD101 | `unknown-host` | `could not translate host name "postgress"` |
| SD102 | `no-shared-network` | `could not translate host name "db"` |
| SD103 | `host-port-internal` | `connection to server at "db" (...), port 5433 failed: Connection refused` |
| SD104 | `localhost-reference` | `connection to server at "localhost" (...), port 5432 failed: Connection refused` |
| SD105 | `healthy-without-healthcheck` | `dependency failed to start: container ... has no healthcheck configured` |
| SD106 | `credential-mismatch` | `FATAL:  password authentication failed for user "app"` |
| SD107 | `postgres-no-password` | `db` exits: `Database is uninitialized and superuser password is not specified` |
| SD108 | `database-mismatch` | `FATAL:  database "orders" does not exist` |

## Live confirmation

Six scenarios are also detected **live**, by `validate --live --probe` on the
running project: SD101 and SD102 as SD205 (the name does not resolve), SD103
as SD206 (nothing listens on that port), SD106 as SD208 (PostgreSQL logs
`password authentication failed`), SD107 as SD201 (the database exited), and
SD108 as SD209. `tests/test_live_runtime.py` checks this agreement on the
running fixtures; see [`live-checks.md`](live-checks.md).

## Not covered yet

- **Reverse proxy upstreams** need proxy configuration files, which are not
  part of `docker compose config` output.
- **A published host port used by two services** (`docker compose config`
  accepts it) is a candidate for a later rule.
- **PostgreSQL images other than the official one** (for example Bitnami's,
  which uses `POSTGRESQL_*` variables) are not modeled.
