"""The agent's result: a diagnosis whose claims cite collected evidence.

The model proposes a root cause and findings through the `submit_diagnosis`
tool, citing evidence as ``{item, path}``: an evidence item ID from a tool
result and a path inside its data. The engine, not the model, resolves each
citation against the evidence the tools actually returned in this run and
records the value found there as the excerpt, so a diagnosis cannot quote
data that was never collected.

Claims whose citations do not all resolve are kept, but moved to
``unsupported`` with the reason, so a reader can see what the model said
without mistaking it for a supported finding.

A resolvable citation shows that the cited data exists and says what the
excerpt says. It does not prove the diagnosis: claims here are *supported by*
evidence, not proven. The report also carries what StackDoctor's own rules
found (``checks``), so an answer can be compared with them.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from stackdoctor.evidence import EvidenceError, format_path, format_value, resolve_path
from stackdoctor.models import EvidenceItem, EvidenceRef, ValidationReport

# Version of the `Diagnosis` JSON shape (docs/schema/). Bump it when a field is
# removed or changes meaning; adding an optional field does not.
DIAGNOSIS_SCHEMA_VERSION = 1

SUBMIT_TOOL = "submit_diagnosis"

# Bounds on what the model may submit, so one answer cannot flood the report.
MAX_TEXT_CHARS = 2_000
MAX_FINDINGS = 20
MAX_CITATIONS = 10
MAX_PATH_SEGMENTS = 12
# A citation must point at a specific value: a scalar, a list, or an object of
# scalars (such as one port mapping). Objects that hold further objects (a
# whole service) and values that render longer than this are rejected with a
# request to be more specific.
MAX_EXCERPT_CHARS = 500

Status = Literal["diagnosed", "no_problem_found", "unsupported", "incomplete"]
StopReason = Literal[
    "submitted",  # the model submitted an answer that was accepted
    "tool_call_limit",  # the tool-call limit was reached and no answer followed
    "timeout",  # the wall-clock limit was reached
    "token_budget",  # the token budget was used up
    "cost_cap",  # the cost cap was reached
    "invalid_output",  # the model's answer stayed malformed after one repair
    "provider_error",  # the provider failed, after retries where they apply
    "turn_limit",  # the model kept talking without calling tools or answering
    "server_error",  # StackDoctor's MCP server could not be started or reached
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RootCause(_Model):
    """The most likely root cause, with the evidence that supports it."""

    summary: str
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1)


class AIFinding(_Model):
    """One problem the model identified, with the evidence that supports it."""

    title: str
    explanation: str
    service: str | None = None
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1)


class UnsupportedClaim(_Model):
    """A claim the model made whose citations did not all resolve."""

    kind: Literal["root_cause", "finding"]
    title: str
    explanation: str
    problems: tuple[str, ...] = Field(min_length=1)


class Attempt(_Model):
    """One model's part of a run. A run tries the next model only after a provider failure."""

    provider: str
    model: str
    settings: dict[str, str] = Field(default_factory=dict)
    model_calls: int = 0
    retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    # None when the model's price is not known.
    estimated_cost_usd: float | None = None
    stop_reason: StopReason
    stop_detail: str | None = None


class RunStats(_Model):
    """How the run went: model, limits used, and why it stopped.

    ``provider`` and ``model`` name the model that produced the answer (or
    the last one tried). The counters are totals over the whole run;
    ``attempts`` lists every model tried, in order, with its own share and
    why it stopped.
    """

    provider: str
    model: str
    settings: dict[str, str] = Field(default_factory=dict)
    live: bool = False
    tool_calls: int = 0
    model_calls: int = 0
    retries: int = 0
    repairs: int = 0
    duration_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    # None when the model's price is not known.
    estimated_cost_usd: float | None = None
    stop_reason: StopReason
    # A short, redacted explanation when the run stopped early.
    stop_detail: str | None = None
    attempts: tuple[Attempt, ...] = ()


