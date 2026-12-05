"""The safety net on automated form filling.

The Form Agent is told never to touch a password, a national ID, a legal
attestation or a demographic question. A prompt is not a guarantee, so
`sanitise_plan` enforces the same rules in code: the page's own reading of
each field wins over the model's, and anything the page did not offer is
dropped rather than typed somewhere unexpected.
"""

from __future__ import annotations

from jobpilot.agents.apply import sanitise_plan


def field(selector, *, label="", kind="text", sensitive=False, attestation=False, max_length=None):
    return {
        "selector": selector,
        "label": label or selector,
        "kind": kind,
        "sensitive": sensitive,
        "attestation": attestation,
        "max_length": max_length,
        "required": False,
    }


def inspection(*fields):
    return {"fields": list(fields), "file_inputs": [], "url": "https://boards.example.com/x"}


def plan(*fills):
    return {"fills": list(fills), "open_questions": [], "notes": ""}


def fill(selector, value, kind="text"):
    return {"selector": selector, "value": value, "kind": kind}


class TestSelectorGrounding:
    def test_a_field_on_the_page_is_filled(self):
        safe, rejected = sanitise_plan(
            plan(fill("#name", "Asha Rao")), inspection(field("#name", label="Full name"))
        )
        assert len(safe) == 1
        assert safe[0]["value"] == "Asha Rao"
        assert rejected == []

    def test_an_invented_selector_is_dropped(self):
        safe, rejected = sanitise_plan(
            plan(fill("#does-not-exist", "x")), inspection(field("#name"))
        )
        assert safe == []
        assert len(rejected) == 1
        assert "not on the page" in rejected[0]["reason"]

    def test_only_the_invented_ones_are_dropped(self):
        safe, rejected = sanitise_plan(
            plan(fill("#name", "Asha"), fill("#ghost", "x")),
            inspection(field("#name")),
        )
        assert [item["selector"] for item in safe] == ["#name"]
        assert [item["selector"] for item in rejected] == ["#ghost"]

    def test_an_empty_plan_is_fine(self):
        assert sanitise_plan(plan(), inspection(field("#name"))) == ([], [])

    def test_a_plan_against_an_empty_page_fills_nothing(self):
        safe, rejected = sanitise_plan(plan(fill("#name", "x")), inspection())
        assert safe == []
        assert len(rejected) == 1

    def test_missing_keys_do_not_crash(self):
        assert sanitise_plan({}, {}) == ([], [])


class TestSensitiveFields:
    def test_a_sensitive_field_is_never_filled(self):
        safe, rejected = sanitise_plan(
            plan(fill("#ssn", "123-45-6789")),
            inspection(field("#ssn", label="Social security number", sensitive=True)),
        )
        assert safe == []
        assert "sensitive" in rejected[0]["reason"]
        assert rejected[0]["label"] == "Social security number"

    def test_the_page_overrides_a_model_that_thinks_it_is_safe(self):
        """The model may mark it plain text; the page's reading wins."""
        safe, rejected = sanitise_plan(
            plan({"selector": "#pw", "value": "hunter2", "kind": "text", "sensitive": False}),
            inspection(field("#pw", label="Password", sensitive=True)),
        )
        assert safe == []
        assert rejected

    def test_an_attestation_is_left_for_the_candidate(self):
        safe, rejected = sanitise_plan(
            plan(fill("#certify", "true", kind="checkbox")),
            inspection(
                field("#certify", label="I certify the above is true", attestation=True)
            ),
        )
        assert safe == []
        assert "yours to tick" in rejected[0]["reason"]

    def test_a_field_both_sensitive_and_attesting_is_reported_once(self):
        safe, rejected = sanitise_plan(
            plan(fill("#x", "y")),
            inspection(field("#x", sensitive=True, attestation=True)),
        )
        assert safe == []
        assert len(rejected) == 1

    def test_ordinary_fields_pass_alongside_blocked_ones(self):
        safe, rejected = sanitise_plan(
            plan(
                fill("#name", "Asha Rao"),
                fill("#ssn", "123-45-6789"),
                fill("#email", "asha@example.com"),
            ),
            inspection(
                field("#name"),
                field("#ssn", sensitive=True),
                field("#email"),
            ),
        )
        assert {item["selector"] for item in safe} == {"#name", "#email"}
        assert [item["selector"] for item in rejected] == ["#ssn"]


class TestFieldKindAndLength:
    def test_the_pages_kind_wins(self):
        safe, _ = sanitise_plan(
            plan(fill("#country", "India", kind="text")),
            inspection(field("#country", kind="select")),
        )
        assert safe[0]["kind"] == "select"

    def test_the_models_kind_is_used_when_the_page_gives_none(self):
        page_field = field("#x")
        page_field["kind"] = ""
        safe, _ = sanitise_plan(plan(fill("#x", "v", kind="textarea")), inspection(page_field))
        assert safe[0]["kind"] == "textarea"

    def test_text_defaults_when_neither_says(self):
        page_field = field("#x")
        page_field["kind"] = ""
        safe, _ = sanitise_plan(
            plan({"selector": "#x", "value": "v"}), inspection(page_field)
        )
        assert safe[0]["kind"] == "text"

    def test_a_long_value_is_truncated_to_the_fields_limit(self):
        safe, _ = sanitise_plan(
            plan(fill("#why", "x" * 500)),
            inspection(field("#why", kind="textarea", max_length=100)),
        )
        assert len(safe[0]["value"]) == 100

    def test_a_short_value_is_untouched(self):
        safe, _ = sanitise_plan(
            plan(fill("#why", "short answer")),
            inspection(field("#why", max_length=100)),
        )
        assert safe[0]["value"] == "short answer"

    def test_a_non_string_value_is_not_truncated(self):
        safe, _ = sanitise_plan(
            plan({"selector": "#yes", "value": True, "kind": "checkbox"}),
            inspection(field("#yes", kind="checkbox", max_length=5)),
        )
        assert safe[0]["value"] is True

    def test_the_original_plan_is_not_mutated(self):
        original = fill("#country", "India", kind="text")
        sanitise_plan(plan(original), inspection(field("#country", kind="select")))
        assert original["kind"] == "text"
