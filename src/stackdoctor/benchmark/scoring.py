"""Deterministic scoring of one answer against a scenario's answer key.

Three kinds of answer are scored the same way, so they fit in one table:

- a `Diagnosis` from StackDoctor's agent (`score_diagnosis`);
- a `ValidationReport` from ``validate`` alone, the baseline (`score_report`);
- free text from an agent without structured citations, such as HolmesGPT
  (`score_text`): bugs are matched by their terms, the verdict comes from the
  answer's ``VERDICT:`` line, and evidence is not scored.

A bug counts as found when a *supported* claim (one whose citations all
resolved) cites one of the bug's paths, or a value inside one, and does not
name a service outside the bug's services. Claims that were flagged as
unsupported never find a bug; they are counted instead.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

from stackdoctor.agent.diagnosis import Diagnosis
from stackdoctor.benchmark.scenarios import AnswerKey, Baseline, Bug, ConfigPath
from stackdoctor.models import CONFIG_EVIDENCE_ID, EvidenceRef, ValidationReport

# The agent's verdict; "none" when it gave none (the run stopped early, or a
# free-text answer had no VERDICT line).
Verdict = Literal["problem_found", "no_problem_found", "none"]

_VERDICT_LINE = re.compile(r"^\W*VERDICT\W*(problem_found|no_problem_found)\b", re.I | re.M)


class Score(BaseModel):
    """How one answer compares with the answer key. None: not applicable."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: Verdict
    status_correct: bool
    false_alarm: bool
    bugs_found: tuple[str, ...]
    bugs_total: int
    # Whether the root cause is one of the bugs. None for a correct project,
    # and for the baseline, which has findings but no root cause.
    root_cause_correct: bool | None
    # Citations of supported claims, and how many point at an answer path.
    # None when the answer has no structured citations (free text).
    citations: int | None
    citations_on_key: int | None
    unsupported_claims: int | None


@dataclass(frozen=True)
class _Claim:
    service: str | None
    paths: tuple[ConfigPath, ...]


def score_diagnosis(answer: AnswerKey, diagnosis: Diagnosis) -> Score:
    verdict: Verdict
    if diagnosis.status in ("diagnosed", "unsupported"):
        verdict = "problem_found"
    elif diagnosis.status == "no_problem_found":
        verdict = "no_problem_found"
    else:
        verdict = "none"
    root = _Claim(None, _paths(diagnosis.root_cause.evidence)) if diagnosis.root_cause else None
    claims = [
        *([root] if root else []),
        *(_Claim(f.service, _paths(f.evidence)) for f in diagnosis.findings),
    ]
    found = _found(answer.bugs, claims)
    cited = [path for claim in claims for path in claim.paths]
    return _score(
        answer,
        verdict,
        found,
        root_cause_correct=(
            None
            if not answer.bugs
            else root is not None and any(_matches(bug, root) for bug in answer.bugs)
        ),
        citations=len(cited),
        citations_on_key=sum(_on_key(answer.bugs, path) for path in cited),
        unsupported_claims=len(diagnosis.unsupported),
    )


def score_report(answer: AnswerKey, report: ValidationReport) -> Score:
    claims = [_Claim(f.service, _paths(f.evidence)) for f in report.findings]
    cited = [path for claim in claims for path in claim.paths]
    return _score(
        answer,
        "problem_found" if report.findings else "no_problem_found",
        _found(answer.bugs, claims),
        root_cause_correct=None,
        citations=len(cited),
        citations_on_key=sum(_on_key(answer.bugs, path) for path in cited),
        unsupported_claims=0,
    )


def score_text(answer: AnswerKey, text: str) -> Score:
    match = _VERDICT_LINE.findall(text)
    verdict: Verdict = match[-1].lower() if match else "none"
    found = tuple(bug.id for bug in answer.bugs if _mentions(text, bug.terms))
    return _score(
        answer,
        verdict,
        found,
        root_cause_correct=bool(found) if answer.bugs else None,
        citations=None,
        citations_on_key=None,
        unsupported_claims=None,
    )


def baseline_outcome(answer: AnswerKey, score: Score) -> Baseline:
    """Summarize a score the way an answer key's ``baseline`` does."""
    if not answer.bugs:
        return "false_alarm" if score.verdict == "problem_found" else "clean"
    if len(score.bugs_found) == len(answer.bugs):
        return "found"
    return "partial" if score.bugs_found else "missed"


def _score(
    answer: AnswerKey,
    verdict: Verdict,
    found: tuple[str, ...],
    *,
    root_cause_correct: bool | None,
    citations: int | None,
    citations_on_key: int | None,
    unsupported_claims: int | None,
) -> Score:
    return Score(
        verdict=verdict,
        status_correct=verdict == answer.status,
        false_alarm=answer.status == "no_problem_found" and verdict == "problem_found",
        bugs_found=found,
        bugs_total=len(answer.bugs),
        root_cause_correct=root_cause_correct,
        citations=citations,
        citations_on_key=citations_on_key,
        unsupported_claims=unsupported_claims,
    )


def _paths(evidence: Iterable[EvidenceRef]) -> tuple[ConfigPath, ...]:
    # Only the configuration is scored; live evidence is not part of M6.
    return tuple(ref.path for ref in evidence if ref.item == CONFIG_EVIDENCE_ID)


def _found(bugs: Sequence[Bug], claims: Sequence[_Claim]) -> tuple[str, ...]:
    return tuple(bug.id for bug in bugs if any(_matches(bug, claim) for claim in claims))


def _matches(bug: Bug, claim: _Claim) -> bool:
    if claim.service is not None and claim.service not in bug.services:
        return False
    return any(_covers(accepted, cited) for cited in claim.paths for accepted in bug.paths)


def _on_key(bugs: Sequence[Bug], cited: ConfigPath) -> bool:
    return any(_covers(accepted, cited) for bug in bugs for accepted in bug.paths)


def _covers(accepted: ConfigPath, cited: ConfigPath) -> bool:
    """Whether ``cited`` is ``accepted`` or a value inside it."""
    if len(cited) < len(accepted):
        return False
    return all(str(a) == str(c) for a, c in zip(accepted, cited, strict=False))


def _mentions(text: str, terms: Sequence[Sequence[str]]) -> bool:
    return all(any(_word(term).search(text) for term in group) for group in terms)


def _word(term: str) -> re.Pattern[str]:
    # A whole word or name, so "db" does not match inside "dbus".
    return re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.I)
