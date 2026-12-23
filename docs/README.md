# Documentation

**Use it**

- [Installation](installation.md): requirements, install, upgrade
- [Usage](usage.md): every command, the rules, the MCP server and exit codes
- [GitHub Action](github-action.md): check every pull request
- [Live checks](live-checks.md): what `--live` and `--probe` look at

**Understand it**

- [Fault scenarios](fault-scenarios.md): each rule, with what goes wrong at runtime
- [Known issues](known-issues.md): limits, and which secrets are not recognized
- [Architecture](architecture.md): how it is built, and why
- [How well does it work?](accuracy.md): what it found and missed on 60 real problems
- [Corpus review](corpus-review.md): the result on 39 real-world projects
- [The removed AI diagnosis](benchmark.md): its results, and why it is gone

## Third-party material

StackDoctor contains no third-party source code; its dependencies are installed
separately under their own licenses. The test corpus derived from
[docker/awesome-compose](https://github.com/docker/awesome-compose) is CC0-1.0 (see
[its README](../tests/corpus/README.md)).
