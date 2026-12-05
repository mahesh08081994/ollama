"""Patching the resume.

Two properties decide whether this platform can be trusted with a resume:

1. Nothing is written without evidence. A model that invents a credential gets
   the candidate caught in an interview, so the refusal is enforced in code
   and not only asked for in a prompt.
2. Indices stay valid. Suggestions arrive as a batch against one snapshot, so
   applying one must not silently move the target of the next.
"""

from __future__ import annotations

import pytest

from jobpilot.models import ResumeContent
from jobpilot.services.resume_patch import (
    PatchError,
    apply_suggestions,
    diff_preview,
)
from .factories import evidence


def suggestion(path, after, *, kind="rewrite", before="", with_evidence=True, sid=None):
    item = {
        "id": sid or path,
        "path": path,
        "kind": kind,
        "after_text": after,
        "before_text": before,
        "rationale": "because the test says so",
        "confidence": 0.9,
    }
    if with_evidence:
        item["evidence"] = evidence()
    return item


class TestEvidenceEnforcement:
    def test_a_suggestion_without_evidence_is_refused(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("summary", "Rewritten summary.", with_evidence=False)]
        )
        assert outcome.applied == []
        assert len(outcome.skipped) == 1
        assert "no evidence" in outcome.skipped[0][1]
        assert patched.summary == resume.summary

    def test_an_empty_evidence_list_is_refused(self, resume):
        item = suggestion("summary", "New.", with_evidence=False)
        item["evidence"] = []
        _, outcome = apply_suggestions(resume, [item])
        assert outcome.applied == []

    def test_evidence_missing_a_reference_is_refused(self, resume):
        item = suggestion("summary", "New.", with_evidence=False)
        item["evidence"] = [{"source": "resume"}]
        _, outcome = apply_suggestions(resume, [item])
        assert outcome.applied == []
        assert "no evidence" in outcome.skipped[0][1]

    def test_evidence_missing_a_source_is_refused(self, resume):
        item = suggestion("summary", "New.", with_evidence=False)
        item["evidence"] = [{"reference": "experience/0"}]
        _, outcome = apply_suggestions(resume, [item])
        assert outcome.applied == []

    def test_evidence_as_a_json_string_is_accepted(self, resume):
        """The DB round-trips JSONB; a string here is a serialisation artefact."""
        import json

        item = suggestion("summary", "A new summary.", with_evidence=False)
        item["evidence"] = json.dumps(evidence())
        patched, outcome = apply_suggestions(resume, [item])
        assert outcome.applied, outcome.skipped
        assert patched.summary == "A new summary."

    def test_the_gate_can_be_opened_deliberately(self, resume):
        """Used only where the user typed the text themselves."""
        patched, outcome = apply_suggestions(
            resume,
            [suggestion("summary", "Hand-written.", with_evidence=False)],
            require_evidence=False,
        )
        assert outcome.applied
        assert patched.summary == "Hand-written."

    def test_one_bad_suggestion_does_not_lose_the_batch(self, resume):
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion("summary", "Good one.", with_evidence=False),
                suggestion("headline", "Also good."),
            ],
        )
        assert len(outcome.applied) == 1
        assert len(outcome.skipped) == 1
        assert patched.headline == "Also good."
        assert patched.summary == resume.summary


class TestScalarPaths:
    def test_rewrite_summary(self, resume):
        patched, outcome = apply_suggestions(resume, [suggestion("summary", "Tighter.")])
        assert outcome.applied
        assert patched.summary == "Tighter."

    def test_rewrite_headline(self, resume):
        patched, _ = apply_suggestions(resume, [suggestion("headline", "Staff Engineer")])
        assert patched.headline == "Staff Engineer"

    def test_remove_clears_the_field(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("summary", "", kind="remove")]
        )
        assert outcome.applied
        assert patched.summary == ""

    def test_a_rewrite_with_no_text_is_refused(self, resume):
        _, outcome = apply_suggestions(resume, [suggestion("summary", "   ")])
        assert outcome.applied == []
        assert "no replacement text" in outcome.skipped[0][1]

    def test_contact_field(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("contact/phone", "+91 90000 00000")]
        )
        assert outcome.applied
        assert patched.contact.phone == "+91 90000 00000"

    def test_unknown_contact_field_is_refused(self, resume):
        _, outcome = apply_suggestions(resume, [suggestion("contact/fax", "123")])
        assert outcome.applied == []
        assert "unknown contact field" in outcome.skipped[0][1]


