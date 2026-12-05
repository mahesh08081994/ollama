"""The chat pane.

This is the answer to "fetch my Claude history". There is no API that reads
claude.ai conversations, and automating the site would breach Anthropic's
terms and risk the user's account. So the platform keeps its own
Claude-style chat: everything said here is stored, and the History Miner
reads it the same way it reads an uploaded export. From day one the history
grows inside the platform instead of depending on a download.

It is also how the user talks to the agents — "why did you score that job
62?" is answerable because the chat is given the same context the agents
worked from.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import db
from ..agents.base import HOUSE_RULES
from ..config import effort_for
from ..events import RunLogger
from ..gateway import GatewayError, LLMRequest, Msg, get_gateway
from ..models import ChatRequest
from .deps import UserId, stringify

log = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])

HISTORY_TURNS = 24
MAX_CONTEXT_CHARS = 24_000

CHAT_SYSTEM = """\
You are the candidate's own assistant inside JobPilot, their job-search \
platform. You are talking to them directly.

Two jobs:

1. Be a useful assistant. Answer whatever they ask, at whatever length the \
question deserves. Much of what they say here becomes evidence for their \
resume later, so when they describe work they have done, draw out the \
specifics that matter: what they built, the scale, the numbers, their own \
part in it. Ask a follow-up question when a vague achievement could become a \
concrete one — but conversationally, not as an interview.

2. Explain the platform's own decisions when asked. You are given the \
scores, gaps and reasoning the agents produced. If they ask why a job scored \
what it did, quote the actual reasoning rather than inventing a new rationale. \
If a score looks wrong to you, say so.

Never invent facts about the candidate. If they ask what you know about \
their experience, answer from the profile and resume you were given, and say \
plainly when something is not there.