class Diagnosis(_Model):
    """The result of `stackdoctor diagnose`.

    ``status``:

    - ``diagnosed``: a root cause supported by at least one resolvable citation;
    - ``no_problem_found``: the model reported no problem;
    - ``unsupported``: the model answered, but no root cause is supported by
      evidence;
    - ``incomplete``: the run stopped (a limit, invalid output, a provider
      error) before an answer was accepted.

    ``evidence`` holds every item the claims cite, so a diagnosis can be
    checked on its own (`check_diagnosis`).

    ``checks`` is what StackDoctor's own rules found, without the AI: the last
    report the tools returned, or the one made before the run. It can hold
    problems although the model found none.
    """

    schema_version: int = DIAGNOSIS_SCHEMA_VERSION
    project: str | None = None
    status: Status
    root_cause: RootCause | None = None
    findings: tuple[AIFinding, ...] = ()
    unsupported: tuple[UnsupportedClaim, ...] = ()
    suggested_fix: str | None = None
    evidence: tuple[EvidenceItem, ...] = ()
    checks: ValidationReport | None = None
    run: RunStats

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.status == "diagnosed") != (self.root_cause is not None):
            raise ValueError("a root cause is present exactly when the status is diagnosed")
        ids = [item.id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("evidence item IDs must be unique")
        missing = sorted({ref.item for ref in _refs(self)} - set(ids))
        if missing:
            raise ValueError(f"claims cite evidence items not in the diagnosis: {missing}")
        return self


def check_diagnosis(diagnosis: Diagnosis) -> None:
    """Resolve every citation in ``diagnosis`` against its own evidence items.

    Raises:
        EvidenceError: if a citation does not resolve or does not match its
            excerpt.
    """
    items = {item.id: item for item in diagnosis.evidence}
    for ref in _refs(diagnosis):
        value = resolve_path(items[ref.item].data, ref.path)
        if format_value(value) != ref.excerpt:
            raise EvidenceError(f"evidence {ref.item}:{format_path(ref.path)} does not match")


def diagnosis_json_schema() -> str:
    """The JSON Schema of `Diagnosis`, as committed in docs/schema/."""
    schema = Diagnosis.model_json_schema(mode="serialization")
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def _refs(diagnosis: Diagnosis) -> list[EvidenceRef]:
    refs = list(diagnosis.root_cause.evidence) if diagnosis.root_cause else []
    return refs + [ref for finding in diagnosis.findings for ref in finding.evidence]


# --- The model's submission ----------------------------------------------------


class _Submitted(BaseModel):
    # Lenient about extra keys (models add them) but strict about the shape of
    # what is used.
    model_config = ConfigDict(extra="ignore")


class SubmittedCitation(_Submitted):
    item: str = Field(min_length=1, max_length=200)
    path: list[str | int] = Field(min_length=1, max_length=MAX_PATH_SEGMENTS)


class SubmittedRootCause(_Submitted):
    summary: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    evidence: list[SubmittedCitation] = Field(min_length=1, max_length=MAX_CITATIONS)


class SubmittedFinding(_Submitted):
    title: str = Field(min_length=1, max_length=200)
    explanation: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    service: str | None = Field(default=None, max_length=200)
    evidence: list[SubmittedCitation] = Field(min_length=1, max_length=MAX_CITATIONS)


class Submission(_Submitted):
    """The arguments of a `submit_diagnosis` call, as the model sent them."""

    status: Literal["problem_found", "no_problem_found"]
    root_cause: SubmittedRootCause | None = None
    findings: list[SubmittedFinding] = Field(default_factory=list, max_length=MAX_FINDINGS)
    suggested_fix: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)

    @field_validator("suggested_fix")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value if value and value.strip() else None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.status == "problem_found" and self.root_cause is None:
            raise ValueError(
                "status problem_found needs a root_cause. Add one, or submit status "
                "no_problem_found with no findings"
            )
        if self.status == "no_problem_found" and (self.root_cause or self.findings):
            raise ValueError(
                "status no_problem_found must not have a root_cause or findings. If you "
                "found a problem, submit status problem_found with a root_cause; if not, "
                'submit "findings": [] and no root_cause'
            )
        return self


