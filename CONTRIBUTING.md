# Contributing to StackDoctor

Thanks for your interest in StackDoctor. This guide covers local setup,
the checks every change must pass, and how pull requests are made.

## Local setup

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git.
2. Clone the repository and install the locked dependencies:

   ```bash
   git clone https://github.com/13husseinH/stackdoctor.git
   cd stackdoctor
   uv sync
   ```

   `uv sync` creates `.venv/`, installs Python 3.12 if needed (see
   `.python-version`), and installs exactly what `uv.lock` specifies. Use
   `uv sync --locked` to fail instead of updating the lockfile, as CI does.

3. Install the Git hooks:

   ```bash
   uv run pre-commit install
   ```

Run commands inside the environment with `uv run <command>`. To test against
Python 3.13 locally, use `uv run --python 3.13 pytest`.

Try your changes on the bundled fault scenarios, for example a connection URL
with a typo in its hostname:

```bash
uv run stackdoctor validate tests/fixtures/compose/faults/unknown-host
uv sync --extra gemini        # a provider's SDK, for uv run stackdoctor diagnose
```

User documentation lives in `docs/` ([usage](docs/usage.md) for the commands).
The README is also the PyPI project page, so every link and image in it is an
absolute URL to `main` (`tests/test_docs_links.py` checks that each one points
to a file in the repository).

### Managing dependencies

Never edit dependency versions by hand. Use uv so `pyproject.toml` and
`uv.lock` stay consistent, and commit both:

```bash
uv add <package>          # runtime dependency
uv add --dev <package>    # development tool
uv lock --upgrade-package <package>
```

Only add dependencies the change actually needs.

## Quality checks

Run these before opening a pull request. CI runs the same commands.

```bash
uv run ruff check .                 # lint (use --fix for safe autofixes)
uv run ruff format .                # format (CI uses --check)
uv run mypy                         # strict type checking of src/ and tests/
uv run pytest --cov=stackdoctor --cov-report=term-missing
uv run pre-commit run --all-files
uv build
```

Do not weaken strict typing, add blanket `# type: ignore`, or skip tests to get
a green build. If a targeted ignore is genuinely needed, scope it to one error
code and explain why in a comment.

### Live Docker tests

Tests marked `docker` run the real `docker compose config` against every
fixture in `tests/fixtures/compose/`: `basic/`, and each scenario in `faults/`
and `benchmark/`, and against the working examples in `tests/fixtures/working/`,
which `validate` must pass. They check that the installed Compose version still
produces the captured `config.json`, and that validation yields the fixture's
`expected.json`. They need the Docker CLI with the Compose v2 plugin and do not
start any containers.

They are skipped by default. Opt in with `--run-docker`:

```bash
uv run pytest --run-docker              # all tests, including live ones
uv run pytest --run-docker -m docker    # only the live tests
```

If Docker or the Compose plugin is missing, they are skipped even with
`--run-docker`, and `-ra` prints the reason. In CI they run in the separate
Ubuntu-only `Docker integration` workflow, which is not part of `ci-success`.

### Live Gemini tests

Tests marked `gemini` call the real Gemini API. They are skipped unless you
pass `--run-gemini` **and** `STACKDOCTOR_GEMINI_API_KEY` is set (the
standard `GEMINI_API_KEY` is never read), and no CI workflow runs them. They
send only redacted data from the fake fixture projects, but they use quota,
and on the free tier Google may use the content to improve its products.

```bash
uv run pytest --run-gemini -m gemini
```