Write plainly. No bullet-point avalanches for a simple question, no \
"Great question!". They are in the middle of a job search and they want \
answers."""


@router.get("/threads")
async def list_threads(user_id: UserId, limit: int = 60) -> dict[str, Any]:
    rows = await db.fetch(
        """
        SELECT t.id, t.title, t.context, t.created_at, t.updated_at,
               count(m.id) AS message_count,
               max(m.created_at) AS last_message_at
        FROM chat_threads t
        LEFT JOIN chat_messages m ON m.thread_id = t.id
        WHERE t.user_id = $1 AND NOT t.archived
        GROUP BY t.id
        ORDER BY COALESCE(max(m.created_at), t.created_at) DESC
        LIMIT $2
        """,
        user_id,
        max(1, min(200, limit)),
    )
    return {"threads": [stringify(dict(row)) for row in rows]}


@router.post("/threads")
async def create_thread(user_id: UserId, title: str = "New chat") -> dict[str, Any]:
    thread_id = await db.fetchval(
        """
        INSERT INTO chat_threads (user_id, title) VALUES ($1, $2) RETURNING id
        """,
        user_id,
        title[:300],
    )
    return {"thread_id": str(thread_id), "title": title}


@router.get("/threads/{thread_id}/messages")
async def thread_messages(
    thread_id: str, user_id: UserId, limit: int = 200
) -> dict[str, Any]:
    owner = await db.fetchval(
        "SELECT user_id FROM chat_threads WHERE id = $1", thread_id
    )
    if owner is None or str(owner) != user_id:
        raise HTTPException(status_code=404, detail="thread not found")
    rows = await db.fetch(
        """
        SELECT id, role, content, origin, attachments, created_at
        FROM chat_messages WHERE thread_id = $1
        ORDER BY created_at LIMIT $2
        """,
        thread_id,
        max(1, min(1000, limit)),
    )
    return {"messages": [stringify(dict(row)) for row in rows]}


@router.delete("/threads/{thread_id}")
async def archive_thread(thread_id: str, user_id: UserId) -> dict[str, Any]:
    """Archive, not delete: the history is evidence, so it is never dropped."""
    result = await db.execute(
        "UPDATE chat_threads SET archived = TRUE WHERE id = $1 AND user_id = $2",
        thread_id,
        user_id,
    )
    if result.endswith("0"):
        raise HTTPException(status_code=404, detail="thread not found")
    return {"archived": True}


@router.post("/stream")
async def chat_stream(
    body: ChatRequest, user_id: UserId, request: Request
) -> StreamingResponse:
    """Send a message and stream the reply, token by token."""
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="empty message")

    thread_id = body.thread_id
    if thread_id:
        owner = await db.fetchval(
            "SELECT user_id FROM chat_threads WHERE id = $1", thread_id
        )
        if owner is None or str(owner) != user_id:
            raise HTTPException(status_code=404, detail="thread not found")
    else:
        thread_id = str(
            await db.fetchval(
                """
                INSERT INTO chat_threads (user_id, title, context)
                VALUES ($1, $2, $3) RETURNING id
                """,
                user_id,
                _title_from(message),
                body.context or {},
            )
        )

    await db.execute(
        """
        INSERT INTO chat_messages (thread_id, user_id, role, content)
        VALUES ($1,$2,'user',$3)
        """,
        thread_id,
        user_id,
        message,
    )
    await db.execute(
        "UPDATE chat_threads SET updated_at = now() WHERE id = $1", thread_id
    )

    history = await _history(thread_id)
    context = await _context_block(user_id, body.context or {})
    gateway = get_gateway()

    req = LLMRequest(
        agent="chat",
        messages=[*history, Msg(role="user", content=message)],
        system_stable=f"{HOUSE_RULES}\n{CHAT_SYSTEM}",
        system_volatile=context,
        effort=effort_for("chat"),
        thinking_display="omitted",
    )

    async def generate():
        yield f"event: thread\ndata: {json.dumps({'thread_id': thread_id})}\n\n"
        collected: list[str] = []
        try:
            async for chunk in gateway.stream(req, user_id=user_id):
                if await request.is_disconnected():
                    break
                if chunk.type == "text" and chunk.text:
                    collected.append(chunk.text)
                    yield f"event: delta\ndata: {json.dumps({'text': chunk.text})}\n\n"
                elif chunk.type == "done" and chunk.result is not None:
                    # The CLI backend returns the full text at the end; the
                    # API backend has already streamed it.
                    if not collected and chunk.result.text:
                        collected.append(chunk.result.text)
                        yield (
                            "event: delta\ndata: "
                            + json.dumps({"text": chunk.result.text})
                            + "\n\n"
                        )
                    yield (
                        "event: usage\ndata: "
                        + json.dumps(
                            {
                                "tokens_in": chunk.result.tokens_in,
                                "tokens_out": chunk.result.tokens_out,
                                "model": chunk.result.model,
                                "mode": chunk.result.mode,
                            }
                        )
                        + "\n\n"
                    )
        except GatewayError as exc:
            yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
        except Exception as exc:  # noqa: BLE001
            log.exception("chat stream failed")
            yield (
                "event: error\ndata: "
                + json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                + "\n\n"
            )

        reply = "".join(collected).strip()
        if reply:
            try:
                await db.execute(
                    """
                    INSERT INTO chat_messages
                        (thread_id, user_id, role, content)
                    VALUES ($1,$2,'assistant',$3)
                    """,
                    thread_id,
                    user_id,
                    reply,
                )
                await db.execute(
                    "UPDATE chat_threads SET updated_at = now() WHERE id = $1",
                    thread_id,
                )
            except Exception:  # noqa: BLE001
                log.exception("failed to store assistant reply")
        yield f"event: end\ndata: {json.dumps({'thread_id': thread_id})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- context assembly -------------------------------------------------------


async def _history(thread_id: str) -> list[Msg]:
    rows = await db.fetch(
        """
        SELECT role, content FROM chat_messages
        WHERE thread_id = $1 AND role IN ('user','assistant')
        ORDER BY created_at DESC LIMIT $2
        """,
        thread_id,
        HISTORY_TURNS + 1,
    )
    ordered = list(reversed([dict(row) for row in rows]))
    # Drop the message we just stored; it is sent as the live turn.
    if ordered and ordered[-1]["role"] == "user":
        ordered = ordered[:-1]
    return [Msg(role=row["role"], content=row["content"]) for row in ordered]


async def _context_block(user_id: str, context: dict[str, Any]) -> str:
    """Give the chat what the agents knew, so it can explain their decisions."""
    parts: list[str] = []

    profile = await db.fetchrow(
        "SELECT preferences, career_graph FROM profiles WHERE user_id = $1",
        user_id,
    )
    if profile:
        graph = profile["career_graph"] or {}
        if graph:
            skills = graph.get("skills") or []
            parts.append(
                "<candidate_profile>\n"
                f"Headline: {graph.get('headline', '')}\n"
                f"Seniority: {graph.get('seniority', '')} "
                f"({graph.get('total_years_experience', '?')} years)\n"
                f"Domains: {', '.join(graph.get('primary_domains') or [])}\n"
                "Skills: "
                + ", ".join(
                    f"{s.get('name')} ({s.get('proficiency')})" for s in skills[:40]
                )
                + f"\nKnown gaps: {', '.join(graph.get('gaps') or [])}\n"
                "</candidate_profile>"
            )
        preferences = profile["preferences"] or {}
        if preferences:
            parts.append(
                "<search_preferences>\n"
                + "\n".join(
                    f"- {key}: {value}"
                    for key, value in preferences.items()
                    if value not in (None, "", [], False)
                )
                + "\n</search_preferences>"
            )

    master = await db.fetchrow(
        "SELECT content, ats FROM resumes WHERE user_id = $1 AND is_master LIMIT 1",
        user_id,
    )
    if master:
        ats = master["ats"] or {}
        if ats.get("score") is not None:
            parts.append(
                f"<resume_status>ATS score {ats.get('score')}/100 "
                f"({ats.get('grade', '')})</resume_status>"
            )

    # A job in context means they are probably asking about that one.
    job_id = context.get("job_id")
    if job_id:
        row = await db.fetchrow(
            """
            SELECT j.title, j.company, j.location, j.description,
                   s.interview_likelihood, s.fit_score, s.verdict, s.gaps,
                   s.red_flags, s.reasoning, s.critic_notes, s.critic_adjustment
            FROM jobs j
            LEFT JOIN LATERAL (
                SELECT * FROM job_scores WHERE job_id = j.id
                ORDER BY created_at DESC LIMIT 1
            ) s ON TRUE
            WHERE j.id = $1 AND j.user_id = $2
            """,
            job_id,
            user_id,
        )
        if row:
            parts.append(
                "<job_in_context>\n"
                f"{row['title']} at {row['company']} ({row['location']})\n"
                f"Interview likelihood: {row['interview_likelihood']}\n"
                f"Fit: {row['fit_score']}  Verdict: {row['verdict']}\n"
                f"Gaps: {row['gaps']}\n"
                f"Red flags: {row['red_flags']}\n"
                f"Agent reasoning: {row['reasoning']}\n"
                f"Critic note: {row['critic_notes']} "
                f"(adjustment {row['critic_adjustment']})\n\n"
                f"Posting:\n{(row['description'] or '')[:6000]}\n"
                "</job_in_context>"
            )
    else:
        scored = await db.fetch(
            """
            SELECT j.id, j.title, j.company, s.interview_likelihood, s.verdict,
                   s.reasoning, s.gaps
            FROM jobs j
            JOIN LATERAL (
                SELECT * FROM job_scores WHERE job_id = j.id
                ORDER BY created_at DESC LIMIT 1
            ) s ON TRUE
            WHERE j.user_id = $1
            ORDER BY s.interview_likelihood DESC NULLS LAST
            LIMIT 12
            """,
            user_id,
        )
        if scored:
            parts.append(
                "<recent_scores>\n"
                + "\n".join(
                    f"- {row['title']} at {row['company']}: "
                    f"{row['interview_likelihood']}% ({row['verdict']}) — "
                    f"{(row['reasoning'] or '')[:220]}"
                    for row in scored
                )
                + "\n</recent_scores>"
            )

    pending = await db.fetch(
        """
        SELECT subject_type, summary FROM approvals
        WHERE user_id = $1 AND status = 'pending'
        ORDER BY created_at DESC LIMIT 5
        """,
        user_id,
    )
    if pending:
        parts.append(
            "<waiting_on_you>\n"
            + "\n".join(f"- {row['subject_type']}: {row['summary']}" for row in pending)
            + "\n</waiting_on_you>"
        )

    block = "\n\n".join(parts)
    return block[:MAX_CONTEXT_CHARS]


def _title_from(message: str) -> str:
    first = message.strip().splitlines()[0] if message.strip() else "New chat"
    return (first[:70] + "…") if len(first) > 70 else first or "New chat"
