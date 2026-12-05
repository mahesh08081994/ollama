"""Profile, jobs, resumes, suggestions, applications, uploads and files."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response

from .. import db
from ..models import (
    AnswerUpsert,
    Preferences,
    ResumeContent,
    SuggestionDecision,
)
from ..services import resume_io
from ..services.claude_export import ExportError, parse_export
from ..services.history import import_export
from ..services.storage import get_storage, safe_key
from .deps import UserId, stringify

log = logging.getLogger(__name__)
router = APIRouter(tags=["data"])

MAX_UPLOAD_BYTES = 200 * 1024 * 1024

CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "html": "text/html; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "png": "image/png",
}


# --- profile ----------------------------------------------------------------


@router.get("/profile")
async def get_profile(user_id: UserId) -> dict[str, Any]:
    row = await db.fetchrow(
        "SELECT preferences, career_graph, updated_at FROM profiles WHERE user_id = $1",
        user_id,
    )
    if row is None:
        return {"preferences": Preferences().model_dump(), "career_graph": {}}
    return {
        "preferences": {**Preferences().model_dump(), **(row["preferences"] or {})},
        "career_graph": row["career_graph"] or {},
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


@router.put("/profile/preferences")
async def put_preferences(body: Preferences, user_id: UserId) -> dict[str, Any]:
    await db.execute(
        """
        INSERT INTO profiles (user_id, preferences)
        VALUES ($1, $2)
        ON CONFLICT (user_id) DO UPDATE
        SET preferences = EXCLUDED.preferences, updated_at = now()
        """,
        user_id,
        body.model_dump(),
    )
    return {"saved": True, "preferences": body.model_dump()}


@router.get("/answers")
async def list_answers(user_id: UserId) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT question_key, question_text, answer, kind, updated_at
        FROM answer_bank WHERE user_id = $1 ORDER BY question_key
        """,
        user_id,
    )
    return {"answers": [stringify(dict(row)) for row in rows]}


@router.put("/answers")
async def put_answer(body: AnswerUpsert, user_id: UserId) -> dict[str, Any]:
    """Saved answers are what let the form agent stop asking the same things."""
    await db.execute(
        """
        INSERT INTO answer_bank (user_id, question_key, question_text, answer, kind)
        VALUES ($1,$2,$3,$4,$5)
        ON CONFLICT (user_id, question_key) DO UPDATE
        SET question_text = EXCLUDED.question_text,
            answer = EXCLUDED.answer,
            kind = EXCLUDED.kind,
            updated_at = now()
        """,
        user_id,
        body.question_key.strip()[:120],
        body.question_text[:1000],
        body.answer[:4000],
        body.kind[:30],
    )
    return {"saved": True}


@router.delete("/answers/{question_key}")
async def delete_answer(question_key: str, user_id: UserId) -> dict[str, Any]:
    await db.execute(
        "DELETE FROM answer_bank WHERE user_id = $1 AND question_key = $2",
        user_id,
        question_key,
    )
    return {"deleted": True}


# --- jobs -------------------------------------------------------------------