The other providers work the same way: `--run-groq` and `--run-anthropic`
(each needs its key), `--run-ollama` (a local server) and
`--run-openai-compatible`; see [docs/providers.md](docs/providers.md#live-tests).
Everything else about the agent is tested with a scripted fake provider
(`tests/agent_fakes.py`), with no network and no key.

### Benchmark and demo

`uv run python -m stackdoctor.benchmark run` benchmarks StackDoctor's agent,
`validate` alone and HolmesGPT on 19 scenarios with several models. It needs
API keys, never runs in CI, and resumes where it stopped; see
[docs/benchmark.md](docs/benchmark.md) and
[docs/holmesgpt-comparison.md](docs/holmesgpt-comparison.md).

`uv run python scripts/render_readme.py` draws the README's pictures
(`docs/assets/readme/`). The terminal picture is a real `validate` run on
`scripts/demo`. Keep the other files in `docs/assets/`: the PyPI pages of 1.1.0 and
earlier show them.

If a live test fails because the Compose output changed (for example after a
Docker upgrade), recapture the fixture as described in
`tests/fixtures/compose/basic/README.md` (or `faults/README.md`) and review
the diff before committing.

### Adding a validation rule and fault scenario

Rules live in `src/stackdoctor/rules.py`. Each rule is a plain function from a
redacted `ComposeProject` to findings, registered in `ALL_RULES`.

1. **Start from a real failure.** Pick a configuration that
   `docker compose config` accepts but that breaks at runtime. If Compose
   already rejects it, a rule adds nothing.
2. **Add a fixture** in `tests/fixtures/compose/faults/<name>/`: `compose.yaml`
   (explicit `name:`, fake `SD_FAKE_SENTINEL_` credentials, no host paths), the
   captured `config.json`, and `expected.json` with exactly the expected
   findings. See `faults/README.md`.
3. **Write the rule.** Give it the next free `SD1xx` ID. Cite evidence only
   with `make_evidence(project, "services", <name>, ...)`, which fails if the
   path does not exist. Never build messages from anything but the redacted
   model.
4. **Be conservative.** Use `warning` when the configuration cannot prove the
   problem (for example, an image may define its own healthcheck), and report
   nothing when the needed information is not there.
5. **Test the edges** in `tests/test_rules.py`, especially the cases that
   must *not* fire. Every fixture, including `basic`, must produce exactly its
   `expected.json`.
6. **Document it** in `docs/fault-scenarios.md` and the rule table in
   `docs/usage.md`.
7. **Confirm it at runtime.** Add a `Scenario` to `tests/test_fault_runtime.py`
   with the symptom you documented, and run
   `uv run pytest --run-runtime -m runtime`. This starts the broken fixture in
   an isolated environment (see "Runtime confirmation" in
   `docs/fault-scenarios.md`); run it only with Docker you are allowed to use
   for tests.

**Check the rule against the real-world corpus.** `tests/test_corpus.py`
fails if a rule changes the findings on any captured project. Review each new
finding: fix the rule if it is a false positive, otherwise record it in
`docs/corpus-review.md` and refresh the expectations with
`uv run python scripts/corpus.py capture` (see `tests/corpus/README.md`).

### Adding a live rule

Live rules (`SD2xx`, in `src/stackdoctor/live.py`) take the project and a
`Snapshot` of what `collect` found, and cite the snapshot's evidence items
with `make_item_evidence`. Only collect allowlisted fields, never raw command
output, logs or environments (one redacted error line, in
`src/stackdoctor/errorlog.py`, is the only exception), and keep every new Docker command read-only. If
a check must create something, it belongs behind `--probe` and must follow the
hardening in `src/stackdoctor/probes.py`. Test it with a fake runner in
`tests/test_live.py` or `tests/test_probes.py`, and against real containers in
`tests/test_live_runtime.py`.

If you change a model that is part of `ValidationReport`, regenerate the
committed JSON Schema with `uv run python scripts/update_schema.py`
(`tests/test_schema.py` fails until you do). Bump `REPORT_SCHEMA_VERSION` when
a field is removed or changes meaning.

**Windows note:** if Windows Smart App Control or another application-control
policy blocks `.venv\Scripts\mypy.exe`, run `uv run python -m mypy` instead.
It runs the same type checker.

## Pre-commit hooks

`.pre-commit-config.yaml` runs on every commit:

- file hygiene (trailing whitespace, final newline, YAML/TOML validity,
  large files, merge-conflict markers, private keys),
- Ruff lint and format,
- [Gitleaks](https://github.com/gitleaks/gitleaks) secret detection on staged
  changes,
- a check that the commit message credits no AI tool
  (`scripts/check_commit_message.py`). If you installed the hooks before this
  check existed, run `uv run pre-commit install` again.

If a hook modifies files, review the changes, stage them, and commit again.
Keep the `ruff-pre-commit` revision aligned with the `ruff` version in
`uv.lock` (Dependabot opens a separate PR for Ruff, but does not change this
file). Never commit real credentials, even in tests. Use clearly fake
fixture values.

## Releasing

Only the owner releases. Tags starting with `v` and published releases cannot be
changed afterwards.

1. Check the model prices in the provider presets, the uv version in
   `action.yml` and `release.yml`, and open Dependabot PRs.
2. In one PR: `uv version X.Y.Z`, the version in
   `docs/installation.md` and `docs/github-action.md` (a test checks them), and in `CHANGELOG.md` a dated
   heading and its link.
3. When every workflow has passed on `main` for that commit, tag it `vX.Y.Z` and
   push the tag. The release workflow checks, builds and publishes.
4. Approve the `pypi` environment, then try
   `uvx --from stackdoctor-cli@latest stackdoctor --version`.

## Git workflow

StackDoctor follows [GitHub Flow](https://docs.github.com/en/get-started/using-github/github-flow):

- `main` is always stable and tested. There is no `develop` branch.
- Create a short-lived branch from an up-to-date `main` for each change:

  ```text
  feat/compose-discovery
  fix/connectivity-validation
  docs/architecture
  chore/project-setup
  ```

- Open a pull request into `main`. PRs are squash-merged and the branch is
  deleted afterwards.
- Do not force-push shared branches or rewrite `main` history.
- Do not credit AI tools in commits, pull requests or docs. The project's
  other rules are in [AGENTS.md](AGENTS.md).

### Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/):

```text
feat: implement service discovery
fix: redact sensitive environment values
test: add configuration validation tests
docs: document MCP integration
ci: configure GitHub Actions
chore: update development tooling
```

## Pull requests

1. Make sure all quality checks pass locally.
2. Push your branch and open a PR into `main`. The PR template asks for a
   summary, related issue, testing performed, security considerations, and
   documentation changes.
3. CI must pass. The `ci-success` check summarizes all CI jobs. The
   `Docker integration` and `Action self-test` workflows also run. They need
   Docker, so they are not part of `ci-success`, but a failure there should be
   investigated before merging.
4. Keep PRs focused. Unrelated changes belong in separate PRs.

## Security

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md),
not in public issues.