class TestBullets:
    def test_rewrite_a_bullet(self, resume):
        original = resume.experience[0].bullets[1]
        patched, outcome = apply_suggestions(
            resume,
            [suggestion("experience/0/bullets/1", "Migrated 40 services to Kubernetes.")],
        )
        assert outcome.applied
        assert patched.experience[0].bullets[1] == "Migrated 40 services to Kubernetes."
        assert patched.experience[0].bullets[1] != original

    def test_append_a_bullet(self, resume):
        count = len(resume.experience[0].bullets)
        patched, outcome = apply_suggestions(
            resume,
            [suggestion("experience/0/bullets/-", "Ran the on-call rota.", kind="add")],
        )
        assert outcome.applied
        assert len(patched.experience[0].bullets) == count + 1
        assert patched.experience[0].bullets[-1] == "Ran the on-call rota."

    def test_append_requires_kind_add(self, resume):
        _, outcome = apply_suggestions(
            resume, [suggestion("experience/0/bullets/-", "X", kind="rewrite")]
        )
        assert outcome.applied == []
        assert "requires kind='add'" in outcome.skipped[0][1]

    def test_remove_a_bullet(self, resume):
        count = len(resume.experience[0].bullets)
        gone = resume.experience[0].bullets[0]
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/bullets/0", "", kind="remove")]
        )
        assert outcome.applied
        assert len(patched.experience[0].bullets) == count - 1
        assert gone not in patched.experience[0].bullets

    def test_out_of_range_index_is_refused_with_a_useful_message(self, resume):
        _, outcome = apply_suggestions(
            resume, [suggestion("experience/0/bullets/99", "X")]
        )
        assert outcome.applied == []
        assert "out of range" in outcome.skipped[0][1]

    def test_out_of_range_experience_index_is_refused(self, resume):
        _, outcome = apply_suggestions(
            resume, [suggestion("experience/9/bullets/0", "X")]
        )
        assert outcome.applied == []
        assert "out of range" in outcome.skipped[0][1]

    def test_a_stale_before_text_still_applies(self, resume, caplog):
        """The user approved the new text; a moved target is logged, not fatal."""
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion(
                    "experience/0/bullets/0",
                    "Replacement.",
                    before="something the resume no longer says",
                )
            ],
        )
        assert outcome.applied
        assert patched.experience[0].bullets[0] == "Replacement."


class TestOrdering:
    def test_removals_are_applied_last(self, resume):
        """A rewrite at index 2 must not be shifted by a removal at index 0."""
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion("experience/0/bullets/0", "", kind="remove", sid="rm"),
                suggestion("experience/0/bullets/2", "Rewritten third.", sid="rw"),
            ],
        )
        assert set(outcome.applied) == {"rm", "rw"}
        assert "Rewritten third." in patched.experience[0].bullets
        assert len(patched.experience[0].bullets) == 2

    def test_multiple_removals_go_deepest_first(self, resume):
        survivor = resume.experience[0].bullets[1]
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion("experience/0/bullets/0", "", kind="remove", sid="a"),
                suggestion("experience/0/bullets/2", "", kind="remove", sid="b"),
            ],
        )
        assert len(outcome.applied) == 2
        assert patched.experience[0].bullets == [survivor]

    def test_appends_and_rewrites_coexist(self, resume):
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion("experience/0/bullets/-", "Appended.", kind="add", sid="add"),
                suggestion("experience/0/bullets/0", "Rewritten.", sid="rw"),
            ],
        )
        assert len(outcome.applied) == 2
        assert patched.experience[0].bullets[0] == "Rewritten."
        assert "Appended." in patched.experience[0].bullets


