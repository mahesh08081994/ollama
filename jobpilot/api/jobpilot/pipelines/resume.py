"""Pipeline 2 — build and improve the resume.

  1. Parse the uploaded resume into structure (once per upload).
  2. Mine the chat history for evidence the resume does not show.
  3. Score ATS readiness with rules, then have an agent add judgement.
  4. Propose changes as a reviewable diff.
  5. Stop. The user approves or rejects each change.
  6. Apply only what was approved, as a new version, and re-score.

The master resume is never edited in place. Each approval produces a new
version with the previous one kept, so a bad run is always recoverable.
"""

from __future__ import annotations

import logging
from typing import Any

from .. import db
from ..agents.resume import (
    AtsAuditorAgent,
    HistoryMinerAgent,
    ResumeParserAgent,
    ResumeWriterAgent,
)
from ..models import ResumeContent
from ..services import ats_rules
from ..services.history import build_digest, mark_mined
from ..services.resume_io import parse_document
from ..services.resume_patch import apply_suggestions, diff_preview
from ..services.storage import get_storage
from .base import PipelineError, RunContext, json_safe

log = logging.getLogger(__name__)


async def run(ctx: RunContext) -> dict[str, Any]:
    prefs = await ctx.preferences()

    # --- 1. get a structured resume ---------------------------------------
    await ctx.phase("Reading your resume", 0.05)
    resume_id, resume = await ctx.master_resume()
    signals: dict[str, Any] = {}

    upload_id = ctx.params.get("upload_id")
    if upload_id or resume is None:
        upload = await _latest_upload(ctx.user_id, upload_id)
        if upload is None:
            raise PipelineError(
                "No resume uploaded yet. Upload a PDF or DOCX, then press Start."
            )
        parsed_doc = await _read_upload(upload)
        signals = parsed_doc.signals
        await ctx.log.info(
            f"Read {upload['filename']} "
            f"({signals.get('format')}, {len(parsed_doc.text):,} characters)",
            signals={
                key: signals.get(key)
                for key in ("text_layer", "columns", "has_tables", "has_images")
            },
        )
        if not parsed_doc.text.strip():
            raise PipelineError(
                f"No text could be extracted from {upload['filename']}. If it is "
                "a scan or a screenshot, an ATS cannot read it either — export a "
                "real PDF from the document."
            )
        parsed = await ResumeParserAgent(
            ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
        ).parse(raw_text=parsed_doc.clipped(), signals=signals)
        resume = ResumeContent.model_validate(parsed)
        resume_id = await _save_version(
            ctx,
            resume,
            label=f"parsed from {upload['filename']}",
            source_upload_id=str(upload["id"]),
            make_master=True,
        )
        await ctx.checkpoint(source_signals=json_safe(signals))
    else:
        signals = ctx.state.get("source_signals") or {}
        await ctx.log.info("Using your current master resume")

    await ctx.ensure_not_cancelled()

    # --- 2. mine the history ----------------------------------------------
    await ctx.phase("Looking through your chat history for evidence", 0.25)
    digest = await build_digest(ctx.user_id)
    findings: list[dict[str, Any]] = []
    mining: dict[str, Any] = {}
    if digest.messages_used:
        await ctx.log.info(
            f"Reading {digest.messages_used} message(s) from "
            f"{digest.threads_used} conversation(s) "
            f"(of {digest.total_threads} total)"
            + (" — budget reached, oldest skipped" if digest.truncated else "")
        )
        mining = await HistoryMinerAgent(
            ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
        ).mine(resume=resume, conversation_digest=digest.text)
        # Every finding goes to the writer, including the ones the resume
        # already mentions. `already_on_resume` means the topic appears, not
        # that the line says as much as the evidence does — and the gap
        # between "Helped reduce payment failures by adding retries" and
        # "from 2.1% to 0.4%" is the most valuable edit the writer can make.
        # Filtering those out here silently threw that away.
        findings = list(mining.get("findings") or [])
    else:
        await ctx.log.info(
            "No chat history yet. Upload a claude.ai export, or just talk to "
            "the chat here — both feed this step."
        )

    await ctx.ensure_not_cancelled()

    # --- 3. ATS audit ------------------------------------------------------
    await ctx.phase("Scoring ATS readiness", 0.45)
    job_description = await _target_description(ctx)
    report = ats_rules.audit(
        resume, job_description=job_description, source_signals=signals
    ).to_dict()
    await ctx.log.result(
        f"ATS score {report['score']}/100 ({report['grade']}) — "
        f"{sum(1 for i in report['issues'] if i['severity'] == 'blocker')} blocker(s), "
        f"{sum(1 for i in report['issues'] if i['severity'] == 'warning')} warning(s)",
        issues=[i["code"] for i in report["issues"]][:10],
        keyword_coverage=report.get("keyword_coverage"),
    )

    graph = await ctx.career_graph()
    audit_notes = await AtsAuditorAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    ).review(
        resume=resume,
        ats_report=report,
        job_description=job_description,
        career_graph=graph,
    )
    await ctx.ensure_not_cancelled()

    # --- 4. propose changes ------------------------------------------------
    await ctx.phase("Drafting improvements", 0.65)
    proposal = await ResumeWriterAgent(
        ctx.gateway, ctx.log, user_id=ctx.user_id, run_id=ctx.run_id
    ).propose(
        resume=resume,
        findings=findings,
        ats_report=report,
        target_titles=prefs.titles,
        job_description=job_description,
    )

    suggestions = proposal.get("suggestions") or []
    stored = await _store_suggestions(ctx, resume_id, suggestions)
    preview = diff_preview(resume, stored)
    applicable = [item for item in preview if item["applicable"]]
    unusable = [item for item in preview if not item["applicable"]]
    for item in unusable:
        await ctx.log.warn(
            f"Dropped a suggestion for {item['path']}: {item['problem']}"
        )

    if digest.messages_used:
        await mark_mined(ctx.user_id)

    await ctx.checkpoint(
        ats_report=json_safe(report),
        ats_review=json_safe(audit_notes),
        mining=json_safe(mining),
        base_resume_id=resume_id,
    )

    if not applicable:
        await ctx.log.result(
            "No changes to propose — the resume already holds up against the "
            "checks and your history."
        )
        return {
            "ats": report,
            "ats_review": audit_notes,
            "suggestions": 0,
            "resume_id": resume_id,
        }

    # --- 5. approval gate --------------------------------------------------
    await ctx.phase("Ready for your review", 0.85)
    await ctx.park_for_approval(
        subject_type="resume_changes",
        subject_id=resume_id,
        summary=(
            f"{len(applicable)} proposed change(s) to your resume. "
            f"ATS score is {report['score']}/100 today."
        ),
        payload={
            "base_resume_id": resume_id,
            "summary_of_changes": proposal.get("summary_of_changes", ""),
            "suggestions": json_safe(preview),
            "ats": json_safe(report),
            "ats_review": json_safe(audit_notes),
            "mining_questions": (mining.get("questions_for_candidate") or [])[:8],
            "history": digest.as_dict(),
        },
    )
    raise AssertionError("unreachable: park_for_approval always raises")


