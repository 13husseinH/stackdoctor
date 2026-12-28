<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/banner-dark.svg">
    <img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/banner-light.svg" alt="StackDoctor. Healthy containers. Broken connections?" width="640">
  </picture>
</p>

<p align="center"><strong>Careful, offline checks for Docker Compose projects. No AI, no API key.</strong></p>

<p align="center">
  <a href="https://pypi.org/project/stackdoctor-cli/"><img src="https://img.shields.io/pypi/v/stackdoctor-cli?style=flat-square&amp;color=059669&amp;label=PyPI" alt="Version on PyPI"></a>
  <a href="https://github.com/13husseinH/stackdoctor/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/13husseinH/stackdoctor/ci.yml?branch=main&amp;style=flat-square&amp;label=tests" alt="Test status"></a>
  <a href="https://github.com/13husseinH/stackdoctor/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/stackdoctor-cli?style=flat-square&amp;color=334155" alt="License: Apache 2.0"></a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/why-story-dark.svg">
    <img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/why-story-light.svg" alt="Five containers that all have a problem. db failed first. api, worker and scheduler have no database, and web waits for api. stackdoctor why says: look at db." width="760">
  </picture>
</p>

<p align="center">Five services have a problem, but only <strong>one failed first</strong>.<br>StackDoctor looks for that one.</p>

## Try it

`why` needs a running project. Start yours, then run this in its folder, with [uv](https://docs.astral.sh/uv/) and Docker Compose:

```bash
uvx --from stackdoctor-cli stackdoctor why
```

<p align="center">
  <img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/why-demo.svg" alt="Terminal output of stackdoctor why: the likely first failure is db, which keeps restarting. Its log says that the database files are incompatible with the server. Affected are worker, scheduler and api, which cannot find db, and web, which waits for api." width="760">
</p>

<p align="center">Real output of a <a href="https://github.com/13husseinH/stackdoctor/blob/main/scripts/demo/run.sh">demo project</a>: PostgreSQL went from 16 to 17, but its data volume is still from 16.</p>

**`why` is experimental.** On rebuilt real problems it was right in 12 of 15 cases, then in 5 of 7, without a false alarm on the fixed versions. In the second test it only tied with reading the last 40 log lines, which also got 5 of 7. Both tests were before 2.2.0, which changes some of its answers. [The results, and what it missed](https://github.com/13husseinH/stackdoctor/blob/main/docs/accuracy.md#what-broke-first).

Not running yet? `validate` checks the Compose files and starts nothing:

```bash
uvx --from stackdoctor-cli stackdoctor validate
```

<p align="center"><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/installation.md">Install it</a> on Linux, macOS or Windows</p>

## What it finds

`validate` looks for these mistakes in your Compose files:

<table align="center">
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-host.svg" alt="" width="40" height="40"><br><strong>Wrong hostname</strong><br><code>postgress</code> instead of <code>postgres</code></td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-port.svg" alt="" width="40" height="40"><br><strong>Host port used inside</strong><br><code>db:5433</code> instead of <code>db:5432</code></td>
  </tr>
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-network.svg" alt="" width="40" height="40"><br><strong>No shared network</strong><br>The services cannot see each other.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-login.svg" alt="" width="40" height="40"><br><strong>Login mismatch</strong><br>PostgreSQL, MySQL, MariaDB or RabbitMQ.</td>
  </tr>
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-health.svg" alt="" width="40" height="40"><br><strong>Missing health check</strong><br>A service waits for one that does not exist.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-localhost.svg" alt="" width="40" height="40"><br><strong><code>localhost</code> in a container</strong><br>It means the container itself.</td>
  </tr>
</table>

<p align="center"><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#rules">All rules</a> · <a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#what-it-checks-and-what-it-doesnt">What it doesn't check</a></p>

<p align="center"><code>validate</code> finds some problems, not most: <a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/accuracy.md">3 of 30 in the last test</a>, just before 2.0. A clean result doesn't prove that a project works.</p>

## Why trust it

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/steps-dark.svg">
    <img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/steps-light.svg" alt="How it works: read compose.yaml, hide secrets, check rules, show evidence." width="760">
  </picture>
</p>

<table align="center">
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-rules.svg" alt="" width="40" height="40"><br><strong>Offline, no AI</strong><br>Plain rules, no API key, <a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#what-leaves-your-machine">nothing sent</a>.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-read.svg" alt="" width="40" height="40"><br><strong>Read-only</strong><br>Never changes your project.</td>
  </tr>
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-evidence.svg" alt="" width="40" height="40"><br><strong>Shows evidence</strong><br>Every finding points at the exact setting.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-lock.svg" alt="" width="40" height="40"><br><strong>Hides secrets it recognizes</strong><br>Not every secret: <a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/known-issues.md#secrets-that-redaction-cannot-recognize">known limits</a>.</td>
  </tr>
</table>

## Do more

<table align="center">
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-live.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/live-checks.md"><code>--live</code></a></strong><br>Also checks the running containers.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-scan.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#scanning-a-project"><code>scan</code></a></strong><br>Maps services, networks and dependencies.</td>
  </tr>
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-action.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/github-action.md">GitHub Action</a></strong><br>Checks your pull requests.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-mcp.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/usage.md#mcp-server"><code>mcp</code></a></strong><br>Gives your own AI app the same checks.</td>
  </tr>
  <tr>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-docs.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/README.md">Documentation</a></strong><br>Every command, rule and limit.</td>
    <td width="420" valign="top"><img src="https://raw.githubusercontent.com/13husseinH/stackdoctor/main/docs/assets/readme/icon-chart.svg" alt="" width="40" height="40"><br><strong><a href="https://github.com/13husseinH/stackdoctor/blob/main/docs/accuracy.md">How well does it work?</a></strong><br>Results on real problems.</td>
  </tr>
</table>

<p align="center">With <code>mcp</code>, the results go to the AI app you connect, and to the AI service it uses.</p>

---

<p align="center">
  <a href="https://github.com/13husseinH/stackdoctor/blob/main/CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/13husseinH/stackdoctor/blob/main/CONTRIBUTING.md">Contributing</a> ·
  <a href="https://github.com/13husseinH/stackdoctor/blob/main/SECURITY.md">Security</a> ·
  <a href="https://github.com/13husseinH/stackdoctor/blob/main/LICENSE">Apache 2.0</a>
</p>
