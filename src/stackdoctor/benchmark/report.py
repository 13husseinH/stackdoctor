"""The benchmark report: results.md and summary.json, from the saved run files.

Counts are raw (2/3): with three runs per cell, a percentage would overstate
the precision. Totals over all scenarios also show a percentage.

Runs in which the provider, the server or every tool call failed say nothing
about the agent:
they are left out of every accuracy count and shown on their own.
"""

import json
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stackdoctor.benchmark.runner import RUNS_DIR, Job, RunRecord
from stackdoctor.benchmark.scenarios import Group, Scenario

RESULTS_FILE = "results.md"
SUMMARY_FILE = "summary.json"

GROUP_TITLES: dict[Group, str] = {
    "rule": "Faults a rule detects",
    "healthy": "Healthy project",
    "decoy": "Healthy decoys",
    "no_rule": "Faults no rule detects",
    "two_bugs": "Two faults in one project",
}


def load_records(out: Path) -> list[RunRecord]:
    return [
        RunRecord.model_validate_json(path.read_text(encoding="utf-8"))
        for path in sorted((out / RUNS_DIR).rglob("run-*.json"))
    ]


@dataclass(frozen=True)
class Column:
    agent: str
    model: str | None
    # Runs per scenario planned for this column, and for most of the others.
    runs: int = 1
    usual_runs: int = 1

    @property
    def fewer_runs(self) -> bool:
        return self.model is not None and self.runs < self.usual_runs

    @property
    def title(self) -> str:
        if self.model is None:
            return "validate (rules only)"
        title = f"{self.agent}: {self.model}"
        if self.fewer_runs:
            title += f" ({_runs(self.runs)} per scenario, not {self.usual_runs})"
        return title


def write_report(
    out: Path, scenarios: Sequence[Scenario], jobs: Sequence[Job], notes: Sequence[str] = ()
) -> None:
    """Write results.md and summary.json from the saved runs that are in the plan."""
    saved = load_records(out)
    records = in_plan(saved, jobs)
    text = render(records, scenarios, jobs, notes, outside=len(saved) - len(records))
    (out / RESULTS_FILE).write_text(text, encoding="utf-8")
    summary = json.dumps(summarize(records, jobs), indent=2)
    (out / SUMMARY_FILE).write_text(summary + "\n", encoding="utf-8")


def dropped_notes(dropped: Mapping[str, str], records: Sequence[RunRecord]) -> list[str]:
    """What the report says about each model taken out of the plan, from its saved runs.

    Runs that a rate limit or quota stopped are never saved, so they are not
    in these counts.
    """
    notes = []
    for model, reason in dropped.items():
        runs = [r for r in records if r.model == model]
        note = f"**Dropped:** `{model}`, {reason}."
        if runs:
            failed = [r for r in runs if r.failed]
            stops = ", ".join(
                f"{k} {v}" for k, v in sorted(Counter(r.stop_reason for r in runs).items())
            )
            errors = sum(r.provider_errors for r in runs)
            note += (
                f" Its {len(runs)} saved {'run' if len(runs) == 1 else 'runs'}, not counted: "
                f"{len(runs) - len(failed)} finished, {len(failed)} failed ({stops}), with "
                f"{errors} provider {'error' if errors == 1 else 'errors'} in all. Runs a rate "
                "limit or quota stopped are not saved, so they are not in these counts."
            )
        else:
            note += " None of its runs were saved."
        notes.append(note)
    return notes


def in_plan(records: Sequence[RunRecord], jobs: Sequence[Job]) -> list[RunRecord]:
    """The records of planned runs: a saved run the plan no longer has is not counted."""
    planned = {
        (job.scenario.name, job.agent, str(job.model) if job.model else None, job.run)
        for job in jobs
    }
    return [r for r in records if (r.scenario, r.agent, r.model, r.run) in planned]


def columns(jobs: Iterable[Job]) -> list[Column]:
    runs: dict[tuple[str, str | None], int] = {}
    for job in jobs:
        key = (job.agent, str(job.model) if job.model is not None else None)
        runs[key] = max(runs.get(key, 0), job.run)
    usual = max((n for (_, model), n in runs.items() if model is not None), default=1)
    return [Column(agent, model, n, usual) for (agent, model), n in runs.items()]


