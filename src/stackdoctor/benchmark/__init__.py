"""StackDoctor's benchmark (M6): scenarios with answer keys, scoring, and a runner.

Not part of the ``stackdoctor`` command. Run it from a clone:

    uv run python -m stackdoctor.benchmark --help

The scenarios are Compose fixtures under ``tests/fixtures/compose``, each with
an ``answer.json``. Scoring is deterministic: an answer is compared with the
answer key's services and config paths, never judged by another model. See
docs/benchmark.md.
"""