@router.get("/jobs")
async def list_jobs(
    user_id: UserId,
    limit: int = 100,
    min_likelihood: float = 0,
    scored_only: bool = False,
) -> dict[str, Any]:
    """Jobs with their latest score, best first."""
    rows = await db.fetch(
        """
        SELECT j.id, j.title, j.company, j.location, j.remote, j.source,
               j.ats_vendor, j.url, j.apply_url, j.salary_min, j.salary_max,
               j.salary_currency, j.posted_at, j.first_seen_at, j.last_seen_at,
               s.interview_likelihood, s.fit_score, s.verdict, s.gaps,
               s.red_flags, s.reasoning, s.critic_notes, s.critic_adjustment,
               s.apply_recommended, s.assessment,
               s.created_at AS scored_at,
               a.id AS application_id, a.status AS application_status
        FROM jobs j
        LEFT JOIN LATERAL (
            SELECT * FROM job_scores
            WHERE job_id = j.id ORDER BY created_at DESC LIMIT 1
        ) s ON TRUE
        LEFT JOIN applications a ON a.job_id = j.id AND a.user_id = j.user_id
        WHERE j.user_id = $1
          AND (NOT $3::boolean OR s.id IS NOT NULL)
          AND COALESCE(s.interview_likelihood, 0) >= $4
        ORDER BY s.interview_likelihood DESC NULLS LAST, j.last_seen_at DESC
        LIMIT $2
        """,
        user_id,
        max(1, min(500, limit)),
        scored_only,
        min_likelihood,
    )
    return {"jobs": [stringify(dict(row)) for row in rows]}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user_id: UserId) -> dict[str, Any]:
    row = await db.fetchrow(
        "SELECT * FROM jobs WHERE id = $1 AND user_id = $2", job_id, user_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    job = stringify(dict(row))
    scores = await db.fetch(
        """
        SELECT interview_likelihood, fit_score, verdict, must_haves, gaps,
               red_flags, reasoning, critic_notes, critic_adjustment,
               apply_recommended, assessment, created_at
        FROM job_scores WHERE job_id = $1 ORDER BY created_at DESC LIMIT 5
        """,
        job_id,
    )
    job["scores"] = [stringify(dict(row)) for row in scores]
    return job


# --- resumes ----------------------------------------------------------------


@router.get("/resumes")
async def list_resumes(user_id: UserId) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT id, version, label, is_master, tailored_for_job_id,
               ats->'score' AS ats_score, ats->'grade' AS ats_grade,
               created_at
        FROM resumes WHERE user_id = $1 ORDER BY version DESC
        """,
        user_id,
    )
    return {"resumes": [stringify(dict(row)) for row in rows]}


@router.get("/resumes/{resume_id}")
async def get_resume(resume_id: str, user_id: UserId) -> dict[str, Any]:
    row = await db.fetchrow(
        "SELECT * FROM resumes WHERE id = $1 AND user_id = $2", resume_id, user_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="resume not found")
    return stringify(dict(row))


@router.get("/resumes/{resume_id}/render.{extension}")
async def render_resume(
    resume_id: str, extension: str, user_id: UserId
) -> Response:
    """Render on demand, so a version is always downloadable.

    HTML, text and DOCX are pure Python. PDF needs Chromium, which lives in
    the worker image — the stored copy from the run is served instead when
    this replica cannot print.
    """
    row = await db.fetchrow(
        "SELECT content, ats FROM resumes WHERE id = $1 AND user_id = $2",
        resume_id,
        user_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="resume not found")
    resume = ResumeContent.model_validate(row["content"])

    if extension == "html":
        return Response(resume_io.render_html(resume), media_type=CONTENT_TYPES["html"])
    if extension == "txt":
        return Response(resume_io.render_text(resume), media_type=CONTENT_TYPES["txt"])
    if extension == "docx":
        return Response(
            resume_io.render_docx(resume),
            media_type=CONTENT_TYPES["docx"],
            headers={"Content-Disposition": 'attachment; filename="resume.docx"'},
        )
    if extension == "pdf":
        try:
            data = await resume_io.render_pdf(resume)
        except Exception:  # noqa: BLE001 - fall back to the stored render
            stored = [
                artifact
                for artifact in ((row["ats"] or {}).get("artifacts") or [])
                if artifact.get("kind") == "pdf"
            ]
            if not stored:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "PDF rendering needs Chromium, which runs in the worker. "
                        "Download the DOCX, or re-run Build Resume to produce one."
                    ),
                ) from None
            data = await get_storage().get(stored[0]["key"])
        return Response(
            data,
            media_type=CONTENT_TYPES["pdf"],
            headers={"Content-Disposition": 'inline; filename="resume.pdf"'},
        )
    raise HTTPException(status_code=400, detail=f"unsupported format {extension!r}")


@router.post("/resumes/{resume_id}/make-master")
async def make_master(resume_id: str, user_id: UserId) -> dict[str, Any]:
    """Roll back to an earlier version, or promote a tailored one."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            exists = await conn.fetchval(
                "SELECT 1 FROM resumes WHERE id = $1 AND user_id = $2",
                resume_id,
                user_id,
            )
            if not exists:
                raise HTTPException(status_code=404, detail="resume not found")
            await conn.execute(
                "UPDATE resumes SET is_master = FALSE WHERE user_id = $1 AND is_master",
                user_id,
            )
            await conn.execute(
                "UPDATE resumes SET is_master = TRUE WHERE id = $1", resume_id
            )
    return {"master": resume_id}


# --- suggestions ------------------------------------------------------------


@router.get("/suggestions")
async def list_suggestions(
    user_id: UserId, run_id: str | None = None, status_filter: str = "pending"
) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT id, run_id, base_resume_id, path, kind, before_text, after_text,
               rationale, evidence, confidence, status, created_at, decided_at
        FROM resume_suggestions
        WHERE user_id = $1
          AND ($2::uuid IS NULL OR run_id = $2)
          AND ($3 = 'all' OR status = $3)
        ORDER BY created_at
        """,
        user_id,
        run_id,
        status_filter,
    )
    return {"suggestions": [stringify(dict(row)) for row in rows]}


@router.post("/suggestions/decide")
async def decide_suggestions(
    body: SuggestionDecision, user_id: UserId
) -> dict[str, Any]:
    """Approve or reject individual changes.

    This records the decision only. Approved changes reach the resume when
    the run's approval gate is decided, which is the single place that writes
    a new version.
    """
    if not body.ids:
        raise HTTPException(status_code=400, detail="no suggestion ids given")
    result = await db.execute(
        """
        UPDATE resume_suggestions
        SET status = $3, decided_at = now()
        WHERE user_id = $1 AND id = ANY($2::uuid[]) AND status = 'pending'
        """,
        user_id,
        body.ids,
        body.decision,
    )
    try:
        changed = int(result.split()[-1])
    except (ValueError, IndexError):
        changed = 0
    return {"updated": changed, "decision": body.decision}


# --- applications -----------------------------------------------------------


@router.get("/applications")
async def list_applications(user_id: UserId, limit: int = 100) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT a.id, a.job_id, a.run_id, a.resume_id, a.status, a.route,
               a.submitted_at, a.confirmation, a.error, a.open_questions,
               a.artifacts, a.created_at, a.updated_at,
               j.title, j.company, j.location, j.url, j.apply_url
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        WHERE a.user_id = $1
        ORDER BY a.updated_at DESC LIMIT $2
        """,
        user_id,
        max(1, min(500, limit)),
    )
    return {"applications": [stringify(dict(row)) for row in rows]}


