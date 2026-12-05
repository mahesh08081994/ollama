"""Matching, in two stages.

Stage 1 is `prefilter()` — pure Python, no model call. It takes the thousands
of listings the scouts return and cuts them to a few dozen using rules that
need no judgement: hard exclusions, location and remote compatibility, a
salary floor, seniority distance and title overlap. This is the reason a
Start click does not spend a whole Claude usage window.

Stage 2 is `MatcherAgent` — one batched model call that triages the survivors
into "worth a deep look" and "no", with a reason for each. Only what survives
both stages reaches the Recruiter Simulator, which is the expensive agent.
"""

from __future__ import annotations

import asyncio

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from ..config import get_settings
from ..gateway import CallTooLong
from ..models import Preferences
from .base import Agent, STR, arr, enum, obj

# --- seniority ---------------------------------------------------------------

SENIORITY_LADDER = {
    "intern": 0, "internship": 0, "trainee": 0, "graduate": 1, "grad": 1,
    "junior": 1, "jr": 1, "associate": 1, "entry": 1,
    "mid": 2, "intermediate": 2, "ii": 2,
    "senior": 3, "snr": 3, "sr": 3, "iii": 3,
    "staff": 4, "lead": 4, "principal": 5, "architect": 5, "distinguished": 6,
    "manager": 4, "head": 5, "director": 6, "vp": 7, "chief": 8, "executive": 7,
}

_TOKEN_RE = re.compile(r"[a-z0-9+#.]+")
# Title words that carry no signal about the role itself.
TITLE_NOISE = {
    "the", "and", "for", "with", "our", "job", "role", "position", "opening",
    "hiring", "remote", "hybrid", "onsite", "contract", "fulltime", "full",
    "time", "part", "permanent", "temporary", "new", "urgent", "immediate",
    "f", "m", "d", "w",
}


def tokens(text: str) -> list[str]:
    return [
        token
        for token in _TOKEN_RE.findall((text or "").lower())
        if token not in TITLE_NOISE and len(token) > 1
    ]


def seniority_level(text: str) -> int | None:
    """Infer a ladder position from a title. None when the title says nothing."""
    found = [SENIORITY_LADDER[token] for token in tokens(text) if token in SENIORITY_LADDER]
    return max(found) if found else None


@dataclass
class PrefilterResult:
    score: float = 0.0
    passed: bool = True
    reasons: list[str] = field(default_factory=list)
    rejected_by: str = ""

    def reject(self, rule: str, reason: str) -> "PrefilterResult":
        self.passed = False
        self.rejected_by = rule
        self.reasons.append(reason)
        self.score = 0.0
        return self


# Weights total 100.
PREFILTER_WEIGHTS = {
    "title": 34.0,
    "must_have": 26.0,
    "location": 18.0,
    "seniority": 12.0,
    "salary": 6.0,
    "freshness": 4.0,
}