async def resume_after_approval(
    ctx: RunContext, approval: dict[str, Any]
) -> dict[str, Any]:
    """Apply only the suggestions the user approved, as a new version."""
    if approval.get("status") == "rejected":
        await db.execute(
            """
            UPDATE resume_suggestions SET status = 'rejected', decided_at = now()
            WHERE run_id = $1 AND status = 'pending'
            """,
            ctx.run_id,
        )
        await ctx.log.result("All changes rejected. Your resume is unchanged.")
        return {"applied": 0, "rejected": True}

    base_resume_id = (approval.get("payload") or {}).get("base_resume_id") or ctx.state.get(
        "base_resume_id"
    )
    selected = [str(item) for item in (approval.get("selected_ids") or [])]

    # An empty selection on an approve means "take them all" — the UI sends
    # explicit ids when the user picks individually.
    rows = await db.fetch(
        """
        SELECT id, path, kind, before_text, after_text, rationale, evidence,
               confidence
        FROM resume_suggestions
        WHERE run_id = $1
          AND ($2::boolean OR id = ANY($3::uuid[]))
        """,
        ctx.run_id,
        not selected,
        selected or [],
    )
    approved = [{**dict(row), "id": str(row["id"])} for row in rows]
    if not approved:
        await ctx.log.warn("Nothing was selected, so nothing changed.")
        return {"applied": 0}

    await db.execute(
        """
        UPDATE resume_suggestions
        SET status = CASE WHEN id = ANY($2::uuid[]) THEN 'approved' ELSE 'rejected' END,
            decided_at = now()
        WHERE run_id = $1 AND status = 'pending'
        """,
        ctx.run_id,
        [item["id"] for item in approved],
    )

    await ctx.phase(f"Applying {len(approved)} approved change(s)", 0.9)
    row = await db.fetchrow("SELECT content FROM resumes WHERE id = $1", base_resume_id)
    if row is None:
        raise PipelineError("the resume this run was based on no longer exists")
    base = ResumeContent.model_validate(row["content"])

    patched, outcome = apply_suggestions(base, approved)
    for suggestion_id, reason in outcome.skipped:
        await ctx.log.warn(f"Skipped {suggestion_id}: {reason}")

    job_description = await _target_description(ctx)
    signals = ctx.state.get("source_signals") or {}
    # Our own renderer is single-column with a real text layer, so the layout
    # penalties from the uploaded file no longer apply to the new version.
    clean_signals = {
        key: value
        for key, value in signals.items()
        if key not in ("has_tables", "columns", "has_images", "has_text_boxes",
                       "header_footer_content", "text_layer")
    }
    report = ats_rules.audit(
        patched, job_description=job_description, source_signals=clean_signals
    ).to_dict()

    new_id = await _save_version(
        ctx,
        patched,
        label=f"{len(outcome.applied)} approved change(s)",
        make_master=True,
        ats=report,
    )
    await db.execute(
        """
        UPDATE resume_suggestions SET status = 'applied'
        WHERE id = ANY($1::uuid[])
        """,
        outcome.applied,
    )

    before = (ctx.state.get("ats_report") or {}).get("score")
    delta = ""
    if isinstance(before, (int, float)):
        delta = f" (was {before})"
    await ctx.log.result(
        f"{len(outcome.applied)} change(s) applied. "
        f"ATS score is now {report['score']}/100{delta}.",
        resume_id=new_id,
    )

    artifacts = await _render_artifacts(ctx, new_id, patched)
    return {
        "applied": len(outcome.applied),
        "skipped": outcome.skipped,
        "resume_id": new_id,
        "ats": report,
        "ats_before": before,
        "artifacts": artifacts,
    }


