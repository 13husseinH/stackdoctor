"""Say how much of a project was checked, and what was not.

"No problems found" must not hide a gap. Connections that could not be judged
are listed one by one (`stackdoctor.references`); this module covers the rest:
the number of connections checked, and notices about parts of the project that
were not looked at. Notices are not problems and never affect the exit code.
"""

from collections.abc import Iterator

from stackdoctor.models import Checked, ComposeProject, Notice, ValidationReport
from stackdoctor.postgres import unjudged_servers
from stackdoctor.references import checked_connections

# Names shown in a message. The notice itself carries all of them.
MAX_NAMES = 10


def checked(
    project: ComposeProject, *, env_files: tuple[str, ...] = (), env_addresses: int = 0
) -> Checked:
    """How many services and connections were checked."""
    return Checked(
        services=len(project.services),
        connections=checked_connections(project),
        env_files=env_files,
        env_addresses=env_addresses,
    )


def notices(project: ComposeProject, *, judged: int) -> tuple[Notice, ...]:
    """What was not checked. ``judged`` is the number of connections that are listed as
    unchecked, or that were checked in `.env` files."""
    return tuple(_notices(project, judged))


def format_checked(value: Checked) -> str:
    """For example ``3 services, 1 connection``."""
    text = f"{_count(value.services, 'service')}, {_count(value.connections, 'connection')}"
    if value.env_files:
        addresses = f"{value.env_addresses} address{'' if value.env_addresses == 1 else 'es'}"
        text += f", {addresses} in {_count(len(value.env_files), '.env file')}"
    return text


def format_env_files(value: Checked) -> str | None:
    """Which `.env` files of apps were read."""
    return f"Read: {_list(value.env_files)}" if value.env_files else None


# Notices about a live check that was asked for and could not be done.
GAP_NOTICES = ("probe_failed", "log_unreadable", "remote_docker")


def has_gaps(report: ValidationReport) -> bool:
    """Whether a live check that was asked for could not be done."""
    live = report.live
    return live is not None and (
        live.status != "checked"
        or not live.complete
        or bool(live.probe_errors)
        or any(notice.kind in GAP_NOTICES for notice in report.notices)
    )


def format_live(report: ValidationReport) -> str | None:
    """What the live checks did, in one or two sentences."""
    summary = report.live
    if summary is None:
        return None
    if summary.status == "unavailable":
        return f"Live: the live checks could not run: {summary.reason}"
    if summary.status == "not_running":
        return (
            "Live: no containers of this project exist, so no live checks ran. Start it with "
            f'docker compose up -d. If it runs under another name than "{report.project}", set '
            "COMPOSE_PROJECT_NAME (docker compose ls shows the names)."
        )
    parts = [
        f"{_count(summary.containers, 'container')} inspected",
        _count(summary.host_checks, "host port check"),
    ]
    if summary.logs:
        parts.append(f"{_count(summary.logs, 'PostgreSQL log')} read")
    if summary.probes or summary.probe_errors:
        parts.append(_count(summary.probes, "probe"))
    if summary.probe_errors:
        parts.append(f"{summary.probe_errors} probe(s) could not run")
    suffix = "" if summary.complete else " (stopped early: time budget or check limit reached)"
    return f"Live: {', '.join(parts)}{suffix}."


def _notices(project: ComposeProject, judged: int) -> Iterator[Notice]:
    if not project.services:
        yield Notice(
            kind="no_services",
            message="The project has no active services, so "
            + ("only .env files were checked." if judged else "nothing was checked."),
        )
    elif not judged and not checked_connections(project):
        yield Notice(
            kind="no_connections",
            message="No connection between services was found in the variables StackDoctor reads "
            "(URLs, connection strings, and names such as DB_HOST), so none was checked.",
        )
    if project.inactive_profiles:
        names = project.inactive_profiles
        yield Notice(
            kind="inactive_profiles",
            message=f"Services behind inactive profiles were not checked: {_list(names)}. "
            "To check them too, add them to COMPOSE_PROFILES.",
            names=names,
        )
    servers = unjudged_servers(project)
    if servers:
        yield Notice(
            kind="customized_postgres",
            message=f"No password is set for {_list(servers)}. That was not judged, because "
            "StackDoctor only knows the official postgres image.",
            names=servers,
        )
    parts = [
        _count(number, noun)
        for number, noun in ((project.jobs, "job"), (project.pre_start_steps, "pre_start step"))
        if number
    ]
    if parts:
        was = "was" if project.jobs + project.pre_start_steps == 1 else "were"
        yield Notice(
            kind="unread_containers",
            message=f"{' and '.join(parts)} {was} not checked: StackDoctor does not read them yet.",
        )
    if project.unset_variables or project.unnamed_unset_variables:
        yield _unset_variables(project)


def _unset_variables(project: ComposeProject) -> Notice:
    names = project.unset_variables
    unnamed = project.unnamed_unset_variables
    sentences = []
    if names:
        sentences.append(
            f"{_count(len(names), 'variable')} {'is' if len(names) == 1 else 'are'} not set, so "
            f"Compose used an empty value: {_list(names)}."
        )
    if unnamed:
        subject = f"{unnamed} {'more ' if names else ''}unset name{'' if unnamed == 1 else 's'}"
        sentences.append(
            f"{subject} may be part of a password with a $ in it, so "
            f"{'it is' if unnamed == 1 else 'they are'} not shown. "
            "In a Compose file, write $$ for a $."
        )
    return Notice(kind="unset_variables", message=" ".join(sentences), names=names)


def _list(names: tuple[str, ...]) -> str:
    more = len(names) - MAX_NAMES
    return ", ".join(names[:MAX_NAMES]) + (f" and {more} more" if more > 0 else "")


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"
