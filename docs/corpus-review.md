# Real-world corpus review

StackDoctor's `scan` and `validate` were run on every Compose project in
[docker/awesome-compose](https://github.com/docker/awesome-compose) at commit
`503c0dcef31b07fb77b2d4c5556bfafdf86f4f1a` (39 projects, CC0-1.0), with Docker
Compose v5.6.1. The captures and the harness are described in
[`tests/corpus/README.md`](../tests/corpus/README.md). This document records
the result and the review of every finding.

**What this corpus measures.** awesome-compose is a collection of working
samples, so a finding on it is far more likely to be a false positive than a
real problem. It is a good test for crashes and false positives. It cannot
measure missed problems (recall); the [benchmark](benchmark.md) does that, on
projects with known faults. Larger real-world projects are not covered yet.

## Result

| | Count |
|---|---|
| Projects | 39 |
| Services | 81 |
| Dependencies found (declared + inferred) | 39 |
| Host references in environment variables | 13 (all resolve to a service) |
| Crashes | 0 |
| `docker compose config` failures | 0 |
| Findings before the fixes below | 1 (false positive) |
| Findings after the fixes | 0 |
| Connections StackDoctor could not check | 0 |

`expected.json` records findings and unchecked connections, and the check fails
if either changes or if a project can no longer be read.

## Findings reviewed

| Project | Rule | Finding | Verdict | Resolution |
|---|---|---|---|---|
| nginx-aspnet-mysql | SD101 | `ASPNETCORE_URLS=http://+:8000`: unknown host `+` | **False positive.** `ASPNETCORE_URLS` is where the ASP.NET server listens; `+` means all interfaces. | Fixed: variables that configure the service's own listen address (`ASPNETCORE_URLS`, and any variable with `BIND` or `LISTEN` in its name, now also for URLs) are skipped, and hosts that cannot be DNS names or IP addresses (`+`, `*`) are never treated as references. Regression tests in `tests/test_dependencies.py`. |

### PostgreSQL rules (SD106-SD108)

The PostgreSQL rules were added after the first review and checked against the
same corpus. Three projects have a client of a PostgreSQL service; all three
are configured correctly, and none produces a finding (true negatives):

| Project | Client | User / database | Password labels (client, server) |
|---|---|---|---|
| gitea-postgres | `DB_HOST=db:5432` with `DB_USER`, `DB_PASSWD`, `DB_NAME` | match | `secret-1`, `secret-1` |
| nextcloud-postgres | `POSTGRES_HOST=db` with `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | match | `secret-1`, `secret-1` |
| react-rust-postgres | `PG_HOST=db` with `PG_USER`, `PG_PASSWORD`, `PG_DBNAME` | match (`postgres` defaults) | `secret-1`, `secret-1` |

The other PostgreSQL services read their password from `POSTGRES_PASSWORD_FILE`
or have no client in the project, so SD106 has nothing to compare and SD107
does not apply.

## Other problems found

- **Crash on non-ASCII output (fixed).** Generating this review on Windows
  showed that `scan` and `validate` crashed with `UnicodeEncodeError` when a
  configuration value contained characters the output encoding cannot
  represent (for example `→` on a cp1252 console or pipe). The CLI now escapes
  such characters (`→`) instead. Regression test in `tests/test_cli.py`.
- **Sanitizing.** The first capture attempts showed that real projects put
  secrets in places pattern matching cannot recognize (a password passed as
  `sqlcmd -P <password>` in a healthcheck), and put host paths outside the
  project directory (`~/minecraft_data`). The capture script handles both and
  refuses to write a capture that still contains either.

## Per-project results

All 39 projects were discovered and validated without errors. Dependencies are
`depends_on`, `links` and `network_mode` entries (declared) and environment
variables naming a service (inferred).

| Project | Services | Dependencies (declared / inferred) | Host references | Findings |
|---|---|---|---|---|
| angular | 1 | 0 / 0 | none | 0 |
| apache-php | 1 | 0 / 0 | none | 0 |
| aspnet-mssql | 2 | 0 / 0 | none | 0 |
| django | 1 | 0 / 0 | none | 0 |
| elasticsearch-logstash-kibana | 3 | 2 / 0 | none | 0 |
| fastapi | 1 | 0 / 0 | none | 0 |
| flask | 1 | 0 / 0 | none | 0 |
| flask-redis | 2 | 1 / 0 | none | 0 |
| gitea-postgres | 2 | 0 / 1 | `DB_HOST` → db | 0 |
| minecraft | 1 | 0 / 0 | none | 0 |
| nextcloud-postgres | 2 | 0 / 1 | `POSTGRES_HOST` → db | 0 |
| nextcloud-redis-mariadb | 3 | 0 / 2 | `MYSQL_HOST` → db, `REDIS_HOST` → redis | 0 |
| nginx-aspnet-mysql | 3 | 2 / 0 | none | 0 |
| nginx-flask-mongo | 3 | 2 / 1 | `FLASK_SERVER_ADDR` → backend | 0 |
| nginx-flask-mysql | 3 | 2 / 0 | none | 0 |
| nginx-golang | 2 | 1 / 0 | none | 0 |
| nginx-golang-mysql | 3 | 2 / 0 | none | 0 |
| nginx-golang-postgres | 3 | 2 / 0 | none | 0 |
| nginx-nodejs-redis | 4 | 2 / 0 | none | 0 |
| nginx-wsgi-flask | 2 | 1 / 1 | `FLASK_SERVER_ADDR` → flask-app | 0 |
| pihole-cloudflared-DoH | 2 | 1 / 0 | none | 0 |
| plex | 1 | 0 / 0 | none | 0 |
| portainer | 1 | 0 / 0 | none | 0 |
| postgresql-pgadmin | 2 | 0 / 0 | none | 0 |
| prometheus-grafana | 2 | 0 / 0 | none | 0 |
| react-express-mongodb | 3 | 2 / 0 | none | 0 |
| react-express-mysql | 3 | 2 / 1 | `DATABASE_HOST` → db | 0 |
| react-java-mysql | 3 | 2 / 1 | `MYSQL_HOST` → db | 0 |
| react-nginx | 1 | 0 / 0 | none | 0 |
| react-rust-postgres | 3 | 1 / 1 | `PG_HOST` → db | 0 |
| sparkjava | 1 | 0 / 0 | none | 0 |
| sparkjava-mysql | 2 | 0 / 0 | none | 0 |
| spring-postgres | 2 | 0 / 0 | none | 0 |
| traefik-golang | 2 | 1 / 0 | none | 0 |
| vuejs | 1 | 0 / 0 | none | 0 |
| wasmedge-kafka-mysql | 3 | 0 / 2 | `DATABASE_URL` → db, `KAFKA_URL` → redpanda | 0 |
| wasmedge-mysql-nginx | 3 | 0 / 1 | `DATABASE_URL` → db | 0 |
| wireguard | 1 | 0 / 0 | none | 0 |
| wordpress-mysql | 2 | 0 / 1 | `WORDPRESS_DB_HOST` → db | 0 |

## Reproducing

```bash
uv run python scripts/corpus.py fetch
uv run python scripts/corpus.py run
```

`run` exits 1 if any project crashes or its findings differ from the
committed `expected.json`.
