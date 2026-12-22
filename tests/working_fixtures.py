"""The working examples in tests/fixtures/working/, and a fake Compose that serves them."""

from collections.abc import Sequence
from pathlib import Path

from stackdoctor.discovery import ComposeRunner, RunResult

WORKING = Path(__file__).parent / "fixtures" / "working"
WORKING_DIRS = sorted(path.parent for path in WORKING.glob("*/config.json"))


def captured_runner(directory: Path) -> ComposeRunner:
    """Answer each Compose command with the output captured for this example."""

    def read(name: str, fallback: str) -> str:
        path = directory / name
        return path.read_text(encoding="utf-8") if path.exists() else fallback

    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        config = read("config.json", "")
        if "--profiles" in args:
            return RunResult(0, read("profiles.txt", ""), "")
        if "--profile" in args:
            return RunResult(0, read("config.all-profiles.json", config), "")
        return RunResult(0, config, "")

    return runner
