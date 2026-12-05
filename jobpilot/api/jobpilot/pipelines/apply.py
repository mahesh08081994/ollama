"""Pipeline 3 — apply, on approval.

For each approved job:

  1. Route it. A Greenhouse/Lever/Ashby/SmartRecruiters/Workable form needs no
     account, so it can be automated. A blocklisted domain never is. Anything
     else becomes a manual hand-off with everything prepared.
  2. Tailor the resume and write the cover letter; render the PDF.
  3. Draft answers to the screening questions.
  4. Read the real form, map it to the candidate's data, and harden the plan
     against the page.
  5. Fill the form for real, screenshot it, and stop.
  6. Wait for approval.
  7. Submit only what was approved, then record the confirmation.

Step 5 is a dry run in the only sense that matters: everything happens except
the click on Submit. What the user approves is a screenshot of their actual
filled-in application, not a prediction of one.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from typing import Any

from .. import db
from ..agents.apply import ApplicationPlannerAgent, FormAgent, sanitise_plan
from ..agents.resume import TailorAgent
from ..config import get_settings
from ..models import ResumeContent
from ..services import browser, resume_io
from ..services.storage import get_storage, safe_key
from .base import PipelineError, RunContext, json_safe

log = logging.getLogger(__name__)

# Boards whose application forms work without an account.
AUTO_FORM_VENDORS = {
    "greenhouse", "lever", "ashby", "smartrecruiters", "workable",
}
PREPARE_CONCURRENCY = 2


async def run(ctx: RunContext) -> dict[str, Any]:
    job_ids = [str(item) for item in (ctx.params.get("job_ids") or [])]
    if not job_ids:
        job_ids = await _jobs_from_last_discovery(ctx)
    if not job_ids:
        raise PipelineError(
            "No jobs selected. Run Find Jobs, approve a shortlist, then press "
            "Start here."
        )

    resume_id, master = await ctx.master_resume()
    if master is None:
        raise PipelineError(
            "No master resume yet. Run Build Resume first — applying without "
            "one would send a blank application."
        )

    jobs = await _load_jobs(ctx.user_id, job_ids)
    await ctx.phase(f"Preparing {len(jobs)} application(s)", 0.05)

    prepared: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(PREPARE_CONCURRENCY)
    done = 0

    async def prepare(job: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal done
        async with semaphore:
            await ctx.ensure_not_cancelled()
            try:
                record = await _prepare_one(ctx, job, master)
            except Exception as exc:  # noqa: BLE001 - one job must not sink the run
                await ctx.log.error(
                    f"Could not prepare {job['title']} at {job['company']}: {exc}"
                )
                await _upsert_application(
                    ctx, job, status="failed", route="unknown", error=str(exc)
                )
                return None
            done += 1
            await ctx.log.progress(0.05 + 0.8 * done / max(1, len(jobs)))
            return record

    for outcome in await asyncio.gather(*(prepare(job) for job in jobs)):
        if outcome is not None:
            prepared.append(outcome)

    # Four outcomes, and every prepared application is in exactly one of
    # them. An earlier version parked only when something was ready to
    # submit, which stranded the common case: a form filled in correctly
    # with two questions only the candidate can answer. The work was in the
    # database and the run said "0 applications".
    groups = _group(prepared)

    await ctx.phase("Ready for your review", 0.9)
    await ctx.log.result(_describe_outcome(groups))

    if not prepared:
        return {"prepared": 0, "submitted": 0}

    await ctx.park_for_approval(
        subject_type="application",
        summary=_approval_summary(groups),
        payload={"applications": json_safe(prepared)},
    )
    raise AssertionError("unreachable: park_for_approval always raises")


def _group(prepared: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Sort prepared applications by what the candidate has to do next."""
    groups: dict[str, list[dict[str, Any]]] = {
        "ready": [], "needs_input": [], "handoff": [], "blocked": []
    }
    for item in prepared:
        if item["route"] != "auto_form":
            groups["handoff"].append(item)
        elif item["status"] == "awaiting_approval":
            groups["ready"].append(item)
        elif item["status"] == "needs_input":
            groups["needs_input"].append(item)
        else:
            groups["blocked"].append(item)
    return groups