def summarize(records: Sequence[RunRecord], jobs: Sequence[Job]) -> dict[str, Any]:
    return {
        "planned_runs": len(jobs),
        "finished_runs": len(records),
        "prompt_hashes": sorted({r.prompt_hash for r in records}),
        "git_commits": sorted({r.git_commit for r in records if r.git_commit}),
        "columns": [
            {
                "agent": c.agent,
                "model": c.model,
                "runs_per_scenario": c.runs,
                **_totals(_of(records, c)),
            }
            for c in columns(jobs)
        ],
    }


def render(
    records: Sequence[RunRecord],
    scenarios: Sequence[Scenario],
    jobs: Sequence[Job],
    notes: Sequence[str] = (),
    outside: int = 0,
) -> str:
    cols = columns(jobs)
    lines = ["# Benchmark results", ""]
    lines += _header(records, jobs)
    if outside:
        lines.append(f"Saved runs no longer in the plan, not counted: {outside}.")
    for note in notes:
        lines += ["", note]
    lines += ["", "## Totals", ""]
    lines += _totals_table(records, cols)
    lines += ["", "## By group", ""]
    lines += [
        "Bugs found for groups with faults, correct verdicts for healthy groups. "
        "The rules-only column is what `validate` alone gets.",
        "",
    ]
    lines += _table(
        ["Group", *(c.title for c in cols)],
        [
            [GROUP_TITLES[group], *(_cell(_group(records, c, group)) for c in cols)]
            for group in GROUP_TITLES
            if any(s.answer.group == group for s in scenarios)
        ],
    )
    lines += ["", "## By scenario", ""]
    lines += _table(
        ["Scenario", "Group", *(c.title for c in cols)],
        [
            [
                f"`{s.name}`",
                s.answer.group,
                *(_cell([r for r in _of(records, c) if r.scenario == s.name]) for c in cols),
            ]
            for s in scenarios
        ],
    )
    lines += ["", "## Stop reasons", ""]
    lines += _table(
        ["Agent and model", "Stop reasons"],
        [
            [c.title, ", ".join(f"{k} {v}" for k, v in sorted(_stops(records, c).items())) or "-"]
            for c in cols
        ],
    )
    lines += ["", _NOTES]
    return "\n".join(lines) + "\n"


# --- Sections ------------------------------------------------------------------------


def _header(records: Sequence[RunRecord], jobs: Sequence[Job]) -> list[str]:
    lines = [f"Finished runs: {len(records)} of {len(jobs)} planned."]
    if records:
        first = min(r.finished_at for r in records).date()
        last = max(r.finished_at for r in records).date()
        lines.append(f"Run between {first} and {last} (UTC).")
    hashes = sorted({r.prompt_hash for r in records})
    if len(hashes) > 1:
        lines.append(
            f"**Warning:** these results mix {len(hashes)} prompt versions "
            f"({', '.join(hashes)}); compare only runs with the same prompts."
        )
    elif hashes:
        lines.append(f"Prompt version: `{hashes[0]}`.")
    commits = sorted({r.git_commit for r in records if r.git_commit})
    if commits:
        lines.append(f"StackDoctor commits: {', '.join(f'`{c}`' for c in commits)}.")
    return lines


def _totals_table(records: Sequence[RunRecord], cols: Sequence[Column]) -> list[str]:
    rows = []
    for column in cols:
        t = _totals(_of(records, column))
        rows.append(
            [
                column.title,
                str(column.runs),
                _ratio(t["status_correct"], t["scored_runs"]),
                _ratio(t["bugs_found"], t["bugs_total"]),
                _ratio(t["root_cause_correct"], t["root_cause_runs"]),
                _ratio(t["false_alarms"], t["healthy_runs"]),
                _ratio(t["citations_on_key"], t["citations"])
                if t["citations"] is not None
                else "n/a",
                str(t["unsupported_claims"]) if t["unsupported_claims"] is not None else "n/a",
                str(t["provider_failures"]),
                _number(t["median_seconds"], "{:.1f} s"),
                _number(t["median_tokens"], "{:,.0f}"),
                _number(t["median_cost_usd"], "${:.4f}"),
            ]
        )
    return _table(
        [
            "Agent and model",
            "Runs per scenario",
            "Right verdict",
            "Bugs found",
            "Right root cause",
            "False alarms",
            "Citations on the key",
            "Unsupported claims",
            "Provider failures",
            "Median time",
            "Median tokens",
            "Median cost",
        ],
        rows,
    )


