# Live checks

`stackdoctor validate --live` checks a **running** Compose project, in addition
to its configuration. It is opt-in and **read-only**: StackDoctor lists and
inspects the project's containers and opens TCP connections to the ports they
publish on the host. It never starts, stops, changes or executes anything in a
container, and it never reads a container's environment.

```bash
stackdoctor validate --live                  # project in the current directory
stackdoctor validate --live --json           # with all evidence
stackdoctor validate --live --live-timeout 30
```

The MCP tool `inspect_compose_runtime` runs the same checks for agents.

## What is collected

| Evidence item | Source | Collected with | Data |
|---|---|---|---|
| `inspect:<service>` | `container_inspect` | `docker ps` (IDs only) and `docker inspect --format <template>` | status, exit code, OOM-killed flag, restart count, health status, network names, published ports |
| `host:<service>:<port>` | `host_probe` | a TCP connection from the host | address, port, container port, result, time taken |

**Secrets.** `docker inspect` can return a container's full environment
(`Config.Env`) and the output of its health checks, and both can contain
credentials. StackDoctor never asks for them: a Go template
(`stackdoctor.live.INSPECT_TEMPLATE`) makes Docker return only the fields above.
Network settings are reduced to network names, so addresses and endpoint IDs
are not collected either. Docker's error output is redacted and truncated
before it is shown.

**Containers.** Only containers labeled with the project's name are inspected,
and one-off containers (`docker compose run`) are skipped. Containers of
services that are not in the configuration (orphans) are ignored. When a
service has several replicas, the first is used.

**Host checks.** For each running container, every TCP port it publishes is
checked from the host: StackDoctor connects, waits up to one second without
sending anything, and closes the connection. Docker's port proxy accepts a host
connection even when nothing listens inside the container, then closes it at
once. So a connection that is closed immediately counts as `closed`, and one
that stays open (most servers wait for the client) or sends a greeting counts
as `open`. Ports bound to all interfaces are checked on `127.0.0.1` (or `::1`).

## Bounds

- Each Docker command has the `--timeout` limit (default 30 seconds).
- All live checks together have the `--live-timeout` budget (default 60
  seconds), and at most 50 host checks run. When either limit is reached,
  collection stops and the report says so (`live.complete: false`).
- Each TCP connection has a 3 second timeout, plus 1 second of waiting.
- There are no retries.

## Rules

| Rule | Finds | Severity | Evidence |
|---|---|---|---|
| SD201 | A container exited with a non-zero code (or was OOM-killed), is restarting, or is dead. A container that exited with 0 is treated as a finished one-shot job. | error | `inspect:<service>` status, exit code, restart count |
| SD202 | A running container's health check reports `unhealthy` | error | `inspect:<service>` health |
| SD203 | A running container is not attached to a network its configuration lists, so it was probably created from an older configuration | error | the configured networks and the container's networks |
| SD204 | A published port does not accept connections from the host, or closes them at once | warning | `host:<service>:<port>` result |

Live findings count toward `--fail-on` like configuration findings. The
report's `live` field summarizes what was checked: `status` is `checked`, or
`not_running` when the project has no containers (then no live check runs and
the exit code depends only on the configuration findings).

## Exit codes

`validate --live` uses the same exit codes as `validate`, plus **4** when the
live checks cannot run at all, for example because the Docker daemon is not
running or not reachable.
