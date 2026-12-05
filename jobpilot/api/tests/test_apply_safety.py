"""The safety net on automated form filling.

The Form Agent is told never to touch a password, a national ID, a legal
attestation or a demographic question. A prompt is not a guarantee, so
`sanitise_plan` enforces the same rules in code: the page's own reading of
each field wins over the model's, and anything the page did not offer is
dropped rather than typed somewhere unexpected.
"""

from __future__ import annotations

from jobpilot.agents.apply import sanitise_plan
from jobpilot.pipelines import apply as apply_pipeline
from jobpilot.services import browser as browser_service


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


class TestGrouping:
    """Every prepared application must land in exactly one bucket.

    The bug this guards: parking only when something was ready to submit
    stranded the common case — a form filled in correctly with two
    questions only the candidate can answer — and reported "0 applications".
    """

    @staticmethod
    def record(status: str, route: str = "auto_form") -> dict[str, object]:
        return {"application_id": status, "status": status, "route": route}

    def test_each_record_lands_in_one_group(self):
        prepared = [
            self.record("awaiting_approval"),
            self.record("needs_input"),
            self.record("manual_handoff", route="manual_handoff"),
            self.record("blocked"),
        ]
        groups = apply_pipeline._group(prepared)
        assert [item["status"] for item in groups["ready"]] == ["awaiting_approval"]
        assert [item["status"] for item in groups["needs_input"]] == ["needs_input"]
        assert [item["status"] for item in groups["handoff"]] == ["manual_handoff"]
        assert [item["status"] for item in groups["blocked"]] == ["blocked"]
        assert sum(len(items) for items in groups.values()) == len(prepared)

    def test_route_decides_handoff_before_status(self):
        # A blocklisted board is a hand-off even if the status says otherwise.
        groups = apply_pipeline._group(
            [self.record("awaiting_approval", route="blocked")]
        )
        assert groups["handoff"] and not groups["ready"]

    def test_an_unknown_status_is_not_silently_dropped(self):
        groups = apply_pipeline._group([self.record("something_new")])
        assert len(groups["blocked"]) == 1

    def test_needs_input_alone_still_reports_the_work(self):
        groups = apply_pipeline._group([self.record("needs_input")])
        described = apply_pipeline._describe_outcome(groups)
        assert "Prepared 1 application(s)" in described
        assert "answers only you can give" in described

    def test_the_summary_does_not_promise_a_submission_that_cannot_happen(self):
        groups = apply_pipeline._group([self.record("needs_input")])
        summary = apply_pipeline._approval_summary(groups)
        assert "No application is ready to submit yet." in summary
        assert "need an answer from you first" in summary

    def test_the_summary_counts_what_is_ready(self):
        groups = apply_pipeline._group(
            [self.record("awaiting_approval"), self.record("needs_input")]
        )
        summary = apply_pipeline._approval_summary(groups)
        assert summary.startswith("1 application(s) filled in and ready to submit.")

    def test_nothing_prepared_says_so(self):
        assert apply_pipeline._describe_outcome(apply_pipeline._group([])) == (
            "Nothing could be prepared."
        )


class TestBlockerDescription:
    """When the page refuses to submit, say which field stopped it.

    "Submitted the form but found no confirmation message" is true and
    useless. The usual cause is a required tick-box the plan left alone on
    purpose, and the candidate needs to be told which one.
    """

    def test_named_fields_are_listed(self):
        described = browser_service.describe_blockers(
            [
                {
                    "selector": "#certify",
                    "label": "I certify that the information provided is accurate",
                    "message": "Please tick this box if you want to proceed.",
                    "kind": "checkbox",
                }
            ]
        )
        assert "I certify that the information provided is accurate" in described
        assert "Please tick this box" in described
        assert "left for you on purpose" in described

    def test_unlabelled_blockers_fall_back_to_the_generic_message(self):
        assert browser_service.describe_blockers(
            [{"selector": "#x", "label": "", "message": "", "kind": "text"}]
        ) == ""

    def test_nothing_invalid_means_no_message(self):
        assert browser_service.describe_blockers([]) == ""

    def test_the_list_is_capped(self):
        blockers = [
            {"selector": f"#f{index}", "label": f"Field {index}", "message": "", "kind": "text"}
            for index in range(12)
        ]
        described = browser_service.describe_blockers(blockers)
        assert "Field 5" in described
        assert "Field 6" not in described


class TestMergeBlockers:
    """The page decides what is blocking, not the form agent.

    Two bugs this guards. The planner's interview-prep questions used to be
    marked required and held back a form that was completely filled in — "How
    did you hear about this role?" is not a field on the page. And a field the
    page is waiting on could go unlisted entirely if the agent had not raised
    a question about it.
    """

    def test_a_page_blocker_marks_its_question_required(self):
        merged = apply_pipeline._merge_blockers(
            [{"selector": "#why", "label": "Why here?", "required": False}],
            [{"selector": "#why", "label": "Why here?", "message": "Fill this in."}],
        )
        assert merged[0]["required"] is True

    def test_a_question_the_page_accepts_stops_being_required(self):
        merged = apply_pipeline._merge_blockers(
            [{"selector": "#why", "label": "Why here?", "required": True}],
            [],
        )
        assert merged[0]["required"] is False

    def test_preparation_questions_are_left_alone(self):
        merged = apply_pipeline._merge_blockers(
            [
                {
                    "selector": "",
                    "label": "How did you hear about this role?",
                    "required": False,
                    "kind": "preparation",
                }
            ],
            [{"selector": "#certify", "label": "I certify", "message": "Tick this."}],
        )
        prep = next(item for item in merged if item["kind"] == "preparation")
        assert prep["required"] is False

    def test_an_unlisted_blocker_is_added(self):
        merged = apply_pipeline._merge_blockers(
            [],
            [
                {
                    "selector": "#certify",
                    "label": "I certify the information is accurate",
                    "message": "Please tick this box.",
                }
            ],
        )
        assert len(merged) == 1
        assert merged[0]["kind"] == "page_blocker"
        assert merged[0]["required"] is True
        assert merged[0]["question"] == "Please tick this box."

    def test_a_blocker_is_not_listed_twice(self):
        merged = apply_pipeline._merge_blockers(
            [{"selector": "#why", "label": "Why here?", "required": False}],
            [{"selector": "#why", "label": "Why here?", "message": "Fill this in."}],
        )
        assert len(merged) == 1

    def test_a_blocker_with_no_selector_is_still_shown(self):
        merged = apply_pipeline._merge_blockers(
            [], [{"selector": "", "label": "Something", "message": "Required."}]
        )
        assert len(merged) == 1 and merged[0]["required"] is True