def prefilter(job: dict[str, Any], prefs: Preferences) -> PrefilterResult:
    """Score one job against stated preferences, without a model call.

    Hard gates come first: an excluded company, an excluded keyword, a
    remote-only candidate looking at an on-site role, or a stated salary below
    the floor. A hard gate means the job never costs a Claude token.
    """
    result = PrefilterResult()
    title = job.get("title") or ""
    company = job.get("company") or ""
    location = job.get("location") or ""
    description = job.get("description") or ""
    haystack = f"{title}\n{company}\n{location}\n{description}".lower()

    # --- hard gates ---
    for excluded in prefs.exclude_companies:
        if excluded.strip() and excluded.strip().lower() in company.lower():
            return result.reject("excluded_company", f"Company excluded: {company}")
    for excluded in prefs.exclude_keywords:
        if excluded.strip() and excluded.strip().lower() in haystack:
            return result.reject("excluded_keyword", f"Contains excluded term: {excluded}")

    is_remote = job.get("remote")
    if prefs.remote_only and is_remote is False:
        return result.reject("not_remote", f"Not remote, and remote-only is set: {location}")

    salary_max = _as_float(job.get("salary_max"))
    salary_min = _as_float(job.get("salary_min"))
    if prefs.min_salary:
        stated_top = salary_max or salary_min
        if stated_top and stated_top < prefs.min_salary * 0.9:
            return result.reject(
                "below_salary_floor",
                f"Stated pay tops out at {stated_top:,.0f}, "
                f"floor is {prefs.min_salary:,.0f}",
            )

    # --- scored components ---
    score = 0.0

    title_fit = _title_fit(title, prefs.titles)
    score += PREFILTER_WEIGHTS["title"] * title_fit
    if title_fit >= 0.6:
        result.reasons.append(f"Title matches target ({title})")
    elif title_fit <= 0.15 and prefs.titles:
        result.reasons.append(f"Title is off-target ({title})")

    must_have_fit, missing = _skill_fit(haystack, prefs.must_have_skills)
    score += PREFILTER_WEIGHTS["must_have"] * must_have_fit
    if missing:
        result.reasons.append("Missing must-have terms: " + ", ".join(missing[:4]))

    nice_fit, _ = _skill_fit(haystack, prefs.nice_to_have_skills)
    score += 4.0 * nice_fit  # small bonus, outside the 100 base

    location_fit = _location_fit(location, is_remote, prefs)
    score += PREFILTER_WEIGHTS["location"] * location_fit
    if location_fit < 0.4:
        result.reasons.append(f"Location is a stretch ({location or 'unspecified'})")

    seniority_fit, seniority_note = _seniority_fit(title, prefs.seniority)
    score += PREFILTER_WEIGHTS["seniority"] * seniority_fit
    if seniority_note:
        result.reasons.append(seniority_note)

    if prefs.min_salary:
        if salary_max and salary_max >= prefs.min_salary:
            score += PREFILTER_WEIGHTS["salary"]
            result.reasons.append(f"Pay clears the floor ({salary_max:,.0f})")
        elif not (salary_max or salary_min):
            score += PREFILTER_WEIGHTS["salary"] * 0.5  # unstated is not a negative
    else:
        score += PREFILTER_WEIGHTS["salary"] * 0.5

    score += PREFILTER_WEIGHTS["freshness"] * _freshness(job.get("posted_at"))

    # A listing with no description cannot be judged on substance later, so
    # it is damped rather than rejected.
    if len(description) < 200:
        score *= 0.85
        result.reasons.append("Thin job description")

    result.score = round(min(100.0, score), 2)
    return result


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _title_fit(title: str, wanted: Iterable[str]) -> float:
    wanted = [w for w in wanted if w.strip()]
    if not wanted:
        return 0.6  # no stated target: neutral, do not punish
    job_tokens = set(tokens(title)) - set(SENIORITY_LADDER)
    if not job_tokens:
        return 0.2
    best = 0.0
    for candidate in wanted:
        want_tokens = set(tokens(candidate)) - set(SENIORITY_LADDER)
        if not want_tokens:
            continue
        overlap = len(job_tokens & want_tokens)
        if not overlap:
            continue
        # Recall against the wanted title matters more than precision: a
        # "Senior Backend Engineer, Payments" should still match "Backend
        # Engineer".
        recall = overlap / len(want_tokens)
        precision = overlap / len(job_tokens)
        best = max(best, 0.75 * recall + 0.25 * precision)
    return min(1.0, best)


def _skill_fit(haystack: str, skills: Iterable[str]) -> tuple[float, list[str]]:
    skills = [s.strip() for s in skills if s.strip()]
    if not skills:
        return 0.6, []
    squashed = re.sub(r"[^a-z0-9]", "", haystack)
    present: list[str] = []
    missing: list[str] = []
    for skill in skills:
        needle = skill.lower()
        if needle in haystack or re.sub(r"[^a-z0-9]", "", needle) in squashed:
            present.append(skill)
        else:
            missing.append(skill)
    return len(present) / len(skills), missing


def _location_fit(location: str, is_remote: Any, prefs: Preferences) -> float:
    if is_remote is True:
        return 1.0
    if prefs.remote_only:
        # A None (unknown) remote flag is not a rejection, but it is a risk.
        return 0.5 if is_remote is None else 0.0
    if not location.strip():
        return 0.5
    lowered = location.lower()
    for wanted in prefs.locations:
        if wanted.strip() and wanted.strip().lower() in lowered:
            return 1.0
    if "hybrid" in lowered and prefs.hybrid_ok:
        return 0.6
    if prefs.relocate_ok:
        return 0.55
    if not prefs.locations:
        return 0.6
    return 0.2


def _seniority_fit(title: str, wanted: str) -> tuple[float, str]:
    want_level = SENIORITY_LADDER.get((wanted or "").strip().lower())
    job_level = seniority_level(title)
    if want_level is None or job_level is None:
        return 0.6, ""
    distance = job_level - want_level
    if distance == 0:
        return 1.0, ""
    if distance == 1:
        return 0.75, f"One level up ({title})"
    if distance == -1:
        return 0.6, f"One level down ({title})"
    if distance > 1:
        return 0.15, f"{distance} levels above stated seniority ({title})"
    return 0.25, f"{abs(distance)} levels below stated seniority ({title})"


