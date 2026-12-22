# Installing StackDoctor

StackDoctor runs on Linux, macOS and Windows. It needs Python 3.12 or later and
the Docker CLI with Docker Compose 2.3.4 or later. Podman is untested.

The package is **`stackdoctor-cli`**: `stackdoctor` on PyPI is an unrelated project.

## Try it without installing

With [uv](https://docs.astral.sh/uv/), which also gets Python if needed:

```bash
uvx --from stackdoctor-cli stackdoctor validate path/to/project
```

## Install

```bash
uv tool install stackdoctor-cli    # later: uv tool upgrade stackdoctor-cli
```

If your shell cannot find `stackdoctor` afterwards, run `uv tool update-shell` and
open a new terminal.

For [AI diagnosis](usage.md#diagnosing-with-ai), install the extra for your
[provider](providers.md) too. Several can be combined, as in
`"stackdoctor-cli[gemini,openai]"`.

From GitHub:

```bash
uv tool install "stackdoctor-cli @ git+https://github.com/13husseinH/stackdoctor@v1.1.0"
```

Next: [using StackDoctor](usage.md).
