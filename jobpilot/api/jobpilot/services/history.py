"""Build a digest of the candidate's chat history for the agents to mine.

History comes from two places and is treated identically once stored:
  * the platform's own Claude-style chat (origin 'jobpilot');
  * an uploaded claude.ai data export (origin 'claude_export').

A full export can run to millions of characters, far past any sensible
prompt. So selection happens in cheap Python: rank threads by career signal,
keep the candidate's own words over the assistant's, and fill a character
budget from the top. The model only ever sees the part worth reading.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .. import db
from .claude_export import CAREER_SIGNALS

log = logging.getLogger(__name__)

DEFAULT_BUDGET_CHARS = 60_000
# The assistant's replies are mostly not evidence about the candidate, but a
# little is useful for context around what they were doing.
ASSISTANT_SHARE = 0.2


@dataclass
class HistoryDigest:
    text: str = ""
    threads_used: int = 0
    messages_used: int = 0
    total_threads: int = 0
    total_messages: int = 0
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "threads_used": self.threads_used,
            "messages_used": self.messages_used,
            "total_threads": self.total_threads,
            "total_messages": self.total_messages,
            "chars": len(self.text),
            "truncated": self.truncated,
        }


def signal_score(text: str) -> int:
    lowered = text.lower()
    return sum(1 for signal in CAREER_SIGNALS if signal in lowered)


async def build_digest(
    user_id: str,
    *,
    budget_chars: int = DEFAULT_BUDGET_CHARS,
    only_unmined: bool = False,
) -> HistoryDigest:
    """Assemble the most career-relevant slice of the user's history."""
    totals = await db.fetchrow(
        """
        SELECT
            (SELECT count(*) FROM chat_threads WHERE user_id = $1) AS threads,
            (SELECT count(*) FROM chat_messages WHERE user_id = $1) AS messages
        """,
        user_id,
    )
    digest = HistoryDigest(
        total_threads=int(totals["threads"] if totals else 0),
        total_messages=int(totals["messages"] if totals else 0),
    )
    if not digest.total_messages:
        return digest

    clause = "AND m.mined_at IS NULL" if only_unmined else ""
    rows = await db.fetch(
        f"""
        SELECT m.id, m.thread_id, m.role, m.content, m.origin, m.created_at,
               t.title
        FROM chat_messages m
        JOIN chat_threads t ON t.id = m.thread_id
        WHERE m.user_id = $1
          AND m.role IN ('user', 'assistant')
          AND length(m.content) > 40
          {clause}
        ORDER BY m.created_at
        """,
        user_id,
    )
    if not rows:
        return digest

    # Group into threads and score each by how much career signal it carries.
    threads: dict[str, dict[str, Any]] = {}
    for row in rows:
        thread_id = str(row["thread_id"])
        thread = threads.setdefault(
            thread_id,
            {"title": row["title"] or "Untitled", "messages": [], "score": 0,
             "origin": row["origin"]},
        )
        thread["messages"].append(dict(row))

    for thread in threads.values():
        own_words = " ".join(
            m["content"] for m in thread["messages"] if m["role"] == "user"
        )
        # Score on the candidate's own words only: the assistant's replies
        # mention every technology under the sun and would swamp the signal.
        thread["score"] = signal_score(thread["title"] + " " + own_words)

    ranked = sorted(
        threads.items(),
        key=lambda item: (item[1]["score"], len(item[1]["messages"])),
        reverse=True,
    )

    assistant_budget = int(budget_chars * ASSISTANT_SHARE)
    used = 0
    used_assistant = 0
    chunks: list[str] = []
    message_ids: list[str] = []

    for thread_id, thread in ranked:
        if used >= budget_chars:
            digest.truncated = True
            break
        if thread["score"] <= 0 and digest.threads_used >= 3:
            # Nothing career-related left; stop rather than pad the prompt.
            break

        lines: list[str] = []
        for message in thread["messages"]:
            content = (message["content"] or "").strip()
            if not content:
                continue
            if message["role"] == "assistant":
                if used_assistant >= assistant_budget:
                    continue
                content = content[:1200]
                used_assistant += len(content)
                speaker = "Assistant"
            else:
                content = content[:6000]
                speaker = "Candidate"
            if used + len(content) > budget_chars:
                digest.truncated = True
                break
            used += len(content)
            lines.append(f"{speaker}: {content}")
            message_ids.append(str(message["id"]))
            digest.messages_used += 1

        if lines:
            origin = thread["origin"]
            chunks.append(
                f'<conversation title="{_escape(thread["title"])}" '
                f'origin="{origin}" signal="{thread["score"]}">\n'
                + "\n\n".join(lines)
                + "\n</conversation>"
            )
            digest.threads_used += 1

    digest.text = "\n\n".join(chunks)
    log.info(
        "history digest: %s threads, %s messages, %s chars (of %s threads)",
        digest.threads_used,
        digest.messages_used,
        len(digest.text),
        digest.total_threads,
    )
    return digest