def _freshness(posted_at: Any) -> float:
    if not posted_at:
        return 0.5
    if isinstance(posted_at, str):
        try:
            posted_at = datetime.fromisoformat(posted_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.5
    if not isinstance(posted_at, datetime):
        return 0.5
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    age_days = (datetime.now(timezone.utc) - posted_at).total_seconds() / 86400
    if age_days < 0:
        return 1.0
    # Full marks for the first week, decaying towards zero at ~8 weeks.
    return max(0.0, min(1.0, math.exp(-max(0.0, age_days - 7) / 25)))


def rank_for_deep_scoring(
    jobs: list[dict[str, Any]],
    prefs: Preferences,
    *,
    limit: int = 50,
    min_score: float = 35.0,
) -> tuple[list[tuple[dict[str, Any], PrefilterResult]], list[tuple[dict[str, Any], PrefilterResult]]]:
    """Apply the prefilter and split into survivors and rejects."""
    kept: list[tuple[dict[str, Any], PrefilterResult]] = []
    dropped: list[tuple[dict[str, Any], PrefilterResult]] = []
    for job in jobs:
        verdict = prefilter(job, prefs)
        target = kept if (verdict.passed and verdict.score >= min_score) else dropped
        target.append((job, verdict))
    kept.sort(key=lambda pair: pair[1].score, reverse=True)
    # Anything past the limit is a reject for this run, not a survivor.
    dropped.extend(kept[limit:])
    return kept[:limit], dropped


# --- stage 2: batched triage ------------------------------------------------

TRIAGE_ITEM = obj(
    {
        "id": STR,
        "decision": enum("deep_look", "maybe", "no"),
        "rough_fit": {"type": "number", "minimum": 0, "maximum": 100},
        "reason": {
            "type": "string",
            "description": "One sentence. Name the deciding factor.",
        },
    },
    ["id", "decision", "rough_fit", "reason"],
)

TRIAGE_SCHEMA = obj(
    {
        "triage": arr(TRIAGE_ITEM, max_items=120),
        "notes": {
            "type": "string",
            "description": "Anything the candidate should know about this batch "
            "as a whole. Empty if nothing stands out.",
        },
    },
    ["triage", "notes"],
)


class MatcherAgent(Agent):
    name = "matcher"
    system = """\
You triage a batch of job listings against one candidate's career graph.

This is a cheap first pass, not a full assessment. For each listing decide:
- "deep_look": a plausible interview. The core requirements are met or nearly \
met, and the seniority and domain fit.
- "maybe": genuinely borderline — one real gap, or too little information in \
the posting to tell.
- "no": they would be screened out. Say which requirement does it.

Judge the requirements that decide a screen, not the wish list. Most postings \
list far more than they hire on. A missing "nice to have" is not a "no"; a \
missing hard requirement, a wrong domain, or a two-level seniority gap is.

Be decisive. A batch where everything is "maybe" is useless to the candidate. \
Return one entry per listing id you were given, and no others."""

    async def triage(
        self,
        *,
        career_graph: dict[str, Any],
        jobs: list[dict[str, Any]],
        batch_size: int | None = None,
        concurrency: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Returns {job_id: triage entry}. Batched to keep calls few.

        Batches are independent, so they run at the same time. Sequentially,
        a 50-listing shortlist waited out two of the slowest calls in the
        system end to end; the gateway's own cap still bounds the burst.

        Two settings decide the shape, and they pull against each other.
        Bigger batches mean fewer calls and less repeated context, which is
        cheaper. But a long call is the one that gets cut off by whatever sits
        between this service and the model, so TRIAGE_BATCH_SIZE is a guess
        about someone else's timeout.

        Rather than rely on the guess being right, a batch that comes back
        cut off is split in half and the halves are tried again, down to a
        single listing. The ceiling gets discovered instead of configured:
        set the batch too high and the first run pays a wasted call before
        settling, which is the whole cost of being wrong.
        """
        settings = get_settings()
        if batch_size is None:
            batch_size = settings.triage_batch_size
        if concurrency is None:
            concurrency = settings.triage_concurrency
        verdicts: dict[str, dict[str, Any]] = {}
        if not jobs:
            return verdicts

        profile_context = (
            "<candidate>\n" + _summarise_graph(career_graph) + "\n</candidate>"
        )
        batches = [jobs[i : i + batch_size] for i in range(0, len(jobs), batch_size)]
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def ask_batch(batch: list[dict[str, Any]]) -> dict[str, Any]:
            listing_text = "\n\n".join(_summarise_job(job) for job in batch)
            return await self.ask_json(
                "Triage these listings for the candidate.\n\n"
                f"<listings>\n{listing_text}\n</listings>",
                TRIAGE_SCHEMA,
                context=profile_context,
                max_tokens=8_000,
            )

        async def triage_batch(
            label: str, batch: list[dict[str, Any]]
        ) -> list[dict[str, Any]]:
            """One batch, halving itself for as long as it gets cut off."""
            async with semaphore:
                await self.log.info(f"Triaging batch {label} ({len(batch)} listings)")
                try:
                    return [await ask_batch(batch)]
                except CallTooLong as exc:
                    if len(batch) <= 1:
                        await self.log.warn(
                            f"Batch {label} holds one listing and still could not "
                            f"be triaged in {exc.elapsed_s:.0f}s — skipping "
                            f"'{batch[0].get('title', 'this listing')}'. It stays "
                            f"on the board unscored."
                        )
                        return []
                    await self.log.warn(
                        f"Batch {label} was cut off after {exc.elapsed_s:.0f}s. "
                        f"Splitting {len(batch)} listings in two and retrying."
                    )
            # Outside the semaphore: the halves need slots of their own, and
            # holding the parent's would deadlock a concurrency of one.
            middle = len(batch) // 2
            halves = await asyncio.gather(
                triage_batch(f"{label}a", batch[:middle]),
                triage_batch(f"{label}b", batch[middle:]),
            )
            return [payload for half in halves for payload in half]

        gathered = await asyncio.gather(
            *(
                triage_batch(f"{index}/{len(batches)}", batch)
                for index, batch in enumerate(batches, start=1)
            )
        )
        for payload in (payload for group in gathered for payload in group):
            for entry in payload.get("triage") or []:
                job_id = str(entry.get("id") or "")
                if job_id:
                    verdicts[job_id] = entry
            if payload.get("notes"):
                await self.log.info(payload["notes"])

        missing = len(jobs) - len(verdicts)
        if missing > 0:
            await self.log.warn(
                f"{missing} listing(s) could not be triaged and were left "
                f"unscored rather than guessed at."
            )

        keep = sum(1 for v in verdicts.values() if v.get("decision") == "deep_look")
        maybe = sum(1 for v in verdicts.values() if v.get("decision") == "maybe")
        await self.log.result(
            f"Triage done: {keep} for a deep look, {maybe} borderline, "
            f"{len(verdicts) - keep - maybe} ruled out"
        )
        return verdicts


def _summarise_graph(graph: dict[str, Any]) -> str:
    skills = graph.get("skills") or []
    strong = [
        s.get("name", "")
        for s in skills
        if s.get("proficiency") in ("strong", "expert")
    ]
    working = [s.get("name", "") for s in skills if s.get("proficiency") == "working"]
    impact = [i.get("statement", "") for i in (graph.get("impact") or [])[:6]]
    lines = [
        f"Headline: {graph.get('headline', '')}",
        f"Seniority: {graph.get('seniority', '')} "
        f"({graph.get('total_years_experience', '?')} years)",
        f"Domains: {', '.join(graph.get('primary_domains') or [])}",
        f"Role families: {', '.join(graph.get('role_families') or [])}",
        f"Strong/expert skills: {', '.join(strong[:30])}",
        f"Working knowledge: {', '.join(working[:25])}",
        f"Known gaps: {', '.join(graph.get('gaps') or [])}",
    ]
    if impact:
        lines.append("Selected achievements:\n" + "\n".join(f"  - {i}" for i in impact))
    return "\n".join(lines)


def _summarise_job(job: dict[str, Any], description_chars: int = 1600) -> str:
    """Compact rendering for triage. Full text is only sent for deep scoring."""
    salary = ""
    if job.get("salary_min") or job.get("salary_max"):
        low = job.get("salary_min") or "?"
        high = job.get("salary_max") or "?"
        salary = f"\nPay: {low}-{high} {job.get('salary_currency') or ''}".rstrip()
    remote = job.get("remote")
    remote_text = "remote" if remote is True else ("on-site/hybrid" if remote is False else "unstated")
    description = (job.get("description") or "").strip()
    if len(description) > description_chars:
        description = description[:description_chars] + " […]"
    return (
        f"<listing id=\"{job.get('id')}\">\n"
        f"Title: {job.get('title')}\n"
        f"Company: {job.get('company')}\n"
        f"Location: {job.get('location')} ({remote_text})"
        f"{salary}\n"
        f"Source: {job.get('source')}\n"
        f"Description:\n{description or '(none provided)'}\n"
        "</listing>"
    )


__all__ = [
    "MatcherAgent",
    "PrefilterResult",
    "prefilter",
    "rank_for_deep_scoring",
    "seniority_level",
    "tokens",
    "_summarise_graph",
    "_summarise_job",
]