def _describe_outcome(groups: dict[str, list[dict[str, Any]]]) -> str:
    total = sum(len(items) for items in groups.values())
    if not total:
        return "Nothing could be prepared."
    parts = []
    if groups["ready"]:
        parts.append(f"{len(groups['ready'])} ready to submit")
    if groups["needs_input"]:
        parts.append(
            f"{len(groups['needs_input'])} waiting on answers only you can give"
        )
    if groups["handoff"]:
        parts.append(f"{len(groups['handoff'])} to send by hand")
    if groups["blocked"]:
        parts.append(f"{len(groups['blocked'])} not worth sending")
    return f"Prepared {total} application(s): " + ", ".join(parts) + "."


def _approval_summary(groups: dict[str, list[dict[str, Any]]]) -> str:
    if groups["ready"]:
        summary = f"{len(groups['ready'])} application(s) filled in and ready to submit."
    else:
        summary = "No application is ready to submit yet."
    if groups["needs_input"]:
        summary += (
            f" {len(groups['needs_input'])} need an answer from you first — the "
            "questions are on each one."
        )
    if groups["handoff"]:
        summary += f" {len(groups['handoff'])} need a manual hand-off."
    if groups["blocked"]:
        summary += f" {len(groups['blocked'])} were not worth sending."
    return summary


async def resume_after_approval(
    ctx: RunContext, approval: dict[str, Any]
) -> dict[str, Any]:
    """Submit the approved applications. This is the only code that submits."""
    payload = approval.get("payload") or {}
    prepared = payload.get("applications") or []

    if approval.get("status") == "rejected":
        for item in prepared:
            await db.execute(
                "UPDATE applications SET status = 'draft', updated_at = now() "
                "WHERE id = $1",
                item["application_id"],
            )
        await ctx.phase("Nothing submitted", 1.0)
        await ctx.log.result("Nothing submitted. The drafts are kept.")
        return {"submitted": 0, "rejected": True}

    selected = {str(item) for item in (approval.get("selected_ids") or [])}
    targets = [
        item
        for item in prepared
        if item["route"] == "auto_form"
        and item["status"] == "awaiting_approval"
        and (not selected or item["application_id"] in selected)
    ]
    if not targets:
        await ctx.log.warn("Nothing selected to submit.")
        return {"submitted": 0}

    await ctx.phase(f"Submitting {len(targets)} application(s)", 0.92)
    submitted = 0
    failed = 0

    for index, item in enumerate(targets, start=1):
        await ctx.ensure_not_cancelled()
        label = f"{item['title']} at {item['company']}"
        await db.execute(
            "UPDATE applications SET status = 'submitting', updated_at = now() "
            "WHERE id = $1",
            item["application_id"],
        )
        try:
            uploads = await _materialise_uploads(item)
            try:
                result = await browser.execute_plan(
                    item["apply_url"],
                    item["fill_plan"],
                    file_uploads=uploads,
                    submit=True,
                )
            finally:
                _cleanup(uploads)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            await ctx.log.error(f"[{index}/{len(targets)}] {label}: {exc}")
            await db.execute(
                """
                UPDATE applications
                SET status = 'failed', error = $2, updated_at = now()
                WHERE id = $1
                """,
                item["application_id"],
                str(exc)[:2000],
            )
            continue

        artifacts = await _store_screenshot(
            ctx, item["application_id"], result.screenshot_png, "submitted"
        )
        if result.submitted:
            submitted += 1
            await ctx.log.result(
                f"[{index}/{len(targets)}] Submitted: {label}"
                + (f" — {result.confirmation_text}" if result.confirmation_text else "")
            )
            await db.execute(
                """
                UPDATE applications
                SET status = 'submitted', submitted_at = now(),
                    confirmation = $2, artifacts = artifacts || $3::jsonb,
                    error = NULL, updated_at = now()
                WHERE id = $1
                """,
                item["application_id"],
                result.confirmation_text[:1000] or result.final_url[:1000],
                artifacts,
            )
        else:
            failed += 1
            await ctx.log.warn(
                f"[{index}/{len(targets)}] {label}: {result.stopped_reason or 'no confirmation seen'}"
            )
            await db.execute(
                """
                UPDATE applications
                SET status = 'needs_input', error = $2,
                    artifacts = artifacts || $3::jsonb, updated_at = now()
                WHERE id = $1
                """,
                item["application_id"],
                result.stopped_reason[:2000],
                artifacts,
            )

    await ctx.phase(
        f"Submitted {submitted} application(s)"
        + (f", {failed} left for you" if failed else ""),
        1.0,
    )
    await ctx.log.result(
        f"Done: {submitted} submitted, {failed} need you to finish them."
    )
    return {"submitted": submitted, "failed": failed, "attempted": len(targets)}


