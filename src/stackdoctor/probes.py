"""Network probes run from inside a project's networks (`validate --live --probe`).

A probe is a short-lived container attached to the networks of the service
whose connections are being checked, so it resolves names the way that service
does. Probes are the only live check that creates anything: a container that is
removed when it exits, which is why they need their own flag. They are
hardened and bounded:

- `--rm`, `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`,
  an unprivileged user (65534), and memory and process limits;
- no environment from the project, no volumes, no published ports;
- a label (`dev.stackdoctor.probe`) and a random name, and `docker rm -f` if the
  probe does not finish in time;
- a digest-pinned busybox image for DNS and TCP checks (downloaded if missing,
  and kept),
  and the database service's own image for `pg_isready` (never pulled);
- host names come from the configuration, which is untrusted: only names that
  look like DNS names are probed, and they are passed to a fixed script as
  arguments, never interpolated into it.

`pg_isready` only asks whether the server accepts connections; it sends no
credentials. No probe logs in anywhere.
"""

import contextlib
import re
import secrets
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from stackdoctor.discovery import ComposeRunner, RunResult

# busybox:1.37 (multi-arch index), looked up with
# `docker buildx imagetools inspect busybox:1.37`.
BUSYBOX_IMAGE = (
    "busybox:1.37@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
)
PROBE_LABEL = "dev.stackdoctor.probe"
MAX_PROBE_CONTAINERS = 20
PROBE_TIMEOUT_SECONDS = 60.0
REMOVE_TIMEOUT_SECONDS = 10.0

HARDENING = (
    "--rm",
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--user",
    "65534:65534",
    "--memory",
    "32m",
    "--pids-limit",
    "32",
    "--label",
    f"{PROBE_LABEL}=1",
)

# Arguments come in pairs: a host and a port ("-" for none). The script is fixed.
# busybox nslookup exits 1 when any search-domain variant of a name fails, even
# if the name itself resolved (hosts with a DNS search domain, such as cloud
# VMs, copy it into containers). So the absolute name ("db.") is tried first,
# and the plain name, which goes through the search list, only as a fallback.
# Without an answer in 5 seconds, nothing is known about the name: either nslookup
# says "timed out", or `timeout` stops it first and ends with 143 (busybox) or 124.
DNS_TCP_SCRIPT = (
    'while [ "$#" -ge 2 ]; do h="$1"; p="$2"; shift 2; '
    'o="$(timeout 5 nslookup "$h." 2>&1)"; a="$?"; b=0; '
    'if [ "$a" != 0 ]; then o="$o$(timeout 5 nslookup "$h" 2>&1)"; b="$?"; fi; '
    'if [ "$a" -ge 124 ] || [ "$b" -ge 124 ]; then o="timed out"; fi; '
    'case "$b:$o" in 0:*) echo "dns $h ok"; '
    'if [ "$p" != "-" ]; then '
    'if nc -z -w 3 "$h" "$p" >/dev/null 2>&1; then echo "tcp $h $p open"; '
    'else echo "tcp $h $p fail"; fi; fi;; '
    '*"timed out"*) echo "dns $h timeout";; '
    '*) echo "dns $h fail";; esac; done'
)

_PROBE_HOST = re.compile(r"^[a-z0-9_](?:[a-z0-9_.\-]{0,251}[a-z0-9_])?$")
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,62}")
_NETWORK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]*")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/:@]*")
_DNS_LINE = re.compile(r"^dns (?P<host>\S+) (?P<result>ok|fail|timeout)$")
_TCP_LINE = re.compile(r"^tcp (?P<host>\S+) (?P<port>\d{1,5}) (?P<result>open|fail)$")

PgResult = Literal["accepting", "rejecting", "no_response", "no_attempt", "unknown", "timeout"]
_PG_ISREADY_CODES: dict[int, PgResult] = {
    0: "accepting",
    1: "rejecting",
    2: "no_response",
    3: "no_attempt",
}


@dataclass(frozen=True)
class Target:
    host: str
    port: int | None


def can_probe(host: str) -> bool:
    """Only plain DNS names are probed (never options, paths or shell syntax)."""
    return bool(_PROBE_HOST.match(host))


def can_join(network: str) -> bool:
    """Not `host`, `none` or `container:<id>`: a probe must stay isolated."""
    return bool(_NETWORK.fullmatch(network)) and network not in ("host", "none")


def is_image_name(image: str) -> bool:
    """Whether Docker cannot read the image name as one of its options."""
    return bool(_IMAGE.fullmatch(image))


def dns_tcp_command(name: str, networks: Sequence[str], targets: Sequence[Target]) -> list[str]:
    args = ["docker", "run", "--name", name, "--pull", "missing", *HARDENING]
    for network in networks:
        args += ["--network", network]
    args += [BUSYBOX_IMAGE, "sh", "-c", DNS_TCP_SCRIPT, "sh"]
    for target in targets:
        args += [target.host, str(target.port) if target.port is not None else "-"]
    return args


def pg_isready_command(
    name: str,
    networks: Sequence[str],
    image: str,
    host: str,
    port: int,
    *,
    user: str | None = None,
    database: str | None = None,
) -> list[str]:
    """Ask whether the server accepts connections.

    Without a user and database that exist, the server may log an error, which
    the next run would report.
    """
    args = ["docker", "run", "--name", name, "--pull", "never", *HARDENING]
    for network in networks:
        args += ["--network", network]
    names = [("-U", user), ("-d", database)]
    return [
        *args,
        "--entrypoint",
        "pg_isready",
        image,
        "-h",
        host,
        "-p",
        str(port),
        "-t",
        "3",
        "-q",
        *(arg for flag, value in names if is_plain_name(value) for arg in (flag, str(value))),
    ]


def is_plain_name(value: str | None) -> bool:
    """Whether a user or database name cannot be an option or a connection string."""
    return bool(value and _PLAIN_NAME.fullmatch(value))


def parse_dns_tcp(stdout: str, targets: Sequence[Target]) -> list[dict[str, Any]]:
    """One result per requested target. Lines that do not match are ignored."""
    dns: dict[str, str] = {}
    tcp: dict[tuple[str, int], str] = {}
    for line in stdout.splitlines():
        if match := _DNS_LINE.match(line.strip()):
            dns[match["host"]] = match["result"]
        elif match := _TCP_LINE.match(line.strip()):
            tcp[(match["host"], int(match["port"]))] = match["result"]
    return [
        {
            "host": target.host,
            "port": target.port,
            "dns": dns.get(target.host, "unknown"),
            "tcp": tcp.get((target.host, target.port), "unknown")
            if target.port is not None and dns.get(target.host) == "ok"
            else None,
        }
        for target in targets
    ]


def pg_result(returncode: int) -> PgResult:
    return _PG_ISREADY_CODES.get(returncode, "unknown")


def run_probe(
    runner: ComposeRunner, args: list[str], name: str, *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> RunResult | None:
    """Run a probe container; return its result, or None on timeout.

    After a timeout or an interruption (Ctrl-C) the container is force-removed,
    so nothing is left behind.
    """
    try:
        return runner(args, cwd=Path.cwd(), timeout=timeout)
    except BaseException as error:
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            runner(["docker", "rm", "-f", name], cwd=Path.cwd(), timeout=REMOVE_TIMEOUT_SECONDS)
        if isinstance(error, subprocess.TimeoutExpired):
            return None
        raise


def probe_name() -> str:
    return f"sdprobe-{secrets.token_hex(6)}"
