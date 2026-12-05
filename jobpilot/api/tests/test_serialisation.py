"""Making a database row safe to send.

A NUMERIC column arrives from asyncpg as a Decimal, and FastAPI serialises a
Decimal as a JSON *string*. For a salary that means the browser receives
"4.20E+6" instead of 4200000, which no client can use without parsing
scientific notation back out — the job board rendered "INR 4.20E+6–5.50E+6"
before this was fixed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from jobpilot.routers.deps import stringify


class TestStringify:
    def test_decimal_becomes_a_number(self):
        row = stringify({"salary_min": Decimal("4200000")})
        assert row["salary_min"] == 4_200_000.0
        assert isinstance(row["salary_min"], float)

    def test_a_decimal_in_scientific_form_is_still_a_number(self):
        """Regression: Decimal("4.20E+6") stringifies to "4.20E+6"."""
        row = stringify({"salary_min": Decimal("4.20E+6")})
        assert row["salary_min"] == 4_200_000.0
        assert "E" not in json.dumps(row)

    def test_decimals_inside_a_list_are_converted(self):
        row = stringify({"bands": [Decimal("1.5"), Decimal("2.5"), "text"]})
        assert row["bands"] == [1.5, 2.5, "text"]

    def test_uuid_becomes_a_string(self):
        value = uuid4()
        assert stringify({"id": value})["id"] == str(value)

    def test_datetime_becomes_iso8601(self):
        when = datetime(2026, 3, 1, 12, 30, tzinfo=timezone.utc)
        assert stringify({"created_at": when})["created_at"] == when.isoformat()

    def test_none_and_plain_values_pass_through(self):
        row = stringify({"a": None, "b": 1, "c": "x", "d": True, "e": 1.5})
        assert row == {"a": None, "b": 1, "c": "x", "d": True, "e": 1.5}

    def test_nested_dicts_are_left_alone(self):
        """JSONB columns decode to real dicts and are already JSON-safe."""
        payload = {"nested": {"key": "value"}}
        assert stringify(payload)["nested"] == {"key": "value"}

    def test_the_whole_row_survives_json_encoding(self):
        row = stringify(
            {
                "id": uuid4(),
                "salary_min": Decimal("4.20E+6"),
                "salary_max": Decimal("5500000.00"),
                "posted_at": datetime.now(timezone.utc),
                "verdict": "possible",
                "scores": [Decimal("1"), Decimal("2")],
            }
        )
        decoded = json.loads(json.dumps(row))
        assert decoded["salary_min"] == 4_200_000.0
        assert decoded["salary_max"] == 5_500_000.0
        assert isinstance(decoded["id"], str)

    def test_an_empty_row(self):
        assert stringify({}) == {}


class TestErrorDescription:
    """What the user is shown when a run fails."""

    def test_a_pipeline_error_is_shown_as_written(self):
        from jobpilot.pipelines.base import PipelineError
        from jobpilot.worker import describe

        message = (
            "No listings came back from any source. Check COMPANY_BOARDS, or "
            "add credentials for an aggregator."
        )
        assert describe(PipelineError(message)) == message
        assert "PipelineError" not in describe(PipelineError(message))

    def test_a_bug_keeps_its_class_name(self):
        """"KeyError: 'title'" says more than "'title'"."""
        from jobpilot.worker import describe

        assert describe(KeyError("title")) == "KeyError: 'title'"
        assert describe(ValueError("bad input")) == "ValueError: bad input"

    def test_an_empty_pipeline_error_still_says_something(self):
        from jobpilot.pipelines.base import PipelineError
        from jobpilot.worker import describe

        assert describe(PipelineError()) == "the run failed without saying why"

    def test_a_subclass_of_pipeline_error_is_also_shown_bare(self):
        from jobpilot.pipelines.base import PipelineError
        from jobpilot.worker import describe

        class ApplyBlocked(PipelineError):
            pass

        assert describe(ApplyBlocked("this board forbids it")) == "this board forbids it"