# --- preparing one application ---------------------------------------------


async def _prepare_one(
    ctx: RunContext, job: dict[str, Any], master: ResumeContent
) -> dict[str, Any]:
    settings = get_settings()
    label = f"{job['title']} at {job['company']}"
    apply_url = job.get("apply_url") or job.get("url") or ""
    route = _route_for(job, apply_url)

    if route == "blocked":
        await ctx.log.warn(
            f"{label}: {browser.domain_of(apply_url)} forbids automated "
            "applications. Preparing it for you to send by hand."
        )
    elif route == "manual_handoff":
        await ctx.log.info(
            f"{label}: this board needs an account, so it is a hand-off. "
            "Everything will be prepared for you."
        )

    # --- tailor -------------------------------------------------------------
    assessment = await _latest_assessment(ctx.user_id, job["id"])
    tailored = await TailorAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    ).tailor(resume=master, job=job, assessment=assessment)

    tailored_resume = ResumeContent.model_validate(tailored["resume"])
    cover_letter = tailored.get("cover_letter") or ""
    tailored_id = await _save_tailored(ctx, tailored_resume, job, tailored)

    application_id = await _upsert_application(
        ctx,
        job,
        status="prepared",
        route=route,
        resume_id=tailored_id,
        cover_letter=cover_letter,
    )

    artifact_keys = await _render_application_files(
        ctx, application_id, tailored_resume, cover_letter
    )

    # --- plan the answers ---------------------------------------------------
    planner = ApplicationPlannerAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    )
    plan = await planner.plan(
        job=job,
        career_graph=await ctx.career_graph(),
        preferences=(await ctx.preferences()).model_dump(exclude_defaults=True),
        answer_bank=await ctx.answer_bank(),
        assessment=assessment,
    )
    drafted = plan.get("likely_questions") or []
    blocking = [item for item in drafted if item.get("needs_user_input")]

    if plan.get("readiness") == "do_not_apply":
        await ctx.log.warn(
            f"{label}: not applying — {plan.get('readiness_reason')}"
        )
        await db.execute(
            """
            UPDATE applications
            SET status = 'blocked', error = $2, open_questions = $3,
                form_plan = $4, updated_at = now()
            WHERE id = $1
            """,
            application_id,
            str(plan.get("readiness_reason"))[:2000],
            json_safe(blocking),
            json_safe({"planner": plan}),
        )
        return _record(
            application_id, job, route, "blocked", apply_url, [], blocking,
            artifact_keys, cover_letter, plan, None,
            blocked_reason=str(plan.get("readiness_reason") or ""),
        )

    if route != "auto_form":
        await db.execute(
            """
            UPDATE applications
            SET status = 'manual_handoff', open_questions = $2, form_plan = $3,
                updated_at = now()
            WHERE id = $1
            """,
            application_id,
            json_safe(blocking),
            json_safe({"planner": plan}),
        )
        return _record(
            application_id, job, route, "manual_handoff", apply_url, [],
            blocking, artifact_keys, cover_letter, plan, None,
        )

    # --- read the real form -------------------------------------------------
    await ctx.log.info(f"{label}: opening the application form")
    inspection = await browser.inspect_form(apply_url)
    inspection_dict = inspection.to_dict()
    await _store_screenshot(
        ctx, application_id, inspection.screenshot_png, "form"
    )

    if inspection.needs_login or inspection.has_captcha or not inspection.fields:
        reason = (
            "the form needs an account"
            if inspection.needs_login
            else "there is a CAPTCHA"
            if inspection.has_captcha
            else "no form fields could be found"
        )
        await ctx.log.warn(f"{label}: {reason}. Handing this one to you.")
        await db.execute(
            """
            UPDATE applications
            SET status = 'manual_handoff', route = 'manual_handoff',
                error = $2, form_plan = $3, open_questions = $4,
                updated_at = now()
            WHERE id = $1
            """,
            application_id,
            reason,
            json_safe({"planner": plan, "inspection": inspection_dict}),
            json_safe(blocking),
        )
        return _record(
            application_id, job, "manual_handoff", "manual_handoff", apply_url,
            [], blocking, artifact_keys, cover_letter, plan, inspection_dict,
            blocked_reason=reason,
        )

    form_plan = await FormAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    ).build_plan(
        inspection=inspection_dict,
        job=job,
        resume_text=resume_io.render_text(tailored_resume),
        cover_letter=cover_letter,
        preferences=(await ctx.preferences()).model_dump(exclude_defaults=True),
        answer_bank=await ctx.answer_bank(),
        drafted_answers=drafted,
    )

    fills, extra_skips = sanitise_plan(form_plan, inspection_dict)
    for skip in extra_skips:
        await ctx.log.warn(
            f"{label}: dropped a field — {skip['reason']} "
            f"({skip.get('label') or skip['selector']})"
        )

    open_questions = list(form_plan.get("open_questions") or [])
    # The planner's questions are preparation for the interview and for
    # questions this particular form may not even ask. They belong in front of
    # the candidate, but they must not hold back a form that is filled in:
    # "How did you hear about this role?" is not a field on this page.
    for item in blocking:
        open_questions.append(
            {
                "selector": "",
                "label": item.get("question_text", ""),
                "question": item.get("why") or item.get("question_text", ""),
                "required": False,
                "kind": "preparation",
                "suggested_answer": item.get("answer", ""),
                "options": [],
            }
        )

    # --- fill it for real, without submitting -------------------------------
    uploads = await _materialise_uploads(
        {"artifacts": artifact_keys, "fill_plan": fills}
    )
    try:
        dry_run = await browser.execute_plan(
            apply_url, fills, file_uploads=uploads, submit=False
        )
    finally:
        _cleanup(uploads)

    screenshot_artifacts = await _store_screenshot(
        ctx, application_id, dry_run.screenshot_png, "filled"
    )
    all_artifacts = artifact_keys + screenshot_artifacts

    for selector, error in dry_run.failed:
        await ctx.log.warn(f"{label}: could not fill {selector} — {error}")

    # Whether this can be submitted is the page's call, not the model's. After
    # the fill, the page itself reports which required fields it still
    # rejects — an empty required question, or the attestation tick-box the
    # plan leaves alone on purpose.
    blockers = list(dry_run.blocking_fields)
    open_questions = _merge_blockers(open_questions, blockers)

    status = "needs_input" if blockers else "awaiting_approval"
    if dry_run.stopped_reason and not blockers:
        status = "needs_input"
        open_questions.append(
            {
                "selector": "",
                "label": "Blocked on the page",
                "question": dry_run.stopped_reason,
                "required": True,
                "suggested_answer": "",
                "options": [],
            }
        )
    if blockers:
        await ctx.log.warn(f"{label}: {browser.describe_blockers(blockers)}")

    await db.execute(
        """
        UPDATE applications
        SET status = $2, form_plan = $3, open_questions = $4,
            artifacts = $5::jsonb, error = NULL, updated_at = now()
        WHERE id = $1
        """,
        application_id,
        status,
        json_safe(
            {
                "planner": plan,
                "inspection": inspection_dict,
                "fills": fills,
                "skipped": (form_plan.get("skipped") or []) + extra_skips,
                "summary": form_plan.get("summary", ""),
                "dry_run": dry_run.to_dict(),
            }
        ),
        json_safe(open_questions),
        json_safe(all_artifacts),
    )

    await ctx.log.result(
        f"{label}: {len(dry_run.filled)} field(s) filled"
        + (
            f", {len(blockers)} still need you on the page"
            if blockers
            else ", ready to submit"
        ),
        application_id=application_id,
    )

    return _record(
        application_id, job, "auto_form", status, apply_url, fills,
        open_questions, all_artifacts, cover_letter, plan, inspection_dict,
        summary=form_plan.get("summary", ""),
        skipped=(form_plan.get("skipped") or []) + extra_skips,
        blocked_reason=(
            dry_run.stopped_reason or browser.describe_blockers(blockers)
        ),
        filled_count=len(dry_run.filled),
    )


