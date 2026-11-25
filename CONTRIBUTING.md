# Contributing to StackDoctor

Thanks for your interest in StackDoctor. The project is in early development,
so expect the workflow below to evolve.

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

### Managing dependencies

Never edit dependency versions by hand. Use uv so `pyproject.toml` and
`uv.lock` stay consistent, and commit both:

```bash
uv add <package>          # runtime dependency
uv add --dev <package>    # development tool
uv lock --upgrade-package <package>
```

Only add dependencies the current milestone actually needs.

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

**Windows note:** if Windows Smart App Control or another application-control
policy blocks `.venv\Scripts\mypy.exe`, run `uv run python -m mypy` instead.
It runs the same type checker.

## Pre-commit hooks

`.pre-commit-config.yaml` runs on every commit:

- file hygiene (trailing whitespace, final newline, YAML/TOML validity,
  large files, merge-conflict markers, private keys),
- Ruff lint and format,
- [Gitleaks](https://github.com/gitleaks/gitleaks) secret detection on staged
  changes.

If a hook modifies files, review the changes, stage them, and commit again.
Keep the `ruff-pre-commit` revision aligned with the `ruff` version in
`uv.lock`. Never commit real credentials, even in tests. Use clearly fake
fixture values.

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
3. CI must pass. The `ci-success` check summarizes all CI jobs.
4. Keep PRs focused. Unrelated changes belong in separate PRs.

## Security

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md),
not in public issues.
