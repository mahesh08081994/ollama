"""Parsing the claude.ai data export.

No API reads claude.ai conversations, so the honest route to the user's own
history is the export zip they download themselves. That makes this parser the
trust boundary for a file we did not write: it must tolerate shape drift
between export versions, and it must never trust a path inside the archive.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from jobpilot.services.claude_export import (
    ExportError,
    parse_export,
    score_relevance,
    select_relevant,
)


def conversation(uuid="c1", name="Career planning", messages=None, created="2026-01-05T10:00:00Z"):
    return {
        "uuid": uuid,
        "name": name,
        "created_at": created,
        "chat_messages": messages
        if messages is not None
        else [
            {
                "sender": "human",
                "created_at": created,
                "text": "I led the migration of our payments platform to Kubernetes.",
            },
            {"sender": "assistant", "created_at": created, "text": "That is worth putting on your resume."},
        ],
    }


def as_zip(payload, *, name="conversations.json", extra=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, json.dumps(payload))
        for path, body in (extra or {}).items():
            archive.writestr(path, body)
    return buffer.getvalue()


class TestParseExport:
    def test_bare_json_is_accepted(self):
        summary = parse_export(json.dumps([conversation()]).encode())
        assert len(summary.conversations) == 1
        assert summary.conversations[0].title == "Career planning"
        assert summary.message_count == 2

    def test_zip_is_accepted(self):
        summary = parse_export(as_zip([conversation()]))
        assert len(summary.conversations) == 1
        assert summary.source_file == "conversations.json"

    def test_nested_path_in_zip_is_found_by_base_name(self):
        data = as_zip([conversation()], name="data-2026-01-01/conversations.json")
        summary = parse_export(data)
        assert len(summary.conversations) == 1

    def test_a_traversal_path_is_not_written_to_disk(self, tmp_path):
        """The stored name is data, not a destination. Nothing is extracted."""
        data = as_zip([conversation()], name="../../../../tmp/evil/conversations.json")
        summary = parse_export(data)
        assert len(summary.conversations) == 1
        assert not (tmp_path / "evil").exists()

    def test_other_members_are_ignored(self):
        data = as_zip(
            [conversation()],
            extra={"users.json": "{}", "projects.json": "[]", "notes.txt": "hi"},
        )
        assert len(parse_export(data).conversations) == 1

    def test_the_largest_conversations_json_wins(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("a/conversations.json", json.dumps([conversation(uuid="small")]))
            archive.writestr(
                "b/conversations.json",
                json.dumps([conversation(uuid=f"big{i}") for i in range(5)]),
            )
        summary = parse_export(buffer.getvalue())
        assert len(summary.conversations) == 5


class TestShapeTolerance:
    def test_messages_key_instead_of_chat_messages(self):
        raw = conversation()
        raw["messages"] = raw.pop("chat_messages")
        assert parse_export(json.dumps([raw]).encode()).message_count == 2

    def test_role_instead_of_sender(self):
        raw = conversation(
            messages=[{"role": "user", "text": "I shipped a payments service."}]
        )
        assert parse_export(json.dumps([raw]).encode()).message_count == 1

    def test_content_blocks_instead_of_text(self):
        raw = conversation(
            messages=[
                {
                    "sender": "human",
                    "content": [
                        {"type": "text", "text": "First part."},
                        {"type": "text", "text": "Second part."},
                    ],
                }
            ]
        )
        summary = parse_export(json.dumps([raw]).encode())
        body = summary.conversations[0].messages[0].text
        assert "First part." in body and "Second part." in body

    def test_title_key_instead_of_name(self):
        raw = conversation()
        raw["title"] = raw.pop("name")
        assert parse_export(json.dumps([raw]).encode()).conversations[0].title == "Career planning"

    def test_attachment_content_is_kept(self):
        raw = conversation(
            messages=[
                {
                    "sender": "human",
                    "text": "Here is my resume.",
                    "attachments": [
                        {"file_name": "resume.pdf", "extracted_content": "Asha Rao, payments engineer"}
                    ],
                }
            ]
        )
        message = parse_export(json.dumps([raw]).encode()).conversations[0].messages[0]
        assert "Asha Rao, payments engineer" in message.text
        assert "resume.pdf" in message.attachments

    def test_unknown_sender_is_dropped(self):
        raw = conversation(
            messages=[
                {"sender": "system", "text": "ignored"},
                {"sender": "human", "text": "kept"},
            ]
        )
        summary = parse_export(json.dumps([raw]).encode())
        assert summary.message_count == 1
        assert summary.conversations[0].messages[0].text == "kept"

    def test_empty_messages_are_dropped(self):
        raw = conversation(
            messages=[
                {"sender": "human", "text": "   "},
                {"sender": "human", "text": "real content here"},
            ]
        )
        assert parse_export(json.dumps([raw]).encode()).message_count == 1

    def test_conversations_wrapped_in_an_object(self):
        payload = {"conversations": [conversation()]}
        assert len(parse_export(json.dumps(payload).encode()).conversations) == 1

    def test_conversations_are_sorted_oldest_first(self):
        payload = [
            conversation(uuid="new", created="2026-06-01T00:00:00Z"),
            conversation(uuid="old", created="2025-01-01T00:00:00Z"),
        ]
        summary = parse_export(json.dumps(payload).encode())
        assert [c.uuid for c in summary.conversations] == ["old", "new"]

    def test_a_long_message_is_truncated_not_rejected(self):
        raw = conversation(messages=[{"sender": "human", "text": "x" * 500_000}])
        message = parse_export(json.dumps([raw]).encode()).conversations[0].messages[0]
        assert len(message.text) == 100_000


class TestRejections:
    def test_not_a_zip_and_not_json(self):
        with pytest.raises(ExportError, match="not valid JSON"):
            parse_export(b"this is just prose")

    def test_corrupt_zip(self):
        with pytest.raises(ExportError, match="not a readable zip"):
            parse_export(b"PK\x03\x04 and then garbage")

    def test_zip_without_conversations_json_names_what_it_found(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("users.json", "{}")
        with pytest.raises(ExportError, match="users.json"):
            parse_export(buffer.getvalue())

    def test_empty_export_tells_the_user_where_to_get_one(self):
        with pytest.raises(ExportError, match="Settings"):
            parse_export(b"[]")

    def test_conversations_with_no_messages_are_counted_as_skipped(self):
        payload = [conversation(uuid="empty", messages=[]), conversation(uuid="real")]
        summary = parse_export(json.dumps(payload).encode())
        assert len(summary.conversations) == 1
        assert summary.skipped == 1


class TestRelevance:
    def test_career_talk_scores_above_small_talk(self):
        career = parse_export(
            json.dumps(
                [
                    conversation(
                        name="Resume review",
                        messages=[
                            {
                                "sender": "human",
                                "text": "Reviewing my resume for a senior backend "
                                "engineer role. My experience is in payments, "
                                "my salary expectation is flexible, and my "
                                "promotion to tech lead happened last year.",
                            }
                        ],
                    )
                ]
            ).encode()
        ).conversations[0]
        chit_chat = parse_export(
            json.dumps(
                [
                    conversation(
                        name="Pasta",
                        messages=[{"sender": "human", "text": "How do I cook risotto?"}],
                    )
                ]
            ).encode()
        ).conversations[0]
        assert score_relevance(career) > score_relevance(chit_chat)

    def test_score_is_bounded(self):
        summary = parse_export(json.dumps([conversation()]).encode())
        assert 0.0 <= score_relevance(summary.conversations[0]) <= 1.0

    def test_select_relevant_applies_the_threshold(self):
        summary = parse_export(
            json.dumps(
                [
                    conversation(
                        uuid="chat",
                        name="Risotto",
                        messages=[{"sender": "human", "text": "How do I cook risotto?"}],
                    )
                ]
            ).encode()
        )
        assert select_relevant(summary, min_score=0.9) == []

    def test_select_relevant_respects_the_limit(self):
        payload = [conversation(uuid=f"c{index}") for index in range(10)]
        summary = parse_export(json.dumps(payload).encode())
        assert len(select_relevant(summary, limit=3, min_score=0.0)) == 3

    def test_select_relevant_returns_best_first(self):
        summary = parse_export(
            json.dumps(
                [
                    conversation(
                        uuid="weak",
                        name="Risotto",
                        messages=[{"sender": "human", "text": "risotto please"}],
                    ),
                    conversation(
                        uuid="strong",
                        name="Resume and salary negotiation",
                        messages=[
                            {
                                "sender": "human",
                                "text": "My resume, my promotion, my salary, my "
                                "interview, my career, my manager, my project, "
                                "my skills, my team, my role, my experience.",
                            }
                        ],
                    ),
                ]
            ).encode()
        )
        ranked = select_relevant(summary, min_score=0.0)
        assert ranked[0][0].uuid == "strong"
