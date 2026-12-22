# Documentation

**Use it**

- [Installation](installation.md): requirements, install, upgrade
- [Usage](usage.md): every command, the rules, the AI diagnosis, the MCP server
  and exit codes
- [GitHub Action](github-action.md): check every pull request
- [Live checks](live-checks.md): what `--live` and `--probe` look at
- [LLM providers](providers.md): keys, models and prices for `diagnose`

**Understand it**

- [Fault scenarios](fault-scenarios.md): each rule, with what goes wrong at runtime
- [Known issues](known-issues.md): limits, and which secrets are not recognized
- [Architecture](architecture.md): how it is built, and why
- [Corpus review](corpus-review.md): the result on 39 real-world projects
- [Benchmark](benchmark.md) and its [results](comparison/m6-results.md): how well
  the AI diagnosis works

## Third-party material

StackDoctor contains no third-party source code; its dependencies are installed
separately under their own licenses. The test corpus derived from
[docker/awesome-compose](https://github.com/docker/awesome-compose) is CC0-1.0 (see
[its README](../tests/corpus/README.md)).
