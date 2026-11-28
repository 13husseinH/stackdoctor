"""Regenerate the committed JSON Schemas in docs/schema/ from the models.

Run after changing a model that is part of `ValidationReport` or `Diagnosis`:

    uv run python scripts/update_schema.py

tests/test_schema.py fails while a committed file is out of date.
"""

from pathlib import Path

from stackdoctor.agent.diagnosis import diagnosis_json_schema
from stackdoctor.models import report_json_schema

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "docs" / "schema"
SCHEMAS = {
    "validation-report.schema.json": report_json_schema,
    "diagnosis.schema.json": diagnosis_json_schema,
}


def main() -> None:
    for name, render in SCHEMAS.items():
        (SCHEMA_DIR / name).write_text(render(), encoding="utf-8", newline="\n")
        print(f"Wrote {name}")


if __name__ == "__main__":
    main()
