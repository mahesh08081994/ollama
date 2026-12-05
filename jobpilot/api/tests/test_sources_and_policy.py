"""Deduplication, and the policy that says where we will not automate.

Deduplication is what stops the same role being screened — and paid for —
three times because three boards carry it.

The blocklist is a promise to the user: LinkedIn, Indeed, Glassdoor and the
rest forbid automated applications in their terms, so JobPilot refuses to
automate them and hands those back for a manual application instead. The
refusal has to hold for subdomains too, or it is not a refusal.
"""

from __future__ import annotations

import dataclasses

import pytest

from jobpilot.agents.sources import RawJob, active_sources, dedupe
from jobpilot.config import get_settings
from jobpilot.services.browser import ApplyBlocked, check_allowed, domain_of


def raw(**overrides) -> RawJob:
    base = {
        "source": "greenhouse",
        "title": "Senior Backend Engineer",
        "url": "https://boards.greenhouse.io/northwind/jobs/1",
        "company": "Northwind Payments",
        "location": "Bengaluru, India",
        "description": "A" * 400,
        "ats_vendor": "greenhouse",
    }
    base.update(overrides)
    return RawJob(**base)


class TestFingerprint:
    def test_the_same_role_fingerprints_the_same(self):
        assert raw().fingerprint() == raw().fingerprint()

    def test_case_and_spacing_do_not_matter(self):
        assert raw().fingerprint() == raw(
            title="  senior backend ENGINEER ", company="northwind payments"
        ).fingerprint()

    def test_a_repost_with_a_new_id_and_salary_collapses(self):
        """Deliberate: salary, id and description are not part of the key."""
        original = raw(source_job_id="1", salary_min=None)
        repost = raw(source_job_id="999", salary_min=4_000_000, description="B" * 900)
        assert original.fingerprint() == repost.fingerprint()

    def test_a_cross_listing_from_another_board_collapses(self):
        assert raw(source="lever", url="https://jobs.lever.co/x").fingerprint() == (
            raw().fingerprint()
        )

    def test_the_country_part_of_a_location_is_ignored(self):
        assert raw(location="Bengaluru, India").fingerprint() == raw(
            location="Bengaluru, Karnataka, India"
        ).fingerprint()

    def test_a_different_city_is_a_different_job(self):
        assert raw(location="Pune, India").fingerprint() != raw().fingerprint()

    def test_a_different_title_is_a_different_job(self):
        assert raw(title="Staff Engineer").fingerprint() != raw().fingerprint()

    def test_a_different_company_is_a_different_job(self):
        assert raw(company="Tillmore").fingerprint() != raw().fingerprint()

    def test_missing_fields_do_not_crash(self):
        assert RawJob(source="x", title="", url="").fingerprint()


class TestDedupe:
    def test_duplicates_collapse_to_one(self):
        assert len(dedupe([raw(), raw(), raw()])) == 1

    def test_distinct_jobs_are_kept(self):
        jobs = [raw(), raw(title="Staff Engineer"), raw(company="Tillmore")]
        assert len(dedupe(jobs)) == 3

    def test_an_auto_applicable_listing_wins(self):
        """A board we can actually submit to beats an aggregator copy."""
        aggregator = raw(source="adzuna", ats_vendor="unknown", description="C" * 5000)
        greenhouse = raw(source="greenhouse", ats_vendor="greenhouse", description="C" * 100)
        kept = dedupe([aggregator, greenhouse])
        assert len(kept) == 1
        assert kept[0].ats_vendor == "greenhouse"

    def test_the_longer_description_wins_among_equals(self):
        short = raw(description="short")
        long = raw(description="D" * 2000)
        kept = dedupe([short, long])
        assert len(kept) == 1 and kept[0].description == "D" * 2000

    def test_order_does_not_change_the_winner(self):
        short, long = raw(description="short"), raw(description="D" * 2000)
        assert dedupe([short, long])[0].description == dedupe([long, short])[0].description

    def test_empty_input(self):
        assert dedupe([]) == []


