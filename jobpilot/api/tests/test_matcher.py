"""The deterministic prefilter.

This is the cost gate: every job it rejects is a job that never costs a Claude
token, and every job it ranks badly is one the deep screen never sees. So the
hard gates have to be exactly right, and the score has to order sensibly.
"""

from __future__ import annotations

import asyncio
import re

from datetime import datetime, timedelta, timezone

import pytest

from jobpilot.agents.matcher import MatcherAgent
from jobpilot.config import get_settings
from jobpilot.gateway import SlowFailure
from jobpilot.pipelines import discover
from jobpilot.agents.matcher import (
    PREFILTER_WEIGHTS,
    prefilter,
    rank_for_deep_scoring,
    seniority_level,
)

NOW = datetime.now(timezone.utc)

GOOD_DESCRIPTION = (
    "We are hiring a Senior Backend Engineer to work on our payments "
    "platform. You will write Python against PostgreSQL, run services on "
    "Kubernetes, and own settlement correctness. Kafka experience helps. "
    "This is a hybrid role based in Bengaluru with two days in the office. "
    "You will join a team of eight engineers owning the money path."
)


def job(**overrides):
    base = {
        "title": "Senior Backend Engineer",
        "company": "Northwind Payments",
        "location": "Bengaluru, India",
        "description": GOOD_DESCRIPTION,
        "remote": False,
        "salary_min": 4_200_000,
        "salary_max": 5_500_000,
        "posted_at": NOW - timedelta(days=2),
    }
    base.update(overrides)
    return base


class TestHardGates:
    def test_excluded_company_is_rejected(self, prefs):
        result = prefilter(job(company="Acme Scams Ltd"), prefs)
        assert not result.passed
        assert result.rejected_by == "excluded_company"
        assert result.score == 0.0

    def test_excluded_company_matches_case_insensitively(self, prefs):
        result = prefilter(job(company="ACME SCAMS LTD."), prefs)
        assert result.rejected_by == "excluded_company"

    def test_excluded_keyword_in_description_is_rejected(self, prefs):
        result = prefilter(
            job(description=GOOD_DESCRIPTION + " This role is commission only."), prefs
        )
        assert not result.passed
        assert result.rejected_by == "excluded_keyword"

    def test_remote_only_rejects_onsite(self, prefs):
        prefs.remote_only = True
        result = prefilter(job(remote=False), prefs)
        assert not result.passed
        assert result.rejected_by == "not_remote"

    def test_remote_only_keeps_unknown_remote_status(self, prefs):
        """`None` means the source did not say — not grounds to reject."""
        prefs.remote_only = True
        assert prefilter(job(remote=None), prefs).passed

    def test_salary_floor_rejects_clearly_low_pay(self, prefs):
        result = prefilter(job(salary_min=1_000_000, salary_max=1_500_000), prefs)
        assert not result.passed
        assert result.rejected_by == "below_salary_floor"
        assert "1,500,000" in result.reasons[0]

    def test_salary_floor_tolerates_a_near_miss(self, prefs):
        """A 10% band: a posting at 3.8M against a 4M floor is worth a look."""
        assert prefilter(job(salary_min=3_700_000, salary_max=3_800_000), prefs).passed

    def test_unstated_salary_is_not_a_rejection(self, prefs):
        assert prefilter(job(salary_min=None, salary_max=None), prefs).passed

    def test_empty_exclusions_do_not_reject_everything(self, prefs):
        prefs.exclude_companies = ["", "   "]
        prefs.exclude_keywords = [""]
        assert prefilter(job(), prefs).passed


