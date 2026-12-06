"""Command line for the benchmark: ``uv run python -m stackdoctor.benchmark run|report``.

``run`` saves what it was asked to run in ``plan.json``, so ``report`` can
count the runs still missing. ``mcp DIRECTORY`` is the MCP server HolmesGPT
starts for one scenario.
"""

import argparse
import asyncio
import functools
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from stackdoctor.agent.providers.base import ProviderUnavailableError
from stackdoctor.benchmark import report, runner
from stackdoctor.benchmark.scenarios import DEFAULT_ROOT, ScenarioError, load_scenarios

RESUME = "uv run python -m stackdoctor.benchmark run"


class Plan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agents: tuple[str, ...]
    models: tuple[str, ...]
    runs: int = Field(ge=1)
    # Runs per scenario for particular models ("provider:model").
    runs_for: dict[str, int] = Field(default_factory=dict)
    scenarios: tuple[str, ...] | None = None
    # Models taken out of the plan, and why ("provider:model": reason).
    dropped: dict[str, str] = Field(default_factory=dict)

    def notes(self, models: list[runner.ModelSpec], out: Path) -> list[str]:
        trim = runner.trim_notes(self.agents, models, self.runs, self.runs_for)
        return [*trim, *report.dropped_notes(self.dropped, report.load_records(out))]


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "mcp":
        runner.capture_server(args.directory).run("stdio")
        return 0
    # Provider and HolmesGPT messages can contain characters a Windows
    # console (cp1252) cannot show; printing one must not end the benchmark.
    for stream in (sys.stdout, sys.stderr):
        _replace_unprintable(stream)
    out: Path = args.out
    try:
        if args.command == "run":
            plan = Plan(
                agents=args.agents,
                models=args.models,
                runs=args.runs,
                runs_for={**runner.DEFAULT_RUNS_FOR, **dict(args.runs_for or [])},
                scenarios=args.scenarios,
                # A dropped model given with --models is run again, so not dropped.
                dropped={
                    model: reason
                    for model, reason in runner.DROPPED_MODELS.items()
                    if model not in args.models
                },
            )
        else:
            plan = _saved_plan(out)
        scenarios = load_scenarios(args.scenarios_dir, plan.scenarios)
        models = [runner.ModelSpec.parse(text) for text in plan.models]
    except (ScenarioError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    jobs = runner.plan(scenarios, plan.agents, models, plan.runs, plan.runs_for)

    stopped = False
    if args.command == "run":
        out.mkdir(parents=True, exist_ok=True)
        (out / runner.PLAN_FILE).write_text(plan.model_dump_json(indent=2) + "\n", encoding="utf-8")
        try:
            if args.max_output_tokens is None:
                running = runner.run_benchmark(jobs, out, git_commit=_commit())
            else:
                capped = functools.partial(
                    runner.default_provider, max_output_tokens=args.max_output_tokens
                )
                running = runner.run_benchmark(
                    jobs, out, git_commit=_commit(), provider_factory=capped
                )
            outcome = asyncio.run(running)
        except ProviderUnavailableError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        left = runner.remaining(jobs, out)
        print(f"\n{outcome.done} runs finished now, {outcome.skipped} earlier, {left} left.")
        if outcome.deferred_models:
            print(f"Rate-limited for now: {', '.join(outcome.deferred_models)}.")
        if outcome.stopped:
            stopped = True
            print(
                f"error: the benchmark stopped: {outcome.stopped}. Fix the cause before "
                f"resuming; the failed runs are tried again (up to {runner.MAX_ATTEMPTS} tries).",
                file=sys.stderr,
            )
        elif left:
            print(f"Resume later with: {RESUME}")
    report.write_report(out, scenarios, jobs, plan.notes(models, out))
    print(f"Report: {out / report.RESULTS_FILE}")
    return 1 if stopped else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m stackdoctor.benchmark",
        description="Benchmark StackDoctor's agent on the benchmark scenarios (docs/benchmark.md).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run every job without a result yet, then report")
    run.add_argument("--agents", nargs="+", choices=runner.AGENTS, default=list(runner.AGENTS))
    run.add_argument(
        "--models", nargs="+", default=list(runner.DEFAULT_MODELS), metavar="PROVIDER:MODEL"
    )
    run.add_argument("--runs", type=_positive, default=runner.DEFAULT_RUNS)
    run.add_argument(
        "--runs-for",
        type=_model_runs,
        action="append",
        metavar="[AGENT:]PROVIDER:MODEL=N",
        help="runs per scenario for a model, or one agent on it; 0 skips it (repeatable). "
        "Default: " + ", ".join(f"{model}={n}" for model, n in runner.DEFAULT_RUNS_FOR.items()),
    )
    run.add_argument("--scenarios", nargs="+", metavar="NAME", help="default: all")
    run.add_argument(
        "--max-output-tokens",
        type=_positive,
        metavar="N",
        help="cap each reply of StackDoctor's agent (default: no cap); "
        "each run file records it in its settings",
    )
    rep = commands.add_parser("report", help="write the report from the saved runs")
    mcp = commands.add_parser(
        "mcp", help="serve one scenario's capture over stdio (started by HolmesGPT)"
    )
    mcp.add_argument("directory", type=Path, help="the scenario's fixture directory")
    for command in (run, rep):
        command.add_argument("--out", type=Path, default=runner.DEFAULT_OUT)
        command.add_argument("--scenarios-dir", type=Path, default=DEFAULT_ROOT)
    return parser


def _replace_unprintable(stream: object) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="replace")


def _model_runs(text: str) -> tuple[str, int]:
    key, equals, count = text.rpartition("=")
    if not equals or not key:
        raise argparse.ArgumentTypeError("expected [AGENT:]PROVIDER:MODEL=N")
    agent, colon, rest = key.partition(":")
    prefix = ""
    if colon and agent in runner.AGENTS:
        prefix, key = f"{agent}:", rest
    value = int(count)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return prefix + str(runner.ModelSpec.parse(key)), value


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _saved_plan(out: Path) -> Plan:
    path = out / runner.PLAN_FILE
    if not path.exists():
        raise ValueError(f"no {runner.PLAN_FILE} in {out}: run the benchmark first")
    return Plan.model_validate_json(path.read_text(encoding="utf-8"))


def _commit() -> str | None:
    """The commit being benchmarked, marked -dirty when src/ has local changes."""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "src"], check=False)
    except (OSError, subprocess.CalledProcessError):
        return None
    return f"{head}-dirty" if dirty.returncode else head


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
