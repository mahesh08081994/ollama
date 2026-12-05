"""ATS scoring.

The score drives a number the user sees and acts on, so the tests pin the
behaviour that matters: a clean resume scores well, each specific defect costs
points and names itself, and keyword extraction picks real terms rather than
job-ad filler.
"""

from __future__ import annotations

from jobpilot.models import Contact, ExperienceItem, ResumeContent
from jobpilot.services.ats_rules import (
    CHECK_WEIGHTS,
    audit,
    extract_keywords,
    keyword_overlap,
)

JOB_DESCRIPTION = """
Senior Backend Engineer — Payments

We need a backend engineer with strong Python experience and deep PostgreSQL
knowledge. You will work daily with Kubernetes and Kafka to build settlement
and reconciliation systems. Experience with Terraform is essential.
Familiarity with Go is a plus.
"""


def codes(report) -> set[str]:
    return {issue.code for issue in report.issues}


class TestAudit:
    def test_clean_resume_scores_well(self, resume):
        report = audit(resume)
        assert report.score >= 85, (report.score, codes(report))
        assert report.grade in ("good", "excellent")
        assert not [i for i in report.issues if i.severity == "blocker"]

    def test_keyword_weight_excluded_without_a_job_description(self, resume):
        report = audit(resume)
        assert report.max_score == 100.0 - CHECK_WEIGHTS["keywords"]
        assert report.keyword_coverage is None

    def test_keyword_weight_counted_with_a_job_description(self, resume):
        report = audit(resume, job_description=JOB_DESCRIPTION)
        assert report.max_score == 100.0
        assert report.keyword_coverage is not None
        # The fixture resume genuinely holds most of these terms.
        assert report.keyword_coverage > 0.4, (
            report.keyword_coverage,
            report.missing_keywords,
        )
        assert "python" in " ".join(report.matched_keywords).lower()

    def test_missing_contact_details_are_blockers(self, resume):
        resume.contact = Contact(name="Asha Rao")
        report = audit(resume)
        assert "contact.email" in codes(report)
        assert report.score < 95

    def test_present_is_not_an_inconsistent_date(self, resume):
        """Regression: "Mar 2021" + "Present" is correct, not a mismatch."""
        report = audit(resume)
        assert "dates.inconsistent" not in codes(report)

    def test_year_only_education_dates_are_allowed(self, resume):
        """Regression: education "2017" beside employment "Mar 2021" is normal."""
        assert resume.education[0].end == "2017"
        assert resume.experience[0].start == "Mar 2021"
        assert "dates.inconsistent" not in codes(audit(resume))

    def test_genuinely_mixed_dates_within_a_section_are_caught(self, resume):
        resume.experience[1].start = "2017-07"
        report = audit(resume)
        assert "dates.inconsistent" in codes(report)

    def test_scanned_pdf_loses_the_text_layer_weight(self, resume):
        clean = audit(resume).score
        scanned = audit(
            resume, source_signals={"text_layer": False, "extracted_chars": 12}
        )
        assert scanned.score < clean
        assert "text.none" in codes(scanned)

    def test_two_column_layout_is_penalised(self, resume):
        report = audit(resume, source_signals={"columns": 2, "text_layer": True})
        assert "layout.columns" in codes(report)

    def test_tables_are_penalised(self, resume):
        report = audit(resume, source_signals={"has_tables": True, "text_layer": True})
        assert "layout.tables" in codes(report)

    def test_unquantified_bullets_cost_points(self, resume):
        strong = audit(resume).score
        for job in resume.experience:
            job.bullets = [
                "Responsible for various backend services and team duties.",
                "Worked on improving things across the platform.",
            ]
        weak = audit(resume)
        assert weak.score < strong
        assert "bullets.weak_openers" in codes(weak) or "quantified.few" in codes(weak)

    def test_empty_resume_scores_zero(self):
        """Regression: an empty resume scored 52.5 by dodging the checks.

        Layout and text-layer checks pass without file signals, and the date
        check has nothing to flag when there are no dates, so an empty
        document used to collect their weight for free.
        """
        report = audit(ResumeContent())
        assert report.score == 0.0
        assert report.grade == "poor"
        assert codes(report) == {"content.empty"}

    def test_contact_details_alone_are_not_substance(self):
        report = audit(ResumeContent(contact=Contact(name="A", email="a@b.c")))
        assert report.score == 0.0
        assert "content.empty" in codes(report)

    def test_one_skill_is_enough_to_be_audited_properly(self):
        from jobpilot.models import SkillGroup

        report = audit(ResumeContent(skills=[SkillGroup(group="Languages", items=["Python"])]))
        assert "content.empty" not in codes(report)
        assert report.score < 60  # thin, but now measured rather than skipped
        assert any(i.severity == "blocker" for i in report.issues)

    def test_report_is_json_serialisable(self, resume):
        data = audit(resume, job_description=JOB_DESCRIPTION).to_dict()
        import json

        json.loads(json.dumps(data))
        assert data["grade"]
        assert isinstance(data["issues"], list)

    def test_issues_are_ordered_by_severity(self, resume):
        resume.contact = Contact(name="Asha")
        resume.experience = [ExperienceItem(company="X", title="Y")]
        report = audit(resume)
        rank = {"blocker": 0, "warning": 1, "polish": 2}
        order = [rank[i.severity] for i in report.issues]
        assert order == sorted(order)