class TestScoring:
    def test_a_strong_match_scores_high(self, prefs):
        result = prefilter(job(), prefs)
        assert result.passed
        assert result.score >= 75, (result.score, result.reasons)

    def test_an_off_target_title_scores_lower(self, prefs):
        strong = prefilter(job(), prefs).score
        weak = prefilter(job(title="Dental Hygienist"), prefs).score
        assert weak < strong
        assert weak < strong - PREFILTER_WEIGHTS["title"] * 0.5

    def test_missing_must_have_skills_is_reported(self, prefs):
        result = prefilter(
            job(description="We need a backend engineer. Java and Oracle shop. "
                            "You will work on internal tooling for the finance team."),
            prefs,
        )
        assert any("Missing must-have" in reason for reason in result.reasons)

    def test_thin_description_is_damped_not_rejected(self, prefs):
        thin = prefilter(job(description="Backend engineer wanted."), prefs)
        full = prefilter(job(), prefs)
        assert thin.passed
        assert thin.score < full.score
        assert any("Thin job description" in reason for reason in thin.reasons)

    def test_stale_posting_scores_below_a_fresh_one(self, prefs):
        # A saturated match sits at the 100 cap either way, so freshness is
        # only visible on a job with room to move.
        middling = {"title": "Backend Engineer", "location": "Pune, India"}
        fresh = prefilter(job(**middling, posted_at=NOW - timedelta(days=1)), prefs).score
        stale = prefilter(job(**middling, posted_at=NOW - timedelta(days=120)), prefs).score
        assert stale < fresh

    def test_a_saturated_score_is_capped_and_ties(self, prefs):
        """Documented consequence of the nice-to-have bonus sitting outside 100."""
        fresh = prefilter(job(posted_at=NOW), prefs).score
        stale = prefilter(job(posted_at=NOW - timedelta(days=200)), prefs).score
        assert fresh == 100.0
        assert stale <= fresh

    def test_freshness_within_a_week_is_not_penalised(self, prefs):
        today = prefilter(job(posted_at=NOW), prefs).score
        week = prefilter(job(posted_at=NOW - timedelta(days=7)), prefs).score
        assert today == pytest.approx(week, abs=0.01)

    def test_missing_posted_at_does_not_crash(self, prefs):
        assert prefilter(job(posted_at=None), prefs).passed

    def test_score_is_capped_at_100(self, prefs):
        generous = job(
            title="Senior Backend Engineer",
            location="Remote",
            remote=True,
            salary_max=9_000_000,
            description=GOOD_DESCRIPTION + " Kubernetes Kafka Python PostgreSQL " * 5,
        )
        assert prefilter(generous, prefs).score <= 100.0

    def test_remote_role_suits_a_candidate_listing_remote(self, prefs):
        remote = prefilter(job(location="Remote", remote=True), prefs).score
        far = prefilter(job(location="Reykjavik, Iceland", remote=False), prefs).score
        assert remote > far

    def test_empty_preferences_do_not_crash(self):
        from jobpilot.models import Preferences

        result = prefilter(job(), Preferences())
        assert result.passed
        assert 0.0 <= result.score <= 100.0


class TestSeniority:
    @pytest.mark.parametrize(
        "title,expected",
        [
            ("Intern Software Engineer", 0),
            ("Junior Developer", 1),
            ("Mid-level Developer", 2),
            ("Senior Backend Engineer", 3),
            ("Staff Engineer", 4),
            ("Principal Engineer", 5),
            ("Engineering Director", 6),
        ],
    )
    def test_ladder_ordering(self, title, expected):
        level = seniority_level(title)
        assert level == expected, f"{title} -> {level}"

    def test_a_title_with_no_level_word_returns_none(self):
        """"Software Engineer" states no level, so we do not invent one."""
        assert seniority_level("Software Engineer") is None
        assert seniority_level("Developer") is None

    def test_the_highest_level_word_wins(self):
        """"Senior Staff Engineer" is staff, not senior."""
        assert seniority_level("Senior Staff Engineer") == 4

    def test_two_level_gap_is_penalised(self, prefs):
        same = prefilter(job(title="Senior Backend Engineer"), prefs).score
        far = prefilter(job(title="Junior Backend Engineer"), prefs).score
        assert far < same


