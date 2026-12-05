"""Pipeline 1 — find jobs worth applying to.

Stages, in cost order. Each one exists to make the next one cheaper:

  1. Career graph      one Claude call, cached on the profile.
  2. Scouts            no Claude. Fan out across the enabled sources.
  3. Dedupe + store    no Claude.
  4. Prefilter         no Claude. Thousands -> a few dozen.
  5. Triage            one Claude call per 10 listings, 3 at a time.
  6. Deep screen       two Claude calls per survivor (screen + critique).
  7. Approval gate     the user picks what to apply to.

Steps 2-4 are why this fits inside a subscription usage window: only what
survives rules-based filtering ever reaches a model.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .. import db
from ..agents.matcher import MatcherAgent, rank_for_deep_scoring
from ..agents.profile import ProfileAgent
from ..agents.recruiter import CriticAgent, RecruiterSimulatorAgent, merge_assessment
from ..agents.sources import RawJob, SourceOutcome, active_sources, dedupe, fetch_all
from ..config import get_settings
from ..models import Preferences
from ..services.history import build_digest
from .base import PipelineError, RunContext, json_safe

log = logging.getLogger(__name__)

# How many survivors get the expensive two-call deep screen.
DEEP_SCREEN_LIMIT = 20
PREFILTER_LIMIT = 50
DEEP_SCREEN_CONCURRENCY = 2


async def run(ctx: RunContext) -> dict[str, Any]:
    settings = get_settings()
    prefs = await ctx.preferences()
    resume_id, resume = await ctx.master_resume()
    resume_text = resume.all_text() if resume else ""

    if not resume_text.strip():
        await ctx.log.warn(
            "No resume yet, so matching will be weak. Upload one and run "
            "Build Resume first for much better results."
        )

    # --- 1. career graph ---------------------------------------------------
    await ctx.phase("Building your career profile", 0.05)
    graph = await ctx.career_graph()
    refresh = bool(ctx.params.get("refresh_profile")) or not graph.get("skills")
    if refresh and resume_text.strip():
        digest = await build_digest(ctx.user_id, budget_chars=30_000)
        if digest.messages_used:
            await ctx.log.info(
                f"Including {digest.messages_used} message(s) from "
                f"{digest.threads_used} conversation(s)"
            )
        graph = await ProfileAgent(
            ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
        ).build(
            resume_text=resume_text,
            history_digest=digest.text,
            stated_preferences=prefs.model_dump(exclude_defaults=True),
        )
        await ctx.save_career_graph(json_safe(graph))
    elif graph.get("skills"):
        await ctx.log.info("Reusing your existing career profile")

    await ctx.ensure_not_cancelled()

    # --- 2. scouts ---------------------------------------------------------
    sources, skipped = active_sources(settings)
    for name, reason in skipped:
        await ctx.log.warn(f"Source '{name}' skipped: {reason}")
    if not sources:
        raise PipelineError(
            "No job sources are enabled. Set COMPANY_BOARDS (e.g. "
            "'greenhouse:stripe,lever:netflix') or ENABLED_SOURCES, or add "
            "credentials for Adzuna/Jooble/USAJobs."
        )

    await ctx.phase(f"Searching {len(sources)} job sources", 0.15)
    query = _build_query(prefs)

    async def report(outcome: SourceOutcome) -> None:
        if outcome.error:
            await ctx.log.warn(
                f"{outcome.source}: {outcome.error}", duration_ms=outcome.duration_ms
            )
        else:
            await ctx.log.info(
                f"{outcome.source}: {len(outcome.jobs)} listing(s)",
                duration_ms=outcome.duration_ms,
            )

    outcomes = await fetch_all(settings, query, sources, on_done=report)
    raw_jobs: list[RawJob] = [job for outcome in outcomes for job in outcome.jobs]
    source_errors = {o.source: o.error for o in outcomes if o.error}

    if not raw_jobs:
        detail = "; ".join(f"{k}: {v}" for k, v in source_errors.items())
        raise PipelineError(
            "No listings came back from any source."
            + (f" Errors: {detail}" if detail else "")
        )

    # --- 3. dedupe + store -------------------------------------------------
    unique = dedupe(raw_jobs)
    await ctx.phase(
        f"{len(raw_jobs)} listings found, {len(unique)} after removing duplicates",
        0.3,
    )
    stored = await _upsert_jobs(ctx.user_id, unique)
    await ctx.ensure_not_cancelled()

    # --- 4. prefilter ------------------------------------------------------
    kept, dropped = rank_for_deep_scoring(
        stored,
        prefs,
        limit=int(ctx.params.get("prefilter_limit") or PREFILTER_LIMIT),
        min_score=float(ctx.params.get("min_prefilter_score") or 35.0),
    )
    await ctx.phase(
        f"{len(kept)} listings pass your filters (of {len(stored)})", 0.4
    )
    await ctx.log.info(
        "Prefilter is deterministic — no Claude tokens spent on the "
        f"{len(dropped)} that did not pass.",
        rejected_reasons=_rejection_summary(dropped),
    )
    if not kept:
        return await _finish_empty(ctx, stored, dropped)

    for job, verdict in kept[:12]:
        await ctx.log.info(
            f"  {verdict.score:5.1f}  {job['title']} — {job['company']}",
            job_id=str(job["id"]),
        )

    # --- 5. triage ---------------------------------------------------------
    await ctx.phase("Triaging the shortlist", 0.5)
    triage = await MatcherAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    ).triage(
        career_graph=graph,
        jobs=[job for job, _ in kept],
        before_each=ctx.ensure_not_cancelled,
    )

    deep: list[dict[str, Any]] = []
    for job, verdict in kept:
        entry = triage.get(str(job["id"])) or {}
        decision = entry.get("decision")
        if decision == "deep_look":
            deep.append(job)
        elif decision == "maybe" and len(deep) < DEEP_SCREEN_LIMIT:
            deep.append(job)
    # One role posted in five cities is five rows — correct, because location
    # matters to the candidate — but it is one opportunity and one description.
    # Screening each copy would spend two Claude calls per city to reach the
    # same verdict, which is the one thing this design cannot afford.
    deep, collapsed = _collapse_same_role(deep)
    if collapsed:
        await ctx.log.info(
            f"Folded {collapsed} duplicate posting(s) of a role already on the "
            "list — same company, same title, different city. Each is screened "
            "once; the other locations are listed on it."
        )
    deep = deep[: int(ctx.params.get("deep_limit") or DEEP_SCREEN_LIMIT)]

    await ctx.checkpoint(triage=json_safe(triage))
    await ctx.ensure_not_cancelled()

    if not deep:
        return await _finish_empty(ctx, stored, dropped, triage=triage)

    # --- 6. deep screen ----------------------------------------------------
    await ctx.phase(f"Screening {len(deep)} roles in depth", 0.6)
    scores = await _deep_screen(ctx, graph, deep, resume_text, prefs)

    if not scores:
        # Every screen failed. _deep_screen swallows per-job errors so that
        # one bad listing cannot sink a run, which is right — but when none
        # survive, there is nothing to approve, and an empty approval gate
        # asking the candidate to "pick the ones to apply to" is worse than
        # saying plainly that the screening stage could not run.
        await ctx.phase("Screening could not complete", 1.0)
        await ctx.log.warn(
            f"{len(deep)} role(s) reached the screening stage and none could "
            "be scored. The listings are saved, so a new run will reuse them "
            "without re-fetching; the earlier warnings say what failed."
        )
        return {
            "fetched": len(raw_jobs),
            "stored": len(stored),
            "prefiltered": len(kept),
            "reached_screening": len(deep),
            "screened": 0,
        }

    # --- 7. approval gate --------------------------------------------------
    scores.sort(key=lambda row: row["interview_likelihood"], reverse=True)
    await _store_scores(ctx, scores)

    recommended = [row for row in scores if row.get("apply_recommended")]
    await ctx.phase("Ready for your review", 0.95)
    await ctx.log.result(
        f"{len(recommended)} of {len(scores)} roles are worth applying to",
        top=[
            {
                "title": row["title"],
                "company": row["company"],
                "interview_likelihood": row["interview_likelihood"],
            }
            for row in scores[:8]
        ],
    )

    await ctx.park_for_approval(
        subject_type="job_shortlist",
        summary=(
            f"{len(recommended)} recommended of {len(scores)} screened. "
            "Pick the ones to apply to."
        ),
        payload={
            "scored": json_safe(scores),
            "counts": {
                "fetched": len(raw_jobs),
                "unique": len(unique),
                "prefiltered": len(kept),
                "screened": len(scores),
                "recommended": len(recommended),
            },
            "source_errors": source_errors,
        },
    )
    raise AssertionError("unreachable: park_for_approval always raises")


async def resume_after_approval(
    ctx: RunContext, approval: dict[str, Any]
) -> dict[str, Any]:
    """The user has picked their jobs. Record the picks and finish."""
    selected = [str(job_id) for job_id in (approval.get("selected_ids") or [])]
    payload = approval.get("payload") or {}
    scored = payload.get("scored") or []

    if approval.get("status") == "rejected":
        await ctx.log.result("Shortlist dismissed. Nothing will be applied to.")
        return {"selected": [], "dismissed": True}

    if not selected:
        selected = [
            str(row["job_id"]) for row in scored if row.get("apply_recommended")
        ]
        await ctx.log.info(
            f"No specific picks, so taking the {len(selected)} recommended roles"
        )

    await ctx.log.result(
        f"{len(selected)} role(s) approved for applying. "
        "Press Start on Apply when you are ready.",
        selected=selected,
    )
    return {
        "selected": selected,
        "counts": payload.get("counts", {}),
    }


# --- helpers ----------------------------------------------------------------


def _build_query(prefs: Preferences) -> dict[str, Any]:
    return {
        "titles": prefs.titles or [],
        "location": prefs.locations[0] if prefs.locations else "",
        "remote_only": prefs.remote_only,
        "adzuna_country": prefs.adzuna_country or "gb",
    }


async def _upsert_jobs(user_id: str, jobs: list[RawJob]) -> list[dict[str, Any]]:
    """Insert new listings, refresh last_seen_at on ones already known."""
    if not jobs:
        return []
    rows: list[dict[str, Any]] = []
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            for job in jobs:
                record = await conn.fetchrow(
                    """
                    INSERT INTO jobs (
                        user_id, fingerprint, source, source_job_id, title,
                        company, location, remote, employment_type, salary_min,
                        salary_max, salary_currency, description, url, apply_url,
                        ats_vendor, posted_at, raw
                    )
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,
                            $16,$17,$18)
                    ON CONFLICT (user_id, fingerprint) DO UPDATE
                    SET last_seen_at = now(),
                        -- Keep the richest copy: a later source may carry the
                        -- full description where the first had a snippet.
                        description = CASE
                            WHEN length(EXCLUDED.description)
                                 > length(jobs.description)
                            THEN EXCLUDED.description ELSE jobs.description END,
                        apply_url = COALESCE(NULLIF(EXCLUDED.apply_url, ''),
                                             jobs.apply_url),
                        ats_vendor = CASE
                            WHEN jobs.ats_vendor = 'unknown'
                            THEN EXCLUDED.ats_vendor ELSE jobs.ats_vendor END,
                        salary_min = COALESCE(jobs.salary_min, EXCLUDED.salary_min),
                        salary_max = COALESCE(jobs.salary_max, EXCLUDED.salary_max)
                    RETURNING id, title, company, location, remote,
                              employment_type, salary_min, salary_max,
                              salary_currency, description, url, apply_url,
                              source, ats_vendor, posted_at
                    """,
                    user_id,
                    job.fingerprint(),
                    job.source,
                    job.source_job_id,
                    job.title[:500],
                    job.company[:300],
                    job.location[:300],
                    job.remote,
                    job.employment_type[:120],
                    job.salary_min,
                    job.salary_max,
                    job.salary_currency[:12],
                    job.description,
                    job.url[:2000],
                    job.apply_url[:2000],
                    job.ats_vendor,
                    job.posted_at,
                    job.raw,
                )
                if record is not None:
                    row = dict(record)
                    row["id"] = str(row["id"])
                    rows.append(row)
    return rows


def _collapse_same_role(jobs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keep one posting per (company, title); list the rest as other locations.

    The survivor is the one worth applying through: a known ATS vendor first
    (its form can be automated), then the fullest description.
    """
    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    folded = 0

    for job in jobs:
        key = (
            (job.get("company") or "").strip().casefold(),
            (job.get("title") or "").strip().casefold(),
        )
        incumbent = chosen.get(key)
        if incumbent is None:
            chosen[key] = {**job, "also_posted_in": [], "sibling_ids": []}
            order.append(key)
            continue

        folded += 1
        winner, loser = incumbent, job
        if _apply_rank(job) > _apply_rank(incumbent):
            winner = {**job, "also_posted_in": incumbent["also_posted_in"],
                      "sibling_ids": incumbent["sibling_ids"]}
            loser = incumbent
        location = (loser.get("location") or "").strip()
        if location and location not in winner["also_posted_in"]:
            winner["also_posted_in"].append(location)
        winner["sibling_ids"].append(str(loser.get("id")))
        chosen[key] = winner

    return [chosen[key] for key in order], folded