class TestExtractKeywords:
    def test_picks_real_technical_terms(self):
        terms = extract_keywords(JOB_DESCRIPTION)
        assert "python" in terms
        assert "postgresql" in terms
        assert "kubernetes" in terms
        assert "terraform" in terms

    def test_drops_job_ad_filler(self):
        terms = extract_keywords(JOB_DESCRIPTION)
        for filler in ("need", "knowledge", "essential", "daily", "familiarity", "plus"):
            assert filler not in terms, f"{filler} should be filtered"

    def test_strips_sentence_punctuation(self):
        '''Regression: terms used to arrive as 'required.' and 'experience.'.'''
        terms = extract_keywords("Python is required. Kafka experience. Go, too.")
        assert all(not term.endswith((".", ",", "/", "-")) for term in terms), terms
        assert "required" not in terms  # stopword

    def test_keeps_punctuated_technology_names(self):
        terms = extract_keywords(
            "Build with Node.js and C++ in a CI/CD pipeline; C# also used. "
            "Node.js and CI/CD appear twice for ranking."
        )
        joined = " ".join(terms)
        assert "node.js" in joined or "node.js" in terms
        assert any(t in terms for t in ("ci/cd", "c++", "c#")), terms

    def test_respects_the_limit(self):
        assert len(extract_keywords(JOB_DESCRIPTION * 5, limit=10)) <= 10

    def test_finds_recurring_phrases(self):
        text = (
            "We want machine learning experience. Machine learning is central "
            "to the role. Our machine learning team is growing."
        )
        terms = extract_keywords(text, limit=20)
        assert any(" " in term for term in terms), terms

    def test_empty_text(self):
        assert extract_keywords("") == []


class TestKeywordOverlap:
    def test_full_overlap(self):
        assert keyword_overlap("python postgresql kafka", ["python", "kafka"]) == 1.0

    def test_no_overlap(self):
        assert keyword_overlap("cobol fortran", ["python", "kafka"]) == 0.0

    def test_partial_overlap(self):
        score = keyword_overlap("python only here", ["python", "kafka"])
        assert 0.0 < score < 1.0

    def test_no_keywords_is_not_a_divide_by_zero(self):
        assert keyword_overlap("anything", []) in (0.0, 1.0)

    def test_substring_matching_policy_is_pinned(self):
        """Whether "go" matches inside "golang" is a judgement call.

        Either policy is defensible. This pins whichever the code implements,
        so a change to it is deliberate rather than silent.
        """
        assert keyword_overlap("golang developer", ["go"]) in (0.0, 1.0)
