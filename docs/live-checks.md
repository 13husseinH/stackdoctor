# Live checks

`stackdoctor validate --live` checks a **running** Compose project, in addition
to its configuration. It is opt-in and **read-only**: StackDoctor lists and
inspects the project's containers, reads the newest log lines of PostgreSQL
containers for known errors and of stopped containers for their last error, and opens TCP connections to the ports they
publish on the host. It never starts, stops, changes or executes anything in
the project's containers, and it never reads a container's environment.

`--probe` (only with `--live`) adds checks from **inside** the project's
networks. It is the one option that creates something: short-lived, hardened
probe containers that are removed when they finish. If the `busybox` image they
use is missing, Docker downloads it from Docker Hub and keeps it (see
[Probes](#probes)).

```bash
stackdoctor validate --live                  # project in the current directory
stackdoctor validate --live --probe          # also check names, ports and PostgreSQL from inside
stackdoctor validate --live --json           # with all evidence
stackdoctor validate --live --live-timeout 30
```

The MCP tool `inspect_compose_runtime` runs the same checks for agents. It runs
probes only if the server was started with `stackdoctor mcp --allow-probes`;
a client cannot turn them on.

## What is collected

| Evidence item | Source | Collected with | Data |
|---|---|---|---|
| `inspect:<service>` | `container_inspect` | `docker ps` (IDs only) and `docker inspect --format <template>` | status, exit code, OOM-killed flag, restart count, health status, whether it is still starting, why Docker could not start it, whether a shared network is still there, network names, published ports; for `stackdoctor why` also when it was created and the ports that its image names |
| `host:<service>:<port>` | `host_probe` | a TCP connection from the host (`docker context inspect` first says where Docker runs) | address, port, container port, result, time taken |
| `log:<service>` | `container_log` | `docker logs --timestamps --tail 500` of PostgreSQL containers | lines read; per known error: kind, the user/role/database name, count, last time, whether that is recent and whether a service is configured to use the name |
| `error:<service>` | `container_log` | `docker logs --timestamps --tail 100` of containers that stopped with an error | the last line that says what went wrong, redacted |
| `probe:<service>` | `network_probe` | a busybox probe on the service's networks (`--probe`) | networks; per host: DNS result, TCP result |
| `pg:<service>:<db>:<port>` | `network_probe` | `pg_isready` on the service's networks (`--probe`) | host, port, result |

**The last error of a stopped container** is one line of its log, chosen by fixed
words such as `error`, `fatal` or `not found`. It is untrusted text, shown as a
quote and never interpreted. Secrets in it are hidden: the values in the Compose
configuration that have a telling name or form, everything with the form of a secret, text in quotes after a
word such as `password`, and long random text. Terminal codes are removed and the
line is cut at 300 characters. Of a secret that is not in the configuration and
looks like ordinary text, StackDoctor cannot know that it is one. Only the
`validate --live` command and the GitHub Action, which runs it, show this line. The
MCP tool does not, because its results go to the AI app that asked. For the
same reason it gets only the kind of reason why Docker could not start a container
(such as `port is already allocated`), and the command line gets all of it.

**PostgreSQL logs** are untrusted data too. Only three fixed PostgreSQL messages are
recognized (`password authentication failed for user "..."`,
`database "..." does not exist`, `role "..." does not exist`). Of each, only the
kind, the quoted name, a count and the time are kept. A client chooses the name
it logs in with, so a name that does not look like one is shown as
`[name hidden]`, and so is every unknown name if a service's URL has a hidden
user. The message must be the line itself: text in a logged SQL statement does
not count. No other part of these lines is stored, shown or passed on.

These messages are an **error** only if they are less than 15 minutes old and
about a name that a service is configured to use. Otherwise they are a warning:
the problem may already be fixed, or another program causes them. A health check
that runs `pg_isready` without `-U` and `-d` is a common one.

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
service has several replicas, one is checked and a note says so. Another note
names the services that are not running, except a finished job that another
service waits for (`service_completed_successfully`). A container that was created
but never started is a finding only if there is a cause: Docker refused to start it,
or a service it waits for failed. Otherwise it may still be coming up, or nobody
asked for it.

**Host checks.** For each running container, every TCP port it publishes is
checked from the host: StackDoctor connects, waits up to one second without
sending anything, and closes the connection. Docker's port proxy accepts a host
connection even when nothing listens inside the container, then closes it at
once. So a connection that is closed immediately counts as `closed`, and one
that stays open (most servers wait for the client) or sends a greeting counts
as `open`. Ports bound to all interfaces are checked on `127.0.0.1` (or `::1`).
Docker lists such a port for IPv4 and IPv6; it is checked once.

**Starting services.** If the target's health check still reports `starting`, or
it has no health check and started less than 30 seconds ago, SD206 and SD207 are
warnings that say so.

## Probes

With `--probe`, StackDoctor checks each service's connections the way that
service sees the network: a probe container joins the service's networks and
checks each host the service's environment names (another service, or a name
that matches none, such as a typo).

Connections that `validate` lists as "couldn't check" are not probed, because
the probe would report failures that are not real: it does not have the
service's `extra_hosts`, for example. The one exception is a clear connection
from a service on an `external` network. If the probe gets a DNS answer, the
connection counts as checked and leaves the list; a name that does not resolve
is an SD205 error.

- **DNS and TCP:** a pinned `busybox` image (`--pull missing`) runs
  `nslookup <host>.` (the absolute name; the plain `<host>` through the DNS
  search list as a fallback) and, if a port is known, `nc -z <host> <port>`.
  The absolute name comes first because busybox `nslookup` fails when any
  search-domain variant fails, even after the name itself resolved. A lookup that takes
  more than 5 seconds says nothing about the name: it is a note, not a finding.
- **PostgreSQL readiness:** the database service's own image (`--pull never`)
  runs `pg_isready -h <host> -p <port>`, with the configured user and database
  name so that the server does not log an unknown one. It only asks whether the server
  accepts connections; **no credentials are sent and nothing logs in.**

Every probe container is hardened: `--rm`, `--read-only`, `--cap-drop ALL`,
`--security-opt no-new-privileges`, user 65534, 32 MB of memory and 32
processes, no environment, volumes or published ports, a random name and the
label `dev.stackdoctor.probe`. One that does not finish within 60 seconds is
force-removed. At most 20 probe containers run per call.

Host names come from the configuration, which is untrusted: only names that
look like DNS names are probed, and they are passed to a fixed script as
arguments, never interpolated into it. **External hosts (names that match no
service and contain a dot) and IP addresses are never probed**, so probes send
nothing outside the project's networks. (Docker's DNS may still forward a lookup of an unknown single-label
name to the host's resolver, as it would for the service itself.)

Limits: a service with `network_mode` (host, none, or another service's
namespace) is not probed, and neither is `localhost` (a probe has its own).
A probe can only join networks that exist, so the networks of a service that
was never started may not exist yet; such probes count as `probe_errors`, and a
note gives the reason. A service on several networks needs Docker Engine 25 or
later. UDP ports are not tested; only the name is looked up.

## Remote Docker

With a remote `DOCKER_HOST` or context, published ports are not checked, and a note says
so: they are on the other machine. The other checks go through Docker and are not
affected. If StackDoctor itself runs in a container that uses the host's Docker socket, it
cannot tell: ignore SD204 there.

## Projects with the same name

Docker finds the containers by the project's name, which is the folder's name unless you
set another. Two folders called `app` share it, so StackDoctor can report the containers of
the wrong one. Give each project its own `name:`.

## Bounds

- All live checks together have the `--live-timeout` budget (default 60
  seconds). Each Docker command gets the time that is left, and at most
  `--timeout` (default 30 seconds) or, for a probe, 60 seconds. Removing a probe
  that did not finish may take 10 seconds more. At most 50 host checks and 20 probe containers run, and 500 log
  lines are read per PostgreSQL container and 100 per stopped container. When a limit is reached, collection
  stops and the report says so (`live.complete: false`).
- Each TCP connection has a 3 second timeout, plus 1 second of waiting.
- There are no retries.

## Rules

| Rule | Finds | Severity | Evidence |
|---|---|---|---|
| SD201 | A container exited with a non-zero code (or was OOM-killed), is restarting, or is dead, with the last error in its log; or Docker could not start it, with the reason. Also, as a warning: a container was stopped (exit code 130, 137 or 143), as by `docker compose stop`; a container never started because one it waits for failed, or a running service connects to one that has no container, is paused, was never started, or exited with 0. | error (warning) | `inspect:<service>` status, exit code, restart count, start error; `error:<service>` line |
| SD202 | A running container's health check reports `unhealthy` | error | `inspect:<service>` health |
| SD203 | A running container is not attached to a network its configuration lists, so it was probably created from an older configuration | error | the configured networks and the container's networks |
| SD204 | A published port does not accept connections from the host, or closes them at once | warning | `host:<service>:<port>` result |
| SD205 | A host a service connects to does not resolve on that service's networks (`--probe`) | error | `probe:<service>` DNS result |
| SD206 | The host resolves, but nothing accepts connections on the port used (`--probe`) | error (warning while it starts) | `probe:<service>` DNS and TCP results |
| SD207 | PostgreSQL does not accept connections (`pg_isready`; a warning while it starts up) (`--probe`) | error (warning) | `pg:...` result |
| SD208 | PostgreSQL logged `password authentication failed`. If the configured passwords match (no SD106), the data volume was probably initialized with an older password | error (warning if old or not configured) | `log:<service>` event |
| SD209 | PostgreSQL logged `database "..." does not exist` | as for SD208 | `log:<service>` event |
| SD210 | PostgreSQL logged `role "..." does not exist` | as for SD208 | `log:<service>` event |
| SD211 | A container uses the network of another service (`network_mode: service:...`) that was restarted or replaced after it started, so it has no network any more | error | the network mode and `inspect:<service>` shared network |

### Agreement with the configuration rules

`tests/test_live_runtime.py` starts each fault fixture in isolation and checks
that the live checks report what the configuration rules predicted:

| Configuration rule | Live finding |
|---|---|
| SD101 unknown host | SD205 the name does not resolve |
| SD102 no shared network | SD205 the name does not resolve on the client's networks |
| SD103 host port used internally | SD206 nothing listens on that port |
| SD106 credential mismatch | SD208 `password authentication failed` |
| SD107 no superuser password | SD201 the database exited |
| SD108 database name mismatch | SD209 `database "..." does not exist` |

SD104 (`localhost`) and SD105 (healthcheck) have no live counterpart: a probe
has its own localhost, and with SD105 the dependent container never starts.

Live findings count toward `--fail-on` like configuration findings. The
report's `live` field summarizes what was checked: `status` is `checked`,
`not_running` when the project has no containers (then no live check runs and
the exit code depends only on the configuration findings), or `unavailable`
with a `reason` when Docker did not answer. If something could not be checked,
the result reads "No problems found in what could be checked.", and the GitHub
Action shows a warning that does not fail the job.

## Exit codes

`validate --live` uses the same exit codes as `validate`, plus **4** when the
live checks cannot run at all, for example because the Docker daemon is not
running or not reachable. The configuration report is still printed.