# --- helpers ----------------------------------------------------------------


async def _latest_upload(user_id: str, upload_id: str | None) -> dict[str, Any] | None:
    if upload_id:
        row = await db.fetchrow(
            "SELECT * FROM uploads WHERE id = $1 AND user_id = $2",
            upload_id,
            user_id,
        )
    else:
        row = await db.fetchrow(
            """
            SELECT * FROM uploads
            WHERE user_id = $1 AND kind = 'resume'
            ORDER BY created_at DESC LIMIT 1
            """,
            user_id,
        )
    return dict(row) if row else None


async def _read_upload(upload: dict[str, Any]):
    data = await get_storage().get(upload["storage_key"])
    return parse_document(
        data, upload["filename"], upload.get("content_type") or ""
    )


async def _target_description(ctx: RunContext) -> str:
    """Score against a specific job when the run names one."""
    job_id = ctx.params.get("job_id")
    if not job_id:
        return str(ctx.params.get("job_description") or "")
    row = await db.fetchrow(
        "SELECT description FROM jobs WHERE id = $1 AND user_id = $2",
        job_id,
        ctx.user_id,
    )
    return (row["description"] if row else "") or ""


async def _save_version(
    ctx: RunContext,
    resume: ResumeContent,
    *,
    label: str,
    source_upload_id: str | None = None,
    make_master: bool = False,
    ats: dict[str, Any] | None = None,
    tailored_for_job_id: str | None = None,
) -> str:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            version = int(
                await conn.fetchval(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM resumes WHERE user_id = $1",
                    ctx.user_id,
                )
            )
            if make_master:
                await conn.execute(
                    "UPDATE resumes SET is_master = FALSE WHERE user_id = $1 AND is_master",
                    ctx.user_id,
                )
            new_id = await conn.fetchval(
                """
                INSERT INTO resumes (
                    user_id, version, label, is_master, content,
                    source_upload_id, tailored_for_job_id, ats
                )
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                RETURNING id
                """,
                ctx.user_id,
                version,
                label[:200],
                make_master,
                resume.model_dump(),
                source_upload_id,
                tailored_for_job_id,
                ats or {},
            )
    await ctx.log.info(f"Saved resume v{version}: {label}", resume_id=str(new_id))
    return str(new_id)


