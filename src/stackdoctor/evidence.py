"""Evidence: collected data items, and references from findings to them.

Every finding must cite evidence, and every citation must resolve. Collected
data is wrapped in an `EvidenceItem` (the Compose configuration is the item
``config``; live checks add more). Rules create references with
`make_evidence` (into the configuration) or `make_item_evidence` (into any
item); both resolve the path first and record the value found there.
`check_report` resolves every reference in a report again, independently, so
a report cannot cite data that does not exist or says something else.

A resolvable reference shows that the cited data exists and says what it
says; it does not by itself prove the finding's conclusion.
"""

import json
from collections.abc import Mapping
from typing import Any

from stackdoctor.models import (
    CONFIG_EVIDENCE_ID,
    ComposeProject,
    EvidenceItem,
    EvidenceRef,
    Finding,
    UncheckedConnection,
    ValidationReport,
)


class EvidenceError(LookupError):
    """An evidence reference does not resolve, or does not match its excerpt."""


def config_item(project: ComposeProject) -> EvidenceItem:
    """The discovered Compose configuration as an evidence item.

    Services (inactive ones apart), their ``depends_on`` entries and top-level
    networks are keyed by name, the way Compose itself keys them; lists (such as
    ``ports``) are addressed by index.
    """
    return EvidenceItem(
        id=CONFIG_EVIDENCE_ID,
        source="compose_config",
        description="docker compose config --format json (allowlisted fields, redacted)",
        data=_keyed(project),
    )


def resolve_path(data: Any, path: tuple[str | int, ...]) -> Any:
    """Return the value at ``path`` inside ``data``.

    Raises:
        EvidenceError: if any part of the path does not exist.
    """
    node = data
    for depth, segment in enumerate(path):
        by_key = isinstance(node, dict) and isinstance(segment, str) and segment in node
        by_index = isinstance(node, list) and isinstance(segment, int) and 0 <= segment < len(node)
        if not (by_key or by_index):
            where = format_path(path[: depth + 1])
            raise EvidenceError(f"Evidence path does not resolve: {where}")
        node = node[segment]
    return node


def resolve_evidence(project: ComposeProject, path: tuple[str | int, ...]) -> Any:
    """Return the value at ``path`` in the project's ``config`` evidence item."""
    return resolve_path(config_item(project).data, path)


def make_evidence(project: ComposeProject, *path: str | int) -> EvidenceRef:
    """Create a reference into the Compose configuration."""
    return make_item_evidence(config_item(project), *path)


def make_item_evidence(item: EvidenceItem, *path: str | int) -> EvidenceRef:
    """Create a reference to ``path`` in ``item``, recording the value found there."""
    return EvidenceRef(item=item.id, path=path, excerpt=format_value(resolve_path(item.data, path)))


def check_report(report: ValidationReport) -> None:
    """Resolve every evidence reference in ``report`` against its own items.

    Raises:
        EvidenceError: if a reference names a missing item, does not resolve,
            or resolves to a value other than its excerpt.
    """
    items: Mapping[str, EvidenceItem] = {item.id: item for item in report.evidence}
    entries: tuple[Finding | UncheckedConnection, ...] = (*report.findings, *report.unchecked)
    for entry in entries:
        for ref in entry.evidence:
            item = items.get(ref.item)
            if item is None:
                raise EvidenceError(f"{entry.rule_id}: evidence item {ref.item!r} is missing")
            if format_value(resolve_path(item.data, ref.path)) != ref.excerpt:
                where = f"{ref.item}:{format_path(ref.path)}"
                raise EvidenceError(f"{entry.rule_id}: evidence {where} does not match")


def format_value(value: Any) -> str:
    """Render an evidence value as text, the same way every time."""
    if value is None:
        return "(none)"
    if value == "":
        return '""'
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


def format_ref(ref: EvidenceRef) -> str:
    """Render a reference for people; the ``config`` item is implied."""
    where = format_path(ref.path)
    return where if ref.item == CONFIG_EVIDENCE_ID else f"{ref.item}:{where}"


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
        "inactive_services": {entry["name"]: entry for entry in data["inactive_services"]},
    }