class TestObjectLists:
    def test_add_a_certification_from_plain_text(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("certifications/-", "AWS Solutions Architect", kind="add")]
        )
        assert outcome.applied
        assert patched.certifications[-1].name == "AWS Solutions Architect"

    def test_add_a_certification_from_json(self, resume):
        patched, outcome = apply_suggestions(
            resume,
            [
                suggestion(
                    "certifications/-",
                    '{"name": "CKAD", "issuer": "CNCF", "year": "2024"}',
                    kind="add",
                )
            ],
        )
        assert outcome.applied
        assert patched.certifications[-1].issuer == "CNCF"
        assert patched.certifications[-1].year == "2024"

    def test_malformed_json_is_refused(self, resume):
        _, outcome = apply_suggestions(
            resume, [suggestion("certifications/-", '{"name": broken', kind="add")]
        )
        assert outcome.applied == []
        assert "not valid JSON" in outcome.skipped[0][1]

    def test_add_a_project(self, resume):
        count = len(resume.projects)
        patched, outcome = apply_suggestions(
            resume, [suggestion("projects/-", "sqlpeek", kind="add")]
        )
        assert outcome.applied
        assert len(patched.projects) == count + 1

    def test_append_to_a_skill_group(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("skills/1/items/-", "Pulumi", kind="add")]
        )
        assert outcome.applied
        assert "Pulumi" in patched.skills[1].items


class TestBadPaths:
    @pytest.mark.parametrize(
        "path",
        [
            "",
            "nonsense",
            "experience",
            "experience/0",
            "experience/x/bullets/0",
            "experience/0/bullets/x",
            "../../etc/passwd",
            "experience/0/bullets/0/extra",
        ],
    )
    def test_unsupported_paths_are_refused_not_crashing(self, resume, path):
        patched, outcome = apply_suggestions(resume, [suggestion(path, "X")])
        assert outcome.applied == []
        assert len(outcome.skipped) == 1
        assert patched == resume

    def test_the_original_is_never_mutated(self, resume):
        snapshot = resume.model_dump()
        apply_suggestions(
            resume,
            [
                suggestion("summary", "Changed."),
                suggestion("experience/0/bullets/0", "", kind="remove"),
            ],
        )
        assert resume.model_dump() == snapshot

    def test_empty_suggestion_list_is_a_no_op(self, resume):
        patched, outcome = apply_suggestions(resume, [])
        assert outcome.applied == [] and outcome.skipped == []
        assert patched == resume


class TestDiffPreview:
    def test_flags_a_suggestion_with_no_evidence(self, resume):
        preview = diff_preview(
            resume, [suggestion("summary", "X", with_evidence=False)]
        )
        assert preview[0]["applicable"] is False
        assert preview[0]["problem"] == "no evidence supplied"

    def test_flags_an_unapplicable_path(self, resume):
        preview = diff_preview(resume, [suggestion("experience/0/bullets/99", "X")])
        assert preview[0]["applicable"] is False
        assert "out of range" in preview[0]["problem"]

    def test_marks_a_good_suggestion_applicable(self, resume):
        preview = diff_preview(resume, [suggestion("summary", "Fine.")])
        assert preview[0]["applicable"] is True
        assert preview[0]["problem"] == ""

    def test_preview_does_not_change_the_resume(self, resume):
        snapshot = resume.model_dump()
        diff_preview(
            resume,
            [
                suggestion("summary", "X"),
                suggestion("experience/0/bullets/0", "", kind="remove"),
            ],
        )
        assert resume.model_dump() == snapshot

    def test_preview_carries_the_fields_the_ui_needs(self, resume):
        entry = diff_preview(resume, [suggestion("summary", "X")])[0]
        for key in (
            "id", "path", "kind", "before_text", "after_text",
            "rationale", "confidence", "evidence", "applicable", "problem",
        ):
            assert key in entry


