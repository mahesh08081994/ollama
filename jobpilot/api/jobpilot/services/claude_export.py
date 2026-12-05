"""Parse a claude.ai data export.

There is no API that reads your claude.ai conversations, and scraping the
site with your session would breach Anthropic's terms and put your account
at risk. The supported route is the export: claude.ai -> Settings ->
Privacy -> Export data gives a zip, and the user uploads it here.

Everything before the export lands this way; everything after it accrues in
the platform's own chat. Together they are the history the resume agents
mine.

The zip is untrusted input: members are read in memory with size caps, never
extracted to disk, and paths are never honoured.
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

log = logging.getLogger(__name__)

# Guard rails against a hostile or malformed archive.
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_MESSAGE_CHARS = 100_000


class ExportError(ValueError):
    """The upload is not a usable claude.ai export."""


@dataclass
class ExportMessage:
    role: str  # "user" | "assistant"
    text: str
    created_at: datetime | None = None
    attachments: list[str] = field(default_factory=list)


@dataclass
class ExportConversation:
    uuid: str
    title: str
    created_at: datetime | None
    messages: list[ExportMessage] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(m.text) for m in self.messages)


@dataclass
class ExportSummary:
    conversations: list[ExportConversation] = field(default_factory=list)
    skipped: int = 0
    source_file: str = ""

    @property
    def message_count(self) -> int:
        return sum(len(c.messages) for c in self.conversations)

    @property
    def char_count(self) -> int:
        return sum(c.char_count for c in self.conversations)


def parse_export(data: bytes) -> ExportSummary:
    """Accept the export zip, or a bare conversations.json."""
    if _looks_like_zip(data):
        payload, name = _read_conversations_from_zip(data)
    else:
        payload, name = _loads(data), "conversations.json"
    conversations = list(_iter_conversations(payload))
    summary = ExportSummary(source_file=name)
    for raw in conversations:
        parsed = _parse_conversation(raw)
        if parsed is None or not parsed.messages:
            summary.skipped += 1
            continue
        summary.conversations.append(parsed)
    if not summary.conversations:
        raise ExportError(
            "No conversations found. Upload the zip from claude.ai -> Settings "
            "-> Privacy -> Export data."
        )
    summary.conversations.sort(
        key=lambda c: c.created_at or datetime.min.replace(tzinfo=timezone.utc)
    )
    return summary


def _looks_like_zip(data: bytes) -> bool:
    return data[:2] == b"PK"


def _read_conversations_from_zip(data: bytes) -> tuple[Any, str]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ExportError("That file is not a readable zip archive.") from exc

    total = 0
    candidates: list[zipfile.ZipInfo] = []
    for info in archive.infolist():
        if info.is_dir():
            continue
        total += info.file_size
        if total > MAX_TOTAL_BYTES:
            raise ExportError("The archive is too large to process safely.")
        # Match on the base name only; the stored path is never trusted.
        base = info.filename.rsplit("/", 1)[-1].lower()
        if base == "conversations.json":
            candidates.append(info)

    if not candidates:
        names = ", ".join(
            sorted({i.filename.rsplit("/", 1)[-1] for i in archive.infolist()})[:8]
        )
        raise ExportError(
            "The archive has no conversations.json. "
            f"It contains: {names or '(nothing)'}"
        )

    info = max(candidates, key=lambda i: i.file_size)
    if info.file_size > MAX_MEMBER_BYTES:
        raise ExportError("conversations.json is too large to process safely.")
    with archive.open(info) as handle:
        raw = handle.read(MAX_MEMBER_BYTES + 1)
    if len(raw) > MAX_MEMBER_BYTES:
        raise ExportError("conversations.json is too large to process safely.")
    return _loads(raw), info.filename


def _loads(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise ExportError(f"conversations.json is not valid JSON: {exc}") from exc


def _iter_conversations(payload: Any) -> Iterator[dict[str, Any]]:
    """Export shapes have varied; accept the ones seen in the wild."""
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                yield item
        return
    if isinstance(payload, dict):
        for key in ("conversations", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        yield item
                return
        # A single conversation object.
        if payload.get("chat_messages") or payload.get("messages"):
            yield payload


def _parse_conversation(raw: dict[str, Any]) -> ExportConversation | None:
    messages_raw = raw.get("chat_messages")
    if not isinstance(messages_raw, list):
        messages_raw = raw.get("messages")
    if not isinstance(messages_raw, list):
        return None

    conversation = ExportConversation(
        uuid=str(raw.get("uuid") or raw.get("id") or ""),
        title=(raw.get("name") or raw.get("title") or "Untitled").strip()[:300],
        created_at=_parse_dt(raw.get("created_at")),
    )
    for entry in messages_raw:
        if not isinstance(entry, dict):
            continue
        message = _parse_message(entry)
        if message is not None:
            conversation.messages.append(message)
    return conversation


def _parse_message(entry: dict[str, Any]) -> ExportMessage | None:
    sender = str(entry.get("sender") or entry.get("role") or "").lower()
    if sender in ("human", "user"):
        role = "user"
    elif sender in ("assistant", "claude", "model"):
        role = "assistant"
    else:
        return None

    text = _message_text(entry)
    attachments: list[str] = []
    for attachment in entry.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        name = attachment.get("file_name") or attachment.get("name") or ""
        if name:
            attachments.append(str(name)[:200])
        # Attached documents often hold the substance of the conversation.
        extracted = attachment.get("extracted_content")
        if isinstance(extracted, str) and extracted.strip():
            text = f"{text}\n\n[attachment {name}]\n{extracted}".strip()
    for file_entry in entry.get("files") or []:
        if isinstance(file_entry, dict):
            name = file_entry.get("file_name") or file_entry.get("name") or ""
            if name:
                attachments.append(str(name)[:200])

    if not text.strip():
        return None
    return ExportMessage(
        role=role,
        text=text[:MAX_MESSAGE_CHARS],
        created_at=_parse_dt(entry.get("created_at")),
        attachments=attachments,
    )


def _message_text(entry: dict[str, Any]) -> str:
    """Newer exports put text in content blocks; older ones in `text`."""
    blocks = entry.get("content")
    if isinstance(blocks, list):
        parts: list[str] = []
        for block in blocks:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in (None, "text") and block.get("text"):
                    parts.append(str(block["text"]))
                elif block.get("type") == "tool_result" and block.get("content"):
                    parts.append(_flatten(block["content"]))
        if parts:
            return "\n\n".join(parts).strip()
    if isinstance(blocks, str) and blocks.strip():
        return blocks.strip()
    text = entry.get("text")
    return str(text).strip() if text else ""


def _flatten(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_flatten(item) for item in value)
    if isinstance(value, dict):
        return str(value.get("text") or "")
    return ""


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# --- relevance filter -------------------------------------------------------
# A full export can hold thousands of conversations, most of them irrelevant
# to a resume. Narrowing in cheap Python before any Claude call is what keeps
# the mining pass inside a usage window.

CAREER_SIGNALS = (
    "resume", "cv", "interview", "job", "role", "promotion", "salary",
    "architecture", "designed", "built", "shipped", "launched", "migrated",
    "deployed", "production", "incident", "postmortem", "post-mortem",
    "refactor", "performance", "latency", "throughput", "scaled", "scaling",
    "team", "led", "mentored", "stakeholder", "roadmap", "project",
    "deadline", "delivered", "customer", "revenue", "cost", "savings",
    "kubernetes", "terraform", "aws", "azure", "gcp", "docker", "ci/cd",
    "pipeline", "database", "api", "microservice", "pytorch", "tensorflow",
    "llm", "rag", "etl", "pipeline", "dashboard", "metric", "sla", "slo",
    "certification", "certified", "course", "learned",
)


def score_relevance(conversation: ExportConversation) -> float:
    """0-1 hint at whether a conversation holds career evidence."""
    blob = (conversation.title + " " + " ".join(m.text for m in conversation.messages)).lower()
    if not blob.strip():
        return 0.0
    hits = sum(1 for signal in CAREER_SIGNALS if signal in blob)
    length_bonus = min(0.25, conversation.char_count / 40_000)
    return min(1.0, hits / 12 + length_bonus)


def select_relevant(
    summary: ExportSummary, *, limit: int = 60, min_score: float = 0.25
) -> list[tuple[ExportConversation, float]]:
    scored = [(c, score_relevance(c)) for c in summary.conversations]
    scored = [pair for pair in scored if pair[1] >= min_score]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]