async def _store_suggestions(
    ctx: RunContext, base_resume_id: str | None, suggestions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    stored: list[dict[str, Any]] = []
    for suggestion in suggestions:
        new_id = await db.fetchval(
            """
            INSERT INTO resume_suggestions (
                user_id, run_id, base_resume_id, path, kind, before_text,
                after_text, rationale, evidence, confidence
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            RETURNING id
            """,
            ctx.user_id,
            ctx.run_id,
            base_resume_id,
            str(suggestion.get("path") or "")[:500],
            str(suggestion.get("kind") or "rewrite")[:30],
            str(suggestion.get("before_text") or ""),
            str(suggestion.get("after_text") or ""),
            str(suggestion.get("rationale") or ""),
            json_safe(suggestion.get("evidence") or []),
            float(suggestion.get("confidence") or 0),
        )
        stored.append({**suggestion, "id": str(new_id)})
    return stored


async def _render_artifacts(
    ctx: RunContext, resume_id: str, resume: ResumeContent
) -> list[dict[str, str]]:
    """Write the HTML, DOCX and (where Chromium is present) PDF to storage."""
    from ..services import resume_io
    from ..services.storage import safe_key

    storage = get_storage()
    artifacts: list[dict[str, str]] = []
    base = safe_key("resumes", ctx.user_id, resume_id)

    renders: list[tuple[str, str, Any]] = [
        ("html", "text/html", lambda: resume_io.render_html(resume).encode("utf-8")),
        ("txt", "text/plain", lambda: resume_io.render_text(resume).encode("utf-8")),
        ("docx",
         "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         lambda: resume_io.render_docx(resume)),
    ]
    for extension, content_type, build in renders:
        try:
            data = build()
            key = await storage.put(f"{base}/resume.{extension}", data, content_type)
            artifacts.append({"kind": extension, "key": key})
        except Exception as exc:  # noqa: BLE001 - a missing renderer is not fatal
            await ctx.log.warn(f"Could not render {extension}: {exc}")

    try:
        pdf = await resume_io.render_pdf(resume)
        key = await storage.put(f"{base}/resume.pdf", pdf, "application/pdf")
        artifacts.append({"kind": "pdf", "key": key})
    except Exception as exc:  # noqa: BLE001
        await ctx.log.warn(
            "PDF rendering needs Chromium, which lives in the worker image: "
            f"{exc}"
        )

    if artifacts:
        await db.execute(
            "UPDATE resumes SET ats = ats || $2::jsonb WHERE id = $1",
            resume_id,
            {"artifacts": artifacts},
        )
    return artifacts
