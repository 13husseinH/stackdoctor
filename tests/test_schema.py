"""The committed JSON Schema must match the models."""

import json
from pathlib import Path

from stackdoctor.models import REPORT_SCHEMA_VERSION, report_json_schema

SCHEMA_PATH = Path(__file__).parent.parent / "docs" / "schema" / "validation-report.schema.json"


def test_committed_schema_is_up_to_date() -> None:
    committed = SCHEMA_PATH.read_text(encoding="utf-8")

    assert committed == report_json_schema(), (
        "docs/schema/validation-report.schema.json is out of date; "
        "run `uv run python scripts/update_schema.py`"
    )


def test_schema_describes_the_versioned_report() -> None:
    schema = json.loads(report_json_schema())

    assert schema["title"] == "ValidationReport"
    assert schema["properties"]["schema_version"]["default"] == REPORT_SCHEMA_VERSION
    assert {"evidence", "findings"} <= set(schema["properties"])
    assert "EvidenceItem" in schema["$defs"]