class TestRankForDeepScoring:
    def test_keeps_the_limit_and_drops_the_rest(self, prefs):
        jobs = [job(company=f"C{index}") for index in range(10)]
        kept, dropped = rank_for_deep_scoring(jobs, prefs, limit=4)
        assert len(kept) == 4
        assert len(dropped) == 6
        assert len(kept) + len(dropped) == len(jobs)

    def test_nothing_is_lost_or_duplicated(self, prefs):
        """Regression: the old membership test could drop or double-count."""
        jobs = [job(company=f"C{index}") for index in range(25)]
        kept, dropped = rank_for_deep_scoring(jobs, prefs, limit=10)
        companies = [item["company"] for item, _ in kept + dropped]
        assert sorted(companies) == sorted(item["company"] for item in jobs)
        assert len(companies) == len(set(companies))

    def test_kept_are_the_highest_scoring(self, prefs):
        jobs = [
            job(title=title, company=f"C{index}")
            for index, title in enumerate(
                ["Senior Backend Engineer", "Dental Hygienist", "Staff Engineer", "Chef"]
            )
        ]
        kept, _ = rank_for_deep_scoring(jobs, prefs, limit=2)
        assert {item["title"] for item, _ in kept} == {
            "Senior Backend Engineer",
            "Staff Engineer",
        }

    def test_kept_are_sorted_best_first(self, prefs):
        jobs = [
            job(title="Chef", company="C0"),
            job(title="Senior Backend Engineer", company="C1"),
            job(title="Backend Engineer", company="C2"),
        ]
        kept, _ = rank_for_deep_scoring(jobs, prefs, limit=3, min_score=0.0)
        scores = [verdict.score for _, verdict in kept]
        assert scores == sorted(scores, reverse=True)

    def test_rejected_jobs_never_reach_the_deep_screen(self, prefs):
        rejected = job(company="Acme Scams Ltd")
        kept, dropped = rank_for_deep_scoring([rejected, job()], prefs, limit=10)
        assert all(item["company"] != "Acme Scams Ltd" for item, _ in kept)
        assert any(item["company"] == "Acme Scams Ltd" for item, _ in dropped)

    def test_min_score_gates_weak_matches(self, prefs):
        weak = job(title="Chef", location="Nowhere", description="Cook food.")
        kept, dropped = rank_for_deep_scoring([weak], prefs, limit=10, min_score=35.0)
        assert kept == []
        assert len(dropped) == 1

    def test_empty_input(self, prefs):
        kept, dropped = rank_for_deep_scoring([], prefs, limit=5)
        assert kept == [] and dropped == []


