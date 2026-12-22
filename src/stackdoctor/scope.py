"""Say how much of a project was checked, and what was not.

"No problems found" must not hide a gap. Connections that could not be judged
are listed one by one (`stackdoctor.references`); this module covers the rest:
the number of connections checked, and notices about parts of the project that
were not looked at. Notices are not problems and never affect the exit code.
"""

from collections.abc import Iterator

from stackdoctor.models import Checked, ComposeProject, Notice
from stackdoctor.postgres import unjudged_servers
from stackdoctor.references import checked_connections

# Names shown in a message. The notice itself carries all of them.
MAX_NAMES = 10


def checked(project: ComposeProject) -> Checked:
    """How many services and connections were checked."""
    return Checked(services=len(project.services), connections=checked_connections(project))


def notices(project: ComposeProject, *, unchecked: int) -> tuple[Notice, ...]:
    """What was not checked. ``unchecked`` is the number of listed connections."""
    return tuple(_notices(project, unchecked))


def format_checked(value: Checked) -> str:
    """For example ``3 services, 1 connection``."""
    return f"{_count(value.services, 'service')}, {_count(value.connections, 'connection')}"


def _notices(project: ComposeProject, unchecked: int) -> Iterator[Notice]:
    if not project.services:
        yield Notice(
            kind="no_services",
            message="The project has no active services, so nothing was checked.",
        )
    elif not unchecked and not checked_connections(project):
        yield Notice(
            kind="no_connections",
            message="No connection between services was found in the variables StackDoctor reads "
            "(URLs, and names ending in _HOST, _ADDR or _ADDRESS), so none was checked.",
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
