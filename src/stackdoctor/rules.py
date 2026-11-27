"""Validation rules.

A rule is a plain function that takes a discovered, redacted project and
returns findings. Each finding must cite evidence created with
`stackdoctor.evidence.make_evidence`. Rules are registered in `ALL_RULES`.
"""

from collections.abc import Callable, Iterable

from stackdoctor.models import ComposeProject, Finding

Rule = Callable[[ComposeProject], Iterable[Finding]]

ALL_RULES: tuple[Rule, ...] = ()
