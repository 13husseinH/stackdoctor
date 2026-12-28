# Fixtures for SD109 to SD113

Like the [fault scenarios](../compose/faults/README.md): `compose.yaml` is broken on
purpose, `config.json` is what Docker Compose v5.8.1 makes of it, and
`expected.json` has the exact findings.
`tests/test_starts_runtime.py` confirms SD109, SD112 and SD113 on a real Docker.