_CITATION_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "description": (
        "Where the evidence is: an evidence item ID from a tool result (the "
        'configuration is item "config") and the path to a specific value inside '
        "that item's data, one key or list index per element."
    ),
    "properties": {
        "item": {"type": "string", "description": 'Evidence item ID, for example "config".'},
        "path": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                'For example ["services", "api", "environment", "DATABASE_URL"]. '
                'List indexes are written as numbers in strings, for example "0".'
            ),
        },
    },
    "required": ["item", "path"],
}

SUBMIT_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["problem_found", "no_problem_found"]},
        "root_cause": {
            "type": "object",
            "description": (
                "The most likely root cause. Required when status is problem_found; "
                "left out when status is no_problem_found."
            ),
            "properties": {
                "summary": {"type": "string"},
                "evidence": {"type": "array", "items": _CITATION_SCHEMA},
            },
            "required": ["summary", "evidence"],
        },
        "findings": {
            "type": "array",
            "description": (
                "Every problem found, including the root cause's symptoms. Problems "
                "only, never checks that passed: empty when status is no_problem_found."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "explanation": {"type": "string"},
                    "service": {
                        "type": "string",
                        "description": (
                            "The exact name of the affected service in this project. "
                            "Left out when no single service is affected."
                        ),
                    },
                    "evidence": {"type": "array", "items": _CITATION_SCHEMA},
                },
                "required": ["title", "explanation", "evidence"],
            },
        },
        "suggested_fix": {
            "type": "string",
            "description": (
                "What a person could change to fix it. It is never applied. Left out "
                "when status is no_problem_found."
            ),
        },
    },
    "required": ["status", "findings"],
}

SUBMIT_DESCRIPTION = (
    "Submit the final diagnosis. Call this exactly once, at the end. Every root "
    "cause and finding must cite evidence returned by the tools in this conversation."
)


def parse_submission(arguments: Mapping[str, JsonValue]) -> Submission | list[str]:
    """Parse the model's `submit_diagnosis` arguments, or say what is wrong with them."""
    try:
        return Submission.model_validate(dict(arguments))
    except ValidationError as error:
        # Locations and messages only: input values are never echoed.
        return [
            f"{'.'.join(str(part) for part in detail['loc']) or 'arguments'}: {detail['msg']}"
            for detail in error.errors(include_input=False, include_url=False)
        ][:10]


def resolve_citation(
    citation: SubmittedCitation, items: Mapping[str, EvidenceItem]
) -> EvidenceRef | str:
    """Resolve one citation against the collected items, or say why it does not resolve.

    Path segments may arrive as strings even for list indexes ("0"); each one
    is interpreted by the type of the value it indexes, so the result is
    unambiguous.
    """
    shown = f"{citation.item}:{'.'.join(str(part) for part in citation.path)}"
    item = items.get(citation.item)
    if item is None:
        return f"evidence item {citation.item!r} was not returned by any tool in this run"
    node: JsonValue = item.data
    path: list[str | int] = []
    for segment in citation.path:
        if isinstance(node, dict) and str(segment) in node:
            key: str | int = str(segment)
            node = node[str(segment)]
        elif isinstance(node, list) and (index := _as_index(segment, len(node))) is not None:
            key = index
            node = node[index]
        else:
            return f"evidence {shown} does not resolve"
        path.append(key)
    excerpt = format_value(node)
    nested = isinstance(node, dict) and any(isinstance(v, dict | list) for v in node.values())
    if nested or len(excerpt) > MAX_EXCERPT_CHARS:
        return f"evidence {shown} is too broad; cite a more specific value"
    return EvidenceRef(item=item.id, path=tuple(path), excerpt=excerpt)


def resolve_citations(
    citations: Sequence[SubmittedCitation], items: Mapping[str, EvidenceItem]
) -> tuple[list[EvidenceRef], list[str]]:
    """Resolve every citation; return the resolved references and the problems."""
    refs: list[EvidenceRef] = []
    problems: list[str] = []
    for citation in citations:
        resolved = resolve_citation(citation, items)
        if isinstance(resolved, str):
            problems.append(resolved)
        elif resolved not in refs:
            refs.append(resolved)
    return refs, problems


def _as_index(segment: str | int, length: int) -> int | None:
    if isinstance(segment, int):
        index = segment
    elif segment.isdigit():
        index = int(segment)
    else:
        return None
    return index if 0 <= index < length else None