class TestValidity:
    def test_the_result_is_always_a_valid_resume(self, resume):
        patched, _ = apply_suggestions(
            resume,
            [
                suggestion("summary", "New summary."),
                suggestion("contact/email", "new@example.com"),
                suggestion("experience/0/bullets/-", "Another bullet.", kind="add"),
            ],
        )
        ResumeContent.model_validate(patched.model_dump())

    def test_patching_an_empty_resume_does_not_crash(self):
        patched, outcome = apply_suggestions(
            ResumeContent(), [suggestion("experience/0/bullets/0", "X")]
        )
        assert outcome.applied == []
        assert patched == ResumeContent()


class TestWholeListReplacement:
    """Replacing a whole string list in one edit.

    The writer reaches for this naturally — swapping a role's tech list is
    one change, not four — and a live run had two good suggestions rejected
    as unapplicable before this was supported.
    """

    def test_replace_a_tech_list_from_a_comma_separated_line(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech", "Python, PostgreSQL, Amazon ECS")]
        )
        assert outcome.applied, outcome.skipped
        assert patched.experience[0].tech == ["Python", "PostgreSQL", "Amazon ECS"]

    def test_replace_a_skills_group_from_a_json_array(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("skills/1/items", '["Kubernetes", "Pulumi"]')]
        )
        assert outcome.applied
        assert patched.skills[1].items == ["Kubernetes", "Pulumi"]

    def test_blank_entries_are_dropped(self, resume):
        patched, _ = apply_suggestions(
            resume, [suggestion("experience/0/tech", "Python, , PostgreSQL,  ")]
        )
        assert patched.experience[0].tech == ["Python", "PostgreSQL"]

    def test_an_empty_replacement_is_refused(self, resume):
        before = list(resume.experience[0].tech)
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech", "   ")]
        )
        assert outcome.applied == []
        assert "no replacement items" in outcome.skipped[0][1]
        assert patched.experience[0].tech == before

    def test_malformed_json_is_refused(self, resume):
        _, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech", '["broken')]
        )
        assert outcome.applied == []
        assert "not valid JSON" in outcome.skipped[0][1]

    def test_remove_clears_the_list(self, resume):
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech", "", kind="remove")]
        )
        assert outcome.applied
        assert patched.experience[0].tech == []

    def test_an_unknown_list_is_still_refused(self, resume):
        _, outcome = apply_suggestions(resume, [suggestion("experience/0/salary", "100")])
        assert outcome.applied == []

    def test_an_out_of_range_entry_is_refused(self, resume):
        _, outcome = apply_suggestions(resume, [suggestion("experience/9/tech", "Python")])
        assert outcome.applied == []
        assert "out of range" in outcome.skipped[0][1]

    def test_a_whole_bullet_list_can_be_replaced(self, resume):
        """Previously unsupported; now a legitimate one-edit rewrite."""
        patched, outcome = apply_suggestions(
            resume,
            [suggestion("experience/0/bullets", '["One bullet.", "Two bullets."]')],
        )
        assert outcome.applied
        assert patched.experience[0].bullets == ["One bullet.", "Two bullets."]

    def test_indexed_access_still_works(self, resume):
        """The three-segment form must not shadow the four-segment one."""
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech/0", "Rust")]
        )
        assert outcome.applied
        assert patched.experience[0].tech[0] == "Rust"

    def test_appending_still_works(self, resume):
        count = len(resume.experience[0].tech)
        patched, outcome = apply_suggestions(
            resume, [suggestion("experience/0/tech/-", "Pulumi", kind="add")]
        )
        assert outcome.applied
        assert len(patched.experience[0].tech) == count + 1
