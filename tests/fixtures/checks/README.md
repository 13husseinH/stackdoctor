# Fixtures for SD109 to SD112

Like the [fault scenarios](../compose/faults/README.md): `compose.yaml` is broken on
purpose, `config.json` is what Docker Compose v5.8.1 makes of it, and
`expected.json` has the exact findings. They are not part of the benchmark.
`tests/test_starts_runtime.py` confirms SD109 and SD112 on a real Docker.
