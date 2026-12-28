"""MySQL and MariaDB configuration rule (SD114).

On its first start, with an empty data directory, the official image needs to be told what
to do about the password of root. MariaDB also reads the names that MySQL uses, but not the
other way round.
"""

import re
from collections.abc import Iterable

from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, Finding, Service, Severity

# The official images, also through a mirror of Docker Hub.
_OFFICIAL_IMAGE = re.compile(r"^(?:docker\.io/|(?:.+/)?library/)?(mysql|mariadb)(?:[:@]|$)")
_MYSQL_SETTINGS = (
    "MYSQL_ROOT_PASSWORD",
    "MYSQL_ROOT_PASSWORD_FILE",
    "MYSQL_ALLOW_EMPTY_PASSWORD",
    "MYSQL_RANDOM_ROOT_PASSWORD",
)
_SETTINGS = {
    "mysql": _MYSQL_SETTINGS,
    "mariadb": (
        "MARIADB_ROOT_PASSWORD",
        "MARIADB_ROOT_PASSWORD_FILE",
        "MARIADB_ROOT_PASSWORD_HASH",
        "MARIADB_ROOT_PASSWORD_HASH_FILE",
        "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD",
        "MARIADB_RANDOM_ROOT_PASSWORD",
        *_MYSQL_SETTINGS,
    ),
}


def missing_root_password(project: ComposeProject) -> Iterable[Finding]:
    """SD114: the mysql or mariadb image has no root password and no alternative."""
    for service in project.services:
        image = _OFFICIAL_IMAGE.match(service.image or "")
        if image is None or service.has_build or service.runs_other_program or service.scale == 0:
            continue
        settings = _SETTINGS[image[1]]
        if any(service.environment.get(name) for name in settings):
            continue
        yield _finding(project, service, image[1], settings)


def _finding(
    project: ComposeProject, service: Service, image: str, settings: tuple[str, ...]
) -> Finding:
    passwords = [name for name in settings if name.endswith("_ROOT_PASSWORD")]
    declared = [name for name in passwords if name in service.environment]
    variable = declared[0] if declared else passwords[0]
    empty = service.environment.get(variable) == ""
    path = ("environment", variable) if declared else ("environment",)
    return Finding(
        rule_id="SD114",
        severity=Severity.WARNING,
        title=f"{service.name} has {'an empty' if empty else 'no'} root password",
        message=(
            f"{variable} is {'empty' if empty else 'not set'} on {service.name}. With an empty "
            f'data directory, the {image} image stops ("password option is not specified"). An '
            "already-initialized data volume still starts."
        ),
        service=service.name,
        hint=(
            f"Set {variable} (check that the variable it is interpolated from is set), or use "
            f"{variable}_FILE."
        ),
        evidence=(make_evidence(project, "services", service.name, *path),),
    )