class TestCollapseSameRole:
    """One role in five cities is one opportunity and one description.

    Screening each copy costs two Claude calls per city to reach the same
    verdict. The rows stay — the candidate cares which city — but only one
    goes to the recruiter simulator.
    """

    @staticmethod
    def posting(
        job_id: str, title: str, company: str, location: str,
        vendor: str = "greenhouse", description: str = "a description",
    ) -> dict[str, object]:
        return {
            "id": job_id, "title": title, "company": company,
            "location": location, "ats_vendor": vendor,
            "description": description,
        }

    def test_the_same_role_in_three_cities_is_screened_once(self):
        kept, folded = discover._collapse_same_role([
            self.posting("1", "Senior Solutions Engineer", "Databricks", "Amsterdam"),
            self.posting("2", "Senior Solutions Engineer", "Databricks", "Munich"),
            self.posting("3", "Senior Solutions Engineer", "Databricks", "London"),
        ])
        assert len(kept) == 1 and folded == 2
        assert kept[0]["also_posted_in"] == ["Munich", "London"]
        assert kept[0]["sibling_ids"] == ["2", "3"]

    def test_different_titles_at_one_company_are_both_kept(self):
        kept, folded = discover._collapse_same_role([
            self.posting("1", "Senior Backend Engineer", "Stripe", "Bengaluru"),
            self.posting("2", "Staff Backend Engineer", "Stripe", "Bengaluru"),
        ])
        assert len(kept) == 2 and folded == 0

    def test_the_same_title_at_two_companies_is_two_roles(self):
        kept, _ = discover._collapse_same_role([
            self.posting("1", "Senior Backend Engineer", "Stripe", "Remote"),
            self.posting("2", "Senior Backend Engineer", "Ramp", "Remote"),
        ])
        assert len(kept) == 2

    def test_case_and_padding_do_not_split_a_role(self):
        kept, folded = discover._collapse_same_role([
            self.posting("1", "Senior Backend Engineer", "Stripe", "Remote"),
            self.posting("2", "  senior backend ENGINEER ", " stripe ", "Dublin"),
        ])
        assert len(kept) == 1 and folded == 1

    def test_an_applicable_posting_wins_over_an_unknown_board(self):
        kept, _ = discover._collapse_same_role([
            self.posting("1", "Backend Engineer", "Acme", "Remote", vendor="unknown",
                         description="x" * 500),
            self.posting("2", "Backend Engineer", "Acme", "Dublin", vendor="lever"),
        ])
        # The Lever posting has a form that can be filled in, which beats a
        # longer description nobody can apply through.
        assert kept[0]["id"] == "2"
        assert "Remote" in kept[0]["also_posted_in"]

    def test_the_fuller_description_wins_within_the_same_vendor(self):
        kept, _ = discover._collapse_same_role([
            self.posting("1", "Backend Engineer", "Acme", "Remote", description="short"),
            self.posting("2", "Backend Engineer", "Acme", "Dublin", description="x" * 400),
        ])
        assert kept[0]["id"] == "2"

    def test_the_order_of_the_shortlist_is_kept(self):
        kept, _ = discover._collapse_same_role([
            self.posting("1", "A", "One", "Remote"),
            self.posting("2", "B", "Two", "Remote"),
            self.posting("3", "A", "One", "Dublin"),
        ])
        assert [job["title"] for job in kept] == ["A", "B"]

    def test_nothing_to_collapse(self):
        assert discover._collapse_same_role([]) == ([], 0)


class TestTriageConcurrency:
    """Independent batches should not wait for each other.

    Triage is the slowest call in the system — 25 listings in, a verdict for
    each out. Run end to end, a 50-listing shortlist waited out two of them.
    """

    @staticmethod
    def listings(count: int) -> list[dict[str, object]]:
        return [
            {"id": str(n), "title": f"Engineer {n}", "company": "Acme",
             "location": "Remote", "description": "a role", "source": "greenhouse"}
            for n in range(count)
        ]

    async def test_batches_overlap(self):
        agent = _FakeMatcher()
        await agent.triage(career_graph={}, jobs=self.listings(50), batch_size=25)
        assert agent.calls == 2
        assert agent.peak_in_flight == 2, (
            f"batches ran {agent.peak_in_flight} at a time, expected 2"
        )

    async def test_concurrency_is_capped(self):
        agent = _FakeMatcher()
        await agent.triage(
            career_graph={}, jobs=self.listings(100), batch_size=10, concurrency=3
        )
        assert agent.calls == 10
        assert agent.peak_in_flight == 3

    async def test_one_batch_does_not_wait_on_a_semaphore(self):
        agent = _FakeMatcher()
        await agent.triage(career_graph={}, jobs=self.listings(5), batch_size=25)
        assert agent.calls == 1 and agent.peak_in_flight == 1

    async def test_every_batch_contributes_its_verdicts(self):
        agent = _FakeMatcher(verdicts_per_batch=10)
        verdicts = await agent.triage(
            career_graph={}, jobs=self.listings(30), batch_size=10
        )
        assert len(verdicts) == 30
        assert verdicts["0"]["decision"] == "deep_look"
        assert verdicts["29"]["decision"] == "deep_look"

    async def test_a_failed_batch_costs_only_its_own_listings(self):
        """Losing a batch must not lose the run.

        Discovery spends its free stages first — 2,512 live listings fetched
        and filtered before a single token. Raising from one batch throws that
        away; the listings in the failed batch stay unscored instead.
        """
        agent = _FlakyMatcher(fail_on={2})
        verdicts = await agent.triage(
            career_graph={}, jobs=self.listings(9), batch_size=3, concurrency=1
        )
        assert agent.calls == 3, "a failed batch should not stop the others"
        assert len(verdicts) == 6, "the surviving batches' verdicts should land"
        assert "3" not in verdicts and "4" not in verdicts and "5" not in verdicts

    async def test_every_batch_failing_is_not_an_exception(self):
        agent = _FlakyMatcher(fail_on={1, 2, 3})
        verdicts = await agent.triage(
            career_graph={}, jobs=self.listings(9), batch_size=3, concurrency=1
        )
        assert verdicts == {}, "nothing should be invented for an unscored listing"

    async def test_cancelling_stops_the_batches_not_yet_started(self):
        """A limited usage window is the reason Stop has to mean stop."""
        agent = _FlakyMatcher(fail_on=set())
        seen = 0

        async def before_each() -> None:
            nonlocal seen
            seen += 1
            if seen > 2:
                raise RuntimeError("cancelled")

        with pytest.raises(RuntimeError, match="cancelled"):
            await agent.triage(
                career_graph={},
                jobs=self.listings(20),
                batch_size=2,
                concurrency=1,
                before_each=before_each,
            )
        assert agent.calls == 2, f"{agent.calls} batches ran after cancellation"

    async def test_shape_comes_from_settings(self, monkeypatch):
        """The call with no arguments must follow the deployment's settings.

        This is the path discover.py takes. A 25-listing triage call ran for
        three minutes against a live gateway and was cut off with a transient
        401 every time; the fix was a smaller batch, which is worth nothing if
        the pipeline ignores the setting and keeps its own default.
        """
        monkeypatch.setenv("TRIAGE_BATCH_SIZE", "5")
        monkeypatch.setenv("TRIAGE_CONCURRENCY", "2")
        get_settings.cache_clear()
        try:
            agent = _FakeMatcher(verdicts_per_batch=5)
            verdicts = await agent.triage(career_graph={}, jobs=self.listings(20))
            assert agent.calls == 4, "batch size did not come from settings"
            assert agent.peak_in_flight == 2, "concurrency did not come from settings"
            assert len(verdicts) == 20
        finally:
            get_settings.cache_clear()


