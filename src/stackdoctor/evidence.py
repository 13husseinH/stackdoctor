"""Evidence references: pointers from findings to collected data.

Every finding must cite evidence, and every citation must resolve. Rules
create references with `make_evidence`, which resolves the path and records
the value it found. Tests resolve every reference again independently, with
`resolve_evidence`, so a rule cannot cite data that does not exist.

A resolvable reference shows that the cited data exists and says what it
says; it does not by itself prove the finding's conclusion.
"""

import json
from typing import Any

from stackdoctor.models import ComposeProject, EvidenceRef


class EvidenceError(LookupError):
    """An evidence path does not resolve in the project."""


def resolve_evidence(project: ComposeProject, path: tuple[str | int, ...]) -> Any:
    """Return the value at ``path`` in the project, keyed the way Compose is.

    Services, their ``depends_on`` entries and top-level networks are addressed
    by name; lists (such as ``ports``) by index.

    Raises:
        EvidenceError: if any part of the path does not exist.
    """
    node: Any = _keyed(project)
    for depth, segment in enumerate(path):
        by_key = isinstance(node, dict) and isinstance(segment, str) and segment in node
        by_index = isinstance(node, list) and isinstance(segment, int) and 0 <= segment < len(node)
        if not (by_key or by_index):
            where = format_path(path[: depth + 1])
            raise EvidenceError(f"Evidence path does not resolve: {where}")
        node = node[segment]
    return node


def make_evidence(project: ComposeProject, *path: str | int) -> EvidenceRef:
    """Create a reference to ``path``, recording the value found there."""
    return EvidenceRef(path=path, excerpt=format_value(resolve_evidence(project, path)))


def format_value(value: Any) -> str:
    """Render an evidence value as text, the same way every time."""
    if value is None:
        return "(none)"
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ", ".join(value) if value else "(empty)"
    return json.dumps(value, sort_keys=True)


def format_path(path: tuple[str | int, ...]) -> str:
    """Render a path for people, for example ``services.api.ports[0]``."""
    text = ""
    for segment in path:
        text += f"[{segment}]" if isinstance(segment, int) else f".{segment}"
    return text.lstrip(".")


def _keyed(project: ComposeProject) -> dict[str, Any]:
    data = project.model_dump(mode="json")
    services: dict[str, Any] = {}
    for service in data["services"]:
        service["depends_on"] = {entry["service"]: entry for entry in service["depends_on"]}
        services[service["name"]] = service
    return {
        "name": data["name"],
        "services": services,
        "networks": {network["name"]: network for network in data["networks"]},
    }