async def mark_mined(user_id: str, before_message_ids: list[str] | None = None) -> int:
    """Stamp messages as read by the miner, so later runs can skip them."""
    if before_message_ids is not None:
        if not before_message_ids:
            return 0
        result = await db.execute(
            """
            UPDATE chat_messages SET mined_at = now()
            WHERE user_id = $1 AND id = ANY($2::uuid[]) AND mined_at IS NULL
            """,
            user_id,
            before_message_ids,
        )
    else:
        result = await db.execute(
            """
            UPDATE chat_messages SET mined_at = now()
            WHERE user_id = $1 AND mined_at IS NULL
            """,
            user_id,
        )
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0


def _escape(value: str) -> str:
    return (value or "").replace('"', "'").replace("<", "(").replace(">", ")")[:200]


async def import_export(
    user_id: str, summary: Any, *, upload_id: str | None = None
) -> dict[str, int]:
    """Store a parsed claude.ai export as chat threads.

    Idempotent per conversation: re-uploading a newer export adds what is new
    instead of duplicating what is already there.
    """
    threads = 0
    messages = 0
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        for conversation in summary.conversations:
            origin_ref = conversation.uuid or f"title:{conversation.title}"
            thread_id = await conn.fetchval(
                """
                SELECT t.id FROM chat_threads t
                WHERE t.user_id = $1 AND t.context->>'origin_ref' = $2
                LIMIT 1
                """,
                user_id,
                origin_ref,
            )
            if thread_id is None:
                thread_id = await conn.fetchval(
                    """
                    INSERT INTO chat_threads (user_id, title, context, created_at)
                    VALUES ($1, $2, $3, COALESCE($4, now()))
                    RETURNING id
                    """,
                    user_id,
                    conversation.title[:300],
                    {
                        "origin": "claude_export",
                        "origin_ref": origin_ref,
                        "upload_id": upload_id,
                    },
                    conversation.created_at,
                )
                threads += 1

            existing = set(
                await conn.fetch(
                    "SELECT origin_ref FROM chat_messages WHERE thread_id = $1",
                    thread_id,
                )
            )
            existing_refs = {row["origin_ref"] for row in existing}

            for index, message in enumerate(conversation.messages):
                ref = f"{origin_ref}#{index}"
                if ref in existing_refs:
                    continue
                await conn.execute(
                    """
                    INSERT INTO chat_messages
                        (thread_id, user_id, role, content, origin, origin_ref,
                         attachments, created_at)
                    VALUES ($1,$2,$3,$4,'claude_export',$5,$6,
                            COALESCE($7, now()))
                    """,
                    thread_id,
                    user_id,
                    message.role,
                    message.text,
                    ref,
                    [{"name": name} for name in message.attachments],
                    message.created_at,
                )
                messages += 1
    return {"threads_added": threads, "messages_added": messages}
