"""Render the README's terminal demo from a real StackDoctor run.

Runs `stackdoctor validate` on a bundled fault scenario and saves the output,
unchanged, as a terminal-style SVG in `docs/assets/`. Needs the Docker CLI
with the Compose plugin (the same as `validate`). Rerun it after changing the
validate output:

    uv run python scripts/render_demo.py
"""

import subprocess
import sys
from pathlib import Path

from rich.console import Console
from rich.text import Text

ROOT = Path(__file__).resolve().parent.parent
SCENARIO = "tests/fixtures/compose/faults/unknown-host"
OUTPUT = ROOT / "docs" / "assets" / "demo-validate.svg"
WIDTH = 100


def main() -> int:
    command = ["stackdoctor", "validate", SCENARIO]
    result = subprocess.run(
        [sys.executable, "-m", *command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    # Exit code 1 means "findings", which is what the demo shows.
    if result.returncode != 1 or not result.stdout:
        print(f"unexpected result (exit {result.returncode}):\n{result.stderr}", file=sys.stderr)
        return 1

    console = Console(record=True, width=WIDTH, force_terminal=True, color_system="truecolor")
    console.print(Text("$ ", style="bold green") + Text(" ".join(command), style="bold"))
    # Plain text, no highlighting: the CLI prints no colors, so neither does the demo.
    console.print(Text(result.stdout.rstrip("\n")), highlight=False)
    svg = console.export_svg(title="stackdoctor validate")
    # LF line endings and no trailing spaces, so the pre-commit hooks accept it as is.
    lines = [line.rstrip() for line in svg.splitlines()]
    OUTPUT.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