class _SilentLog:
    async def info(self, *args, **kwargs) -> None:
        return None

    async def warn(self, *args, **kwargs) -> None:
        return None

    async def result(self, *args, **kwargs) -> None:
        return None


class _FlakyMatcher(MatcherAgent):
    """Fails the Nth call, succeeds on the others.

    Answers from the ids in the prompt rather than a call counter, so a test
    can tell "every listing got a verdict" from "the right number of calls
    happened to be made".
    """

    def __init__(self, fail_on: set[int]) -> None:
        self.log = _SilentLog()
        self.fail_on = fail_on
        self.calls = 0

    async def ask_json(self, prompt, schema, **kwargs):  # type: ignore[override]
        self.calls += 1
        if self.calls in self.fail_on:
            raise SlowFailure("failed after 185s", elapsed_s=185.0)
        ids = re.findall(r'<listing id="([^"]+)">', prompt)
        return {
            "triage": [{"id": job_id, "decision": "deep_look"} for job_id in ids],
            "notes": "",
        }


class _FakeMatcher(MatcherAgent):
    """A MatcherAgent with the gateway replaced by a stopwatch.

    Records how many calls were made and how many overlapped, which is the
    only thing these tests are about.
    """

    def __init__(self, verdicts_per_batch: int = 0) -> None:
        self.log = _SilentLog()
        self.calls = 0
        self.in_flight = 0
        self.peak_in_flight = 0
        self._verdicts_per_batch = verdicts_per_batch

    async def ask_json(self, prompt, schema, **kwargs):  # type: ignore[override]
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        index = self.calls
        self.calls += 1
        await asyncio.sleep(0.02)
        self.in_flight -= 1
        start = index * self._verdicts_per_batch
        return {
            "triage": [
                {"id": str(n), "decision": "deep_look"}
                for n in range(start, start + self._verdicts_per_batch)
            ],
            "notes": "",
        }