def _totals(records: Sequence[RunRecord]) -> dict[str, Any]:
    scored = [r for r in records if not r.failed]
    healthy = [r for r in scored if r.score.bugs_total == 0]
    with_cause = [r for r in scored if r.score.root_cause_correct is not None]
    cited = [r for r in scored if r.score.citations is not None]
    unsupported = [r.score.unsupported_claims for r in scored]
    return {
        "runs": len(records),
        "scored_runs": len(scored),
        "provider_failures": len(records) - len(scored),
        "status_correct": sum(r.score.status_correct for r in scored),
        "bugs_found": sum(len(r.score.bugs_found) for r in scored),
        "bugs_total": sum(r.score.bugs_total for r in scored),
        "root_cause_correct": sum(bool(r.score.root_cause_correct) for r in with_cause),
        "root_cause_runs": len(with_cause),
        "false_alarms": sum(r.score.false_alarm for r in healthy),
        "healthy_runs": len(healthy),
        "citations": sum(r.score.citations or 0 for r in cited) if cited else None,
        "citations_on_key": sum(r.score.citations_on_key or 0 for r in cited) if cited else None,
        "unsupported_claims": (
            None if any(u is None for u in unsupported) else sum(u or 0 for u in unsupported)
        ),
        "median_seconds": _median(r.duration_seconds for r in scored),
        "median_tokens": _median(
            r.input_tokens + r.output_tokens + r.thinking_tokens for r in scored
        ),
        "median_cost_usd": _median(
            r.estimated_cost_usd for r in scored if r.estimated_cost_usd is not None
        ),
        "total_cost_usd": round(sum(r.estimated_cost_usd or 0.0 for r in records), 6),
    }


def _cell(records: Sequence[RunRecord]) -> str:
    """Bugs found (with faults) or correct verdicts (healthy), with failures noted."""
    if not records:
        return "-"
    scored = [r for r in records if not r.failed]
    failed = len(records) - len(scored)
    if any(r.score.bugs_total for r in records):
        text = (
            f"{sum(len(r.score.bugs_found) for r in scored)}/"
            f"{sum(r.score.bugs_total for r in scored)}"
        )
    else:
        text = f"{sum(r.score.status_correct for r in scored)}/{len(scored)}"
    return f"{text} ({failed} failed)" if failed else text


def _of(records: Sequence[RunRecord], column: Column) -> list[RunRecord]:
    return [r for r in records if r.agent == column.agent and r.model == column.model]


def _group(records: Sequence[RunRecord], column: Column, group: Group) -> list[RunRecord]:
    return [r for r in _of(records, column) if r.group == group]


def _stops(records: Sequence[RunRecord], column: Column) -> Counter[str]:
    return Counter(r.stop_reason for r in _of(records, column))


def _median(values: Iterable[float]) -> float | None:
    listed = list(values)
    return statistics.median(listed) if listed else None


def _runs(count: int) -> str:
    return f"{count} run" if count == 1 else f"{count} runs"


def _ratio(count: int, total: int) -> str:
    if total == 0:
        return "-"
    return f"{count}/{total} ({100 * count / total:.0f}%)"


def _number(value: float | None, form: str) -> str:
    return "-" if value is None else form.format(value)


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


_NOTES = """\
## How to read this

- **Right verdict:** problem found when there is one, none when there is
  none. A run that stopped without an answer has no verdict.
- **Bugs found:** a supported claim cites one of the bug's config paths and
  names no service outside it. Two-fault scenarios count each fault.
- **Right root cause:** the root cause is one of the bugs (the rules-only
  baseline has no root cause).
- **False alarms:** problems reported on a healthy project or a decoy.
- **Citations on the key:** citations that point at an answer path; citing
  more context is not penalized.
- **Provider failures** (provider or server errors) are left out of every
  accuracy count. Runs a rate limit or quota stopped are not saved; they run
  again when the benchmark resumes.
- **Cost** is estimated at the paid price, even for free-tier runs.

Scoring is described in [docs/benchmark.md](../../../docs/benchmark.md)."""