class TestDomainOf:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://boards.greenhouse.io/x", "boards.greenhouse.io"),
            ("https://www.linkedin.com/jobs/1", "linkedin.com"),
            ("http://LinkedIn.COM/jobs", "linkedin.com"),
            ("not a url", ""),
            ("", ""),
        ],
    )
    def test_host_extraction(self, url, expected):
        assert domain_of(url) == expected


class TestApplyBlocklist:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/jobs/view/123",
            "https://linkedin.com/jobs/view/123",
            "https://uk.indeed.com/viewjob?jk=abc",
            "https://www.glassdoor.com/job-listing/x",
            "https://www.naukri.com/job-listings-x",
            "https://www.ziprecruiter.com/c/x",
        ],
    )
    def test_forbidden_domains_are_refused(self, url):
        with pytest.raises(ApplyBlocked) as caught:
            check_allowed(url)
        assert "forbids automated applications" in str(caught.value)
        assert "manual hand-off" in str(caught.value)

    def test_a_subdomain_cannot_slip_past(self):
        with pytest.raises(ApplyBlocked):
            check_allowed("https://careers.jobs.linkedin.com/apply")

    def test_a_lookalike_domain_is_not_blocked_by_accident(self):
        """"notlinkedin.com" is a different company, not a bypass of ours."""
        check_allowed("https://notlinkedin.com/jobs/1")

    @pytest.mark.parametrize(
        "url",
        [
            "https://boards.greenhouse.io/northwind/jobs/1",
            "https://jobs.lever.co/northwind/abc",
            "https://jobs.ashbyhq.com/northwind/abc",
            "https://careers.smartrecruiters.com/x",
            "https://apply.workable.com/x/j/ABC/",
        ],
    )
    def test_vendor_forms_are_allowed(self, url):
        check_allowed(url)  # must not raise

    def test_an_unusable_url_is_refused_with_a_clear_reason(self):
        with pytest.raises(ApplyBlocked, match="Not a usable application URL"):
            check_allowed("javascript:void(0)")

    def test_an_empty_url_is_refused(self):
        with pytest.raises(ApplyBlocked):
            check_allowed("")


class TestSourceAvailability:
    """A source that cannot work must be skipped with a reason, not tried.

    The Muse answered without a key until it did not. Left in the default
    list, it spent a failed request on every single discovery run and
    reported it as an outage.
    """

    def test_the_muse_is_skipped_without_a_key(self):
        settings = dataclasses.replace(
            get_settings(), enabled_sources=["themuse"], themuse_api_key=""
        )
        runnable, skipped = active_sources(settings)
        assert runnable == []
        assert skipped == [("themuse", "missing config: themuse_api_key")]

    def test_the_muse_runs_with_a_key(self):
        settings = dataclasses.replace(
            get_settings(), enabled_sources=["themuse"], themuse_api_key="a-key"
        )
        runnable, _ = active_sources(settings)
        assert [source.name for source in runnable] == ["themuse"]

    def test_the_default_list_needs_no_credentials(self):
        settings = dataclasses.replace(
            get_settings(),
            enabled_sources=[],
            company_boards=[],
            themuse_api_key="",
            adzuna_app_id="",
            adzuna_app_key="",
            jooble_api_key="",
            usajobs_api_key="",
            usajobs_email="",
        )
        runnable, skipped = active_sources(settings)
        # Board-driven sources are skipped for want of a slug, never for want
        # of a credential.
        for name, reason in skipped:
            assert "COMPANY_BOARDS" in reason, f"{name} needs a credential: {reason}"
        assert {source.name for source in runnable} == {
            "remotive", "arbeitnow", "himalayas", "jobicy"
        }

    def test_an_unknown_source_name_is_reported(self):
        settings = dataclasses.replace(
            get_settings(), enabled_sources=["nosuchboard"]
        )
        _, skipped = active_sources(settings)
        assert skipped == [("nosuchboard", "unknown source")]