def _merge_blockers(
    open_questions: list[dict[str, Any]], blockers: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """Mark the questions the page is actually waiting on, and add the rest.

    The form agent's own `required` flag is its opinion. This replaces it with
    the page's verdict, so one blocker cannot be talked away and nothing the
    page is waiting on goes unlisted.
    """
    blocking_selectors = {
        item.get("selector", "") for item in blockers if item.get("selector")
    }
    merged: list[dict[str, Any]] = []
    for question in open_questions:
        selector = question.get("selector") or ""
        if question.get("kind") == "preparation":
            merged.append(question)
            continue
        merged.append({**question, "required": selector in blocking_selectors})

    listed = {question.get("selector") or "" for question in merged}
    for item in blockers:
        selector = item.get("selector", "")
        if selector and selector in listed:
            continue
        merged.append(
            {
                "selector": selector,
                "label": item.get("label", "") or selector,
                "question": (
                    item.get("message")
                    or "The form will not accept this as answered."
                ),
                "required": True,
                "kind": "page_blocker",
                "suggested_answer": "",
                "options": [],
            }
        )
    return merged


def _record(
    application_id: str,
    job: dict[str, Any],
    route: str,
    status: str,
    apply_url: str,
    fills: list[dict[str, Any]],
    open_questions: list[dict[str, Any]],
    artifacts: list[dict[str, str]],
    cover_letter: str,
    plan: dict[str, Any],
    inspection: dict[str, Any] | None,
    summary: str = "",
    skipped: list[dict[str, Any]] | None = None,
    blocked_reason: str = "",
    filled_count: int | None = None,
) -> dict[str, Any]:
    """The record the approval payload carries, and the UI reads.

    Everything the candidate needs to judge one application has to be in
    here: the approval gate reads this payload, not the database.
    """
    return {
        "application_id": application_id,
        "job_id": str(job["id"]),
        "title": job["title"],
        "company": job["company"],
        "apply_url": apply_url,
        "route": route,
        "status": status,
        "fill_plan": fills,
        "filled_count": len(fills) if filled_count is None else filled_count,
        "open_questions": open_questions,
        "skipped": skipped or [],
        "blocked_reason": blocked_reason,
        "artifacts": artifacts,
        "cover_letter": cover_letter,
        "planner_notes": plan.get("application_notes") or [],
        "field_count": len(inspection.get("fields") or []) if inspection else 0,
        "summary": summary,
    }


def _route_for(job: dict[str, Any], apply_url: str) -> str:
    """auto_form | manual_handoff | blocked, decided by rules not judgement."""
    if not apply_url:
        return "manual_handoff"
    try:
        browser.check_allowed(apply_url)
    except browser.ApplyBlocked:
        return "blocked"
    vendor = (job.get("ats_vendor") or "unknown").lower()
    if vendor in AUTO_FORM_VENDORS:
        return "auto_form"
    host = browser.domain_of(apply_url)
    if any(name in host for name in AUTO_FORM_VENDORS):
        return "auto_form"
    # Workday and friends need a per-company account.
    return "manual_handoff"


# --- persistence helpers ----------------------------------------------------


async def _load_jobs(user_id: str, job_ids: list[str]) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT id, title, company, location, remote, description, url,
               apply_url, source, ats_vendor, salary_min, salary_max,
               salary_currency, employment_type
        FROM jobs WHERE user_id = $1 AND id = ANY($2::uuid[])
        """,
        user_id,
        job_ids,
    )
    jobs = []
    for row in rows:
        job = dict(row)
        job["id"] = str(job["id"])
        jobs.append(job)
    return jobs


async def _jobs_from_last_discovery(ctx: RunContext) -> list[str]:
    """Fall back to the most recent approved shortlist."""
    row = await db.fetchrow(
        """
        SELECT r.result
        FROM runs r
        WHERE r.user_id = $1 AND r.pipeline = 'discover' AND r.status = 'done'
        ORDER BY r.finished_at DESC NULLS LAST LIMIT 1
        """,
        ctx.user_id,
    )
    if not row:
        return []
    return [str(item) for item in ((row["result"] or {}).get("selected") or [])]


async def _latest_assessment(user_id: str, job_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        """
        SELECT interview_likelihood, fit_score, verdict, gaps, red_flags,
               reasoning, critic_notes, must_haves
        FROM job_scores
        WHERE user_id = $1 AND job_id = $2
        ORDER BY created_at DESC LIMIT 1
        """,
        user_id,
        job_id,
    )
    if row is None:
        return None
    data = dict(row)
    data["differentiators"] = []
    data["tailoring_advice"] = []
    return data


async def _upsert_application(
    ctx: RunContext,
    job: dict[str, Any],
    *,
    status: str,
    route: str,
    resume_id: str | None = None,
    cover_letter: str = "",
    error: str | None = None,
) -> str:
    return str(
        await db.fetchval(
            """
            INSERT INTO applications
                (user_id, job_id, run_id, resume_id, status, route,
                 cover_letter, error)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT (user_id, job_id) DO UPDATE
            SET run_id = EXCLUDED.run_id,
                resume_id = COALESCE(EXCLUDED.resume_id, applications.resume_id),
                status = EXCLUDED.status,
                route = EXCLUDED.route,
                cover_letter = CASE
                    WHEN EXCLUDED.cover_letter <> '' THEN EXCLUDED.cover_letter
                    ELSE applications.cover_letter END,
                error = EXCLUDED.error,
                updated_at = now()
            RETURNING id
            """,
            ctx.user_id,
            job["id"],
            ctx.run_id,
            resume_id,
            status,
            route,
            cover_letter,
            error,
        )
    )


async def _save_tailored(
    ctx: RunContext,
    resume: ResumeContent,
    job: dict[str, Any],
    tailored: dict[str, Any],
) -> str:
    from .resume import _save_version

    return await _save_version(
        ctx,
        resume,
        label=f"tailored for {job['title']} at {job['company']}",
        make_master=False,
        tailored_for_job_id=str(job["id"]),
        ats={
            "changes_made": tailored.get("changes_made") or [],
            "honesty_check": tailored.get("honesty_check", ""),
        },
    )


async def _render_application_files(
    ctx: RunContext,
    application_id: str,
    resume: ResumeContent,
    cover_letter: str,
) -> list[dict[str, str]]:
    storage = get_storage()
    base = safe_key("applications", ctx.user_id, application_id)
    artifacts: list[dict[str, str]] = []

    try:
        pdf = await resume_io.render_pdf(resume)
        artifacts.append(
            {
                "kind": "resume_pdf",
                "key": await storage.put(f"{base}/resume.pdf", pdf, "application/pdf"),
            }
        )
    except Exception as exc:  # noqa: BLE001
        await ctx.log.warn(f"Could not render the resume PDF: {exc}")

    try:
        docx = resume_io.render_docx(resume)
        artifacts.append(
            {
                "kind": "resume_docx",
                "key": await storage.put(
                    f"{base}/resume.docx",
                    docx,
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document",
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        await ctx.log.warn(f"Could not render the resume DOCX: {exc}")

    if cover_letter.strip():
        artifacts.append(
            {
                "kind": "cover_letter_txt",
                "key": await storage.put(
                    f"{base}/cover-letter.txt",
                    cover_letter.encode("utf-8"),
                    "text/plain",
                ),
            }
        )
        try:
            letter_resume = resume.model_copy(
                update={"summary": cover_letter, "experience": [], "skills": [],
                        "education": [], "projects": [], "certifications": []}
            )
            pdf = await resume_io.render_pdf(letter_resume)
            artifacts.append(
                {
                    "kind": "cover_letter_pdf",
                    "key": await storage.put(
                        f"{base}/cover-letter.pdf", pdf, "application/pdf"
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001
            await ctx.log.warn(f"Could not render the cover letter PDF: {exc}")

    return artifacts


async def _store_screenshot(
    ctx: RunContext, application_id: str, png: bytes | None, label: str
) -> list[dict[str, str]]:
    if not png:
        return []
    key = safe_key("applications", ctx.user_id, application_id, f"{label}.png")
    await get_storage().put(key, png, "image/png")
    return [{"kind": f"screenshot_{label}", "key": key}]


async def _materialise_uploads(item: dict[str, Any]) -> dict[str, str]:
    """Pull the files a file input needs out of storage onto local disk.

    Playwright uploads from a path, so the bytes have to land somewhere. The
    caller deletes them; see `_cleanup`.
    """
    wanted = {
        str(fill.get("selector")): str(fill.get("value") or "")
        for fill in (item.get("fill_plan") or [])
        if (fill.get("kind") or "").lower() == "file"
    }
    if not wanted:
        return {}

    by_kind = {
        artifact["kind"]: artifact["key"]
        for artifact in (item.get("artifacts") or [])
        if isinstance(artifact, dict) and artifact.get("kind")
    }
    storage = get_storage()
    out: dict[str, str] = {}
    directory = tempfile.mkdtemp(prefix="jobpilot-upload-")

    for selector, requested in wanted.items():
        key = by_kind.get(requested)
        if key is None:
            # The agent asked for a document we did not produce; fall back to
            # the resume PDF, which is what almost every form wants.
            key = by_kind.get("resume_pdf") or by_kind.get("resume_docx")
        if key is None:
            continue
        try:
            data = await storage.get(key)
        except Exception:  # noqa: BLE001 - a missing artifact is not fatal
            continue
        filename = key.rsplit("/", 1)[-1] or "resume.pdf"
        path = os.path.join(directory, f"{abs(hash(selector)) % 10_000}-{filename}")
        with open(path, "wb") as handle:
            handle.write(data)
        out[selector] = path
    return out


def _cleanup(uploads: dict[str, str]) -> None:
    directories = set()
    for path in uploads.values():
        try:
            directories.add(os.path.dirname(path))
            os.unlink(path)
        except OSError:
            pass
    for directory in directories:
        try:
            os.rmdir(directory)
        except OSError:
            pass
