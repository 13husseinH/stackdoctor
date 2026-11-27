"""Regenerate docs/schema/validation-report.schema.json from the models.

Run after changing a model that is part of `ValidationReport`:

    uv run python scripts/update_schema.py

tests/test_schema.py fails while the committed file is out of date.
"""

from pathlib import Path

from stackdoctor.models import report_json_schema

SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent / "docs" / "schema" / ("validation-report.schema.json")
)


def main() -> None:
    SCHEMA_PATH.write_text(report_json_schema(), encoding="utf-8", newline="\n")
    print(f"Wrote {SCHEMA_PATH.name}")


if __name__ == "__main__":
    main()