def _apply_rank(job: dict[str, Any]) -> tuple[bool, int]:
    vendor = (job.get("ats_vendor") or "unknown").lower()
    return (vendor != "unknown", len(job.get("description") or ""))


async def _deep_screen(
    ctx: RunContext,
    graph: dict[str, Any],
    jobs: list[dict[str, Any]],
    resume_text: str,
    prefs: Preferences,
) -> list[dict[str, Any]]:
    """Screen + critique each job, a couple at a time.

    Concurrency is deliberately low: the gateway has its own cap, and a burst
    here would just queue behind it while making the progress log jump about.
    """
    recruiter = RecruiterSimulatorAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    )
    critic = CriticAgent(ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id)
    semaphore = asyncio.Semaphore(DEEP_SCREEN_CONCURRENCY)
    preferences = prefs.model_dump(exclude_defaults=True)
    done = 0
    total = len(jobs)
    results: list[dict[str, Any]] = []

    async def screen_one(job: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal done
        async with semaphore:
            await ctx.ensure_not_cancelled()
            label = f"{job['title']} — {job['company']}"
            try:
                assessment = await recruiter.screen(
                    career_graph=graph,
                    job=job,
                    resume_text=resume_text,
                    preferences=preferences,
                )
                critique = await critic.critique(
                    career_graph=graph,
                    job=job,
                    assessment=assessment,
                    resume_text=resume_text,
                    preferences=preferences,
                )
            except Exception as exc:  # noqa: BLE001 - one job must not sink the run
                await ctx.log.warn(f"Could not screen {label}: {exc}")
                return None

            merged = merge_assessment(assessment, critique)
            done += 1
            await ctx.log.info(
                f"[{done}/{total}] {merged['interview_likelihood']:.0f}% "
                f"({merged['verdict']}) {label}"
                + (
                    f"  [critic {merged['critic_adjustment']:+.0f}]"
                    if merged["critic_adjustment"]
                    else ""
                ),
                job_id=job["id"],
            )
            await ctx.log.progress(0.6 + 0.3 * done / max(1, total))
            return {
                **merged,
                "job_id": job["id"],
                "title": job["title"],
                "company": job["company"],
                "location": job["location"],
                "url": job["url"],
                "apply_url": job.get("apply_url") or job["url"],
                "ats_vendor": job.get("ats_vendor") or "unknown",
                # Other cities the same role is open in, folded in before
                # screening. Worth showing: the candidate may want Dublin.
                "also_posted_in": job.get("also_posted_in") or [],
            }

    for outcome in await asyncio.gather(*(screen_one(job) for job in jobs)):
        if outcome is not None:
            results.append(outcome)
    return results


async def _store_scores(ctx: RunContext, scores: list[dict[str, Any]]) -> None:
    for row in scores:
        await db.execute(
            """
            INSERT INTO job_scores (
                user_id, job_id, run_id, interview_likelihood, fit_score,
                verdict, must_haves, gaps, red_flags, reasoning, critic_notes,
                critic_adjustment, apply_recommended, assessment
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
            ON CONFLICT (job_id, run_id) DO UPDATE
            SET interview_likelihood = EXCLUDED.interview_likelihood,
                fit_score = EXCLUDED.fit_score,
                verdict = EXCLUDED.verdict,
                must_haves = EXCLUDED.must_haves,
                gaps = EXCLUDED.gaps,
                red_flags = EXCLUDED.red_flags,
                reasoning = EXCLUDED.reasoning,
                critic_notes = EXCLUDED.critic_notes,
                critic_adjustment = EXCLUDED.critic_adjustment,
                apply_recommended = EXCLUDED.apply_recommended,
                assessment = EXCLUDED.assessment
            """,
            ctx.user_id,
            row["job_id"],
            ctx.run_id,
            row.get("interview_likelihood"),
            row.get("fit_score"),
            row.get("verdict", ""),
            json_safe(row.get("requirements") or []),
            json_safe(row.get("gaps") or []),
            json_safe(row.get("red_flags") or []),
            row.get("reasoning", ""),
            row.get("critic_notes", ""),
            row.get("critic_adjustment") or 0,
            bool(row.get("apply_recommended")),
            # Keep the rest of what the screen produced — differentiators and
            # tailoring advice are the parts the candidate can act on.
            json_safe(
                {
                    key: row[key]
                    for key in (
                        "differentiators",
                        "tailoring_advice",
                        "interview_likelihood_before_critique",
                        "critic_overstated",
                        "critic_missed_blockers",
                    )
                    if key in row
                }
            ),
        )


def _rejection_summary(
    dropped: list[tuple[dict[str, Any], Any]]
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for _, verdict in dropped:
        key = verdict.rejected_by or "below_threshold"
        counts[key] = counts.get(key, 0) + 1
    return counts


async def _finish_empty(
    ctx: RunContext,
    stored: list[dict[str, Any]],
    dropped: list[tuple[dict[str, Any], Any]],
    triage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reasons = _rejection_summary(dropped)
    advice: list[str] = []
    if reasons.get("not_remote"):
        advice.append(
            f"{reasons['not_remote']} were dropped for not being remote — "
            "turn off remote-only to see them."
        )
    if reasons.get("below_salary_floor"):
        advice.append(
            f"{reasons['below_salary_floor']} were below your salary floor."
        )
    if reasons.get("below_threshold", 0) > len(stored) * 0.8:
        advice.append(
            "Almost everything scored low, which usually means the target "
            "titles or must-have skills are too narrow."
        )
    if not advice:
        advice.append(
            "Add more company boards with COMPANY_BOARDS, or widen your target "
            "titles and locations."
        )

    await ctx.log.result(
        "Nothing matched well enough to be worth your time. " + " ".join(advice),
        rejected_reasons=reasons,
    )
    return {
        "selected": [],
        "counts": {"unique": len(stored), "prefiltered": 0, "screened": 0},
        "advice": advice,
        "triage": json_safe(triage or {}),
    }
