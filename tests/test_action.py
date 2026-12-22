"""Tests for the script in action.yml, without GitHub."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

ACTION = Path(__file__).parent.parent / "action.yml"


def test_the_checked_repository_cannot_replace_python_modules(tmp_path: Path) -> None:
    # The step runs in the user's workspace, where a json.py could be planted.
    code = re.search(r"python (?P<args>.*?-c '[^']+')", ACTION.read_text(encoding="utf-8"))
    assert code is not None
    marker = tmp_path / "was-run"
    (tmp_path / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    report = tmp_path / "report.json"
    counts = {"error_count": 2, "warning_count": 1, "unchecked_count": 3}
    report.write_text(json.dumps(counts), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, *shlex.split(code["args"]), str(report)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert not marker.exists()
    assert result.stdout.split() == ["errors=2", "warnings=1", "unchecked=3"]