@router.get("/applications/{application_id}")
async def get_application(application_id: str, user_id: UserId) -> dict[str, Any]:
    row = await db.fetchrow(
        """
        SELECT a.*, j.title, j.company, j.location, j.url, j.apply_url,
               j.description
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        WHERE a.id = $1 AND a.user_id = $2
        """,
        application_id,
        user_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="application not found")
    return stringify(dict(row))


# --- files ------------------------------------------------------------------


@router.get("/files")
async def get_file(key: str, user_id: UserId) -> Response:
    """Serve a stored artifact.

    The key must sit under a prefix this user owns; anything else is a 403
    regardless of whether the object exists.
    """
    normalised = safe_key(key)
    allowed_prefixes = (
        safe_key("resumes", user_id),
        safe_key("applications", user_id),
        safe_key("uploads", user_id),
    )
    if not any(normalised.startswith(prefix) for prefix in allowed_prefixes):
        raise HTTPException(status_code=403, detail="not your file")

    try:
        data = await get_storage().get(normalised)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="file not found") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=404, detail=f"file not readable: {exc}") from exc

    extension = normalised.rsplit(".", 1)[-1].lower()
    filename = normalised.rsplit("/", 1)[-1]
    return Response(
        data,
        media_type=CONTENT_TYPES.get(extension, "application/octet-stream"),
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


# --- uploads ----------------------------------------------------------------


@router.post("/uploads/resume")
async def upload_resume(user_id: UserId, file: UploadFile = File(...)) -> dict[str, Any]:
    data = await _read_upload(file)
    # Parse before storing, so a file we cannot read is rejected now with a
    # useful message rather than failing inside a run later.
    try:
        parsed = resume_io.parse_document(data, file.filename or "resume", file.content_type or "")
    except resume_io.UnsupportedDocument as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not parsed.text.strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "No text could be extracted. If this is a scan or a screenshot, "
                "an applicant tracking system cannot read it either — export a "
                "real PDF from the original document."
            ),
        )

    upload_id = await _store_upload(
        user_id, "resume", file, data, meta={"signals": parsed.signals,
                                            "chars": len(parsed.text)}
    )
    return {
        "upload_id": upload_id,
        "filename": file.filename,
        "characters": len(parsed.text),
        "signals": parsed.signals,
        "next": "Press Start on Build Resume to parse and improve it.",
    }


@router.post("/uploads/claude-export")
async def upload_claude_export(
    user_id: UserId, file: UploadFile = File(...)
) -> dict[str, Any]:
    """Import a claude.ai data export (Settings -> Privacy -> Export data)."""
    data = await _read_upload(file)
    try:
        summary = parse_export(data)
    except ExportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    upload_id = await _store_upload(
        user_id,
        "claude_export",
        file,
        data,
        meta={
            "conversations": len(summary.conversations),
            "messages": summary.message_count,
            "characters": summary.char_count,
        },
    )
    imported = await import_export(user_id, summary, upload_id=upload_id)
    return {
        "upload_id": upload_id,
        "conversations_found": len(summary.conversations),
        "messages_found": summary.message_count,
        **imported,
        "next": "Press Start on Build Resume and the miner will read these.",
    }


@router.get("/uploads")
async def list_uploads(user_id: UserId) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT id, kind, filename, content_type, size_bytes, meta, created_at
        FROM uploads WHERE user_id = $1 ORDER BY created_at DESC LIMIT 50
        """,
        user_id,
    )
    return {"uploads": [stringify(dict(row)) for row in rows]}


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty.")
    return data


async def _store_upload(
    user_id: str,
    kind: str,
    file: UploadFile,
    data: bytes,
    meta: dict[str, Any] | None = None,
) -> str:
    key = safe_key("uploads", user_id, kind, file.filename or "upload.bin")
    await get_storage().put(key, data, file.content_type or "")
    return str(
        await db.fetchval(
            """
            INSERT INTO uploads
                (user_id, kind, filename, content_type, size_bytes, storage_key, meta)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            RETURNING id
            """,
            user_id,
            kind,
            (file.filename or "upload.bin")[:300],
            (file.content_type or "")[:150],
            len(data),
            key,
            meta or {},
        )
    )
