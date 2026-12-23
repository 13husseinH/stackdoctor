# Working examples

Compose projects that work, but contain host names or localhost addresses that
look like mistakes. `validate` must pass on all of them, even with
`--fail-on warning`, and must say what it couldn't check.

They are kept apart from the test projects in `tests/fixtures/compose/`, most of
which have a fault.

Each folder has `compose.yaml`, the captured output of
`docker compose config --format json` (`config.json`), and `expected.json` with
the exact findings (always none) and the exact unchecked connections.
`inactive-profile` also has the output of the two extra commands StackDoctor
runs when a host matches nothing: `profiles.txt` (`config --profiles`) and
`config.all-profiles.json` (`--profile '*' config --format json`).

All credentials are fake `SD_FAKE_SENTINEL_` values. Nothing here is started.
