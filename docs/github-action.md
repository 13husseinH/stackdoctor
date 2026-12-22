# GitHub Action

StackDoctor's action runs `stackdoctor validate` on a Docker Compose project in
a GitHub Actions workflow. Each finding shows as an annotation on the Compose
file, the findings table goes to the job summary, and the step fails when
there are findings at or above `fail-on`.

It is **deterministic and read-only**: no AI, no API key, no secrets, and
nothing is started or changed. With `live: true` it also inspects the
containers your workflow started.

## Usage

```yaml
name: Compose checks

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: 13husseinH/stackdoctor@v1.0.1
        with:
          path: deploy            # the directory with compose.yaml
```

**Pin a release tag or, better, a full commit SHA**, for example
`13husseinH/stackdoctor@<commit-sha> # v1.0.1`. There is no moving `v1`
tag. A commit SHA cannot be moved by anyone, so the code you reviewed is the
code that runs.

The action needs **Linux runners** (`ubuntu-latest`), which ship the Docker
CLI with Compose v2. StackDoctor reads the project with `docker compose
config`, so no Docker daemon is needed unless `live` is on.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `path` | `.` | Directory of the Compose project, relative to the workspace. |
| `files` | Compose's own lookup | Compose files, one per line, relative to `path` (like `-f`). |
| `fail-on` | `error` | Lowest severity that fails the step: `error` or `warning`. |
| `live` | `false` | `true` also checks the running containers: state, health, networks, published ports and known errors in PostgreSQL's logs. |
| `live-timeout` | 60 | Total seconds allowed for the live checks. |

## Outputs

| Output | Meaning |
|---|---|
| `exit-code` | 0 no findings at or above `fail-on`, 1 such findings, 2 invalid input, 3 the project could not be discovered, 4 live checks could not run, 70 an internal error (new in 1.1). An annotation gives the reason for 2 and higher. |
| `errors`, `warnings` | Numbers of findings. |
| `unchecked` | Number of connections that couldn't be checked. They never fail the step. New in 1.1. |
| `report` | Path of the JSON report (in a new directory under `$RUNNER_TEMP` for each run), for `actions/upload-artifact`. Empty if there is none. Its format is the [validation report schema](schema/validation-report.schema.json). |

To keep going after findings and decide later, add `continue-on-error: true`
and read `steps.<id>.outputs.exit-code`.

## Checking a deployed stack (`live`)

Start the project first; the action only looks at it:

```yaml
      - name: Start the stack
        run: docker compose --project-directory deploy up -d --wait
      - uses: 13husseinH/stackdoctor@v1.0.1
        with:
          path: deploy
          live: "true"
      - name: Stop the stack
        if: always()
        run: docker compose --project-directory deploy down -v
```

The live checks are read-only. Probe containers (`stackdoctor validate --live
--probe`) are not offered by the action.

## What it shows

- **Annotations** on the Compose file (the first of `files`, or the file
  Compose would pick). They have no line number: `docker compose config`, which
  StackDoctor reads, does not keep one. If there are connections StackDoctor
  couldn't check, one notice gives their number.
- **The job summary**: a table of findings with their evidence, and a table of
  the connections that couldn't be checked, with the reasons.
- **The log**: the full text report.

Recognized secrets never appear: the configuration is redacted inside
StackDoctor before anything is printed (see
[the limits](known-issues.md#secrets-that-redaction-cannot-recognize)). Configuration values are treated as untrusted
text. They are escaped in annotations and the summary, and the log's report
is printed with workflow commands turned off, so a value cannot act as a
workflow command.

## How it runs

The action is a composite action. It sets up uv (pinned to a commit and a uv
version), then runs StackDoctor from the action's own files with the exact
dependency versions in its `uv.lock`, in a virtual environment inside the
action's directory. It does not use the uv cache or your repository's
virtual environment. Like any use of `astral-sh/setup-uv`, it leaves uv on the
`PATH` and uv's install directories in the environment of later steps. Inputs
reach the script only through environment variables, so an input value
cannot inject shell code.

The action's own workflow,
[`action-selftest.yml`](../.github/workflows/action-selftest.yml), runs it on
the test fixtures for every change: a healthy project, a faulty one, an
invalid input, and a live project.

## Optional: an AI diagnosis when validation fails

The action never calls an AI model. If you want StackDoctor's agent to explain
the failure, add a separate job that runs only when validation failed and
only where your API key is available. This example uses Gemini; the
[providers](providers.md) page lists the others.

```yaml
  diagnose:
    needs: validate
    # Only when validation failed, and not for pull requests from forks
    # (they get no secrets).
    if: failure() && github.event.pull_request.head.repo.fork != true
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d # v10.4.0
      - name: Diagnose with StackDoctor's agent
        env:
          STACKDOCTOR_GEMINI_API_KEY: ${{ secrets.STACKDOCTOR_GEMINI_API_KEY }}
        run: |
          uvx --from "stackdoctor-cli[gemini]==1.0.1" \
            stackdoctor diagnose deploy --provider gemini --max-cost 0.05
```

- **The key** is a repository secret, read only from
  `STACKDOCTOR_GEMINI_API_KEY`. GitHub masks it in logs, and StackDoctor
  never prints it or passes it to its tool server.
- **Data**: redacted configuration is sent to the provider you choose. On
  the Gemini API free tier, Google may use what it receives to improve its
  products.
- **Cost** is capped per run (`--max-cost`, in USD, from the model's
  published price). Every run is also bounded by tool calls, time and tokens.
- **Never use `pull_request_target`** for this: it runs with secrets on code
  from a fork.
- The diagnosis is a supported explanation, not proof. Its claims cite the
  collected evidence, and StackDoctor checks every citation.
