"""Apply approved suggestions to a resume.

Two invariants live here, because this is the only door into the master
resume:

  1. A suggestion with no evidence is never applied. The prompts ask agents
     for provenance; this refuses the write when they do not supply it, so a
     fabricated line cannot reach the document even if an agent misbehaves.
  2. Nothing is applied unless the user approved that specific suggestion.
     The caller passes only approved rows, and each one is reported back as
     applied or skipped with a reason — a silent partial write would be worse
     than a visible failure.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..models import ResumeContent

log = logging.getLogger(__name__)

# Scalar text fields that may be rewritten wholesale.
SCALAR_FIELDS = {"summary", "headline"}

# List fields holding plain strings, addressable by index or appendable.
STRING_LISTS = {
    ("contact", "links"),
    ("experience", "bullets"),
    ("experience", "tech"),
    ("projects", "bullets"),
    ("projects", "tech"),
    ("skills", "items"),
}

# Top-level lists of objects, appendable with a JSON payload.
OBJECT_LISTS = {"experience", "education", "skills", "projects", "certifications"}

_SEGMENT_RE = re.compile(r"^[A-Za-z_]+$")


class PatchError(ValueError):
    """The suggestion cannot be applied as written."""


@dataclass
class PatchOutcome:
    applied: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)

    def skip(self, suggestion_id: str, reason: str) -> None:
        self.skipped.append((suggestion_id, reason))


def apply_suggestions(
    resume: ResumeContent,
    suggestions: list[dict[str, Any]],
    *,
    require_evidence: bool = True,
) -> tuple[ResumeContent, PatchOutcome]:
    """Return a new resume with the suggestions applied.

    Applied in an order that keeps indices valid: removals last, and within
    removals, highest index first.
    """
    data = resume.model_dump()
    outcome = PatchOutcome()

    ordered = sorted(suggestions, key=_apply_order)
    for suggestion in ordered:
        suggestion_id = str(suggestion.get("id") or suggestion.get("path") or "?")
        if require_evidence and not _has_evidence(suggestion):
            outcome.skip(
                suggestion_id,
                "no evidence supplied; refusing to write an unsourced claim",
            )
            continue
        try:
            _apply_one(data, suggestion)
        except PatchError as exc:
            outcome.skip(suggestion_id, str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 - never lose the whole batch
            log.exception("unexpected failure applying suggestion %s", suggestion_id)
            outcome.skip(suggestion_id, f"{type(exc).__name__}: {exc}")
            continue
        outcome.applied.append(suggestion_id)

    try:
        patched = ResumeContent.model_validate(data)
    except Exception as exc:  # noqa: BLE001
        raise PatchError(f"patched resume is no longer valid: {exc}") from exc
    return patched, outcome


def _apply_order(suggestion: dict[str, Any]) -> tuple[int, int]:
    """Removals go last, deepest index first, so earlier edits stay addressable."""
    kind = (suggestion.get("kind") or "").lower()
    path = suggestion.get("path") or ""
    trailing = path.rstrip("/").split("/")[-1]
    index = int(trailing) if trailing.isdigit() else -1
    if kind == "remove":
        return (1, -index)
    return (0, 0)


def _has_evidence(suggestion: dict[str, Any]) -> bool:
    evidence = suggestion.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except json.JSONDecodeError:
            return bool(evidence.strip())
    if not isinstance(evidence, list) or not evidence:
        return False
    return any(
        isinstance(item, dict) and item.get("source") and item.get("reference")
        for item in evidence
    )


def _apply_one(data: dict[str, Any], suggestion: dict[str, Any]) -> None:
    path = (suggestion.get("path") or "").strip().strip("/")
    kind = (suggestion.get("kind") or "rewrite").lower()
    after = suggestion.get("after_text") or ""
    before = suggestion.get("before_text") or ""

    if not path:
        raise PatchError("empty path")
    segments = path.split("/")

    # Scalar: summary, headline
    if len(segments) == 1 and segments[0] in SCALAR_FIELDS:
        field_name = segments[0]
        if kind == "remove":
            data[field_name] = ""
            return
        if not after.strip():
            raise PatchError(f"{field_name} rewrite has no replacement text")
        _warn_on_stale_before(data.get(field_name, ""), before, field_name)
        data[field_name] = after.strip()
        return

    # Append to a top-level object list: "projects/-", "certifications/-"
    if len(segments) == 2 and segments[0] in OBJECT_LISTS and segments[1] == "-":
        if kind != "add":
            raise PatchError(f"path {path!r} only supports 'add'")
        payload = _parse_object(after, segments[0])
        data.setdefault(segments[0], []).append(payload)
        return

    # contact/<field>
    if len(segments) == 2 and segments[0] == "contact" and segments[1] != "links":
        if segments[1] not in data.get("contact", {}):
            raise PatchError(f"unknown contact field {segments[1]!r}")
        data["contact"][segments[1]] = "" if kind == "remove" else after.strip()
        return

    # Whole-list replace: "experience/0/tech", "skills/1/items".
    # The writer reaches for this naturally — replacing a tech list wholesale
    # is one edit, not four — and rejecting it threw away good suggestions.
    if len(segments) == 3 and segments[2] != "-":
        container, raw_index, leaf = segments
        if (container, leaf) in STRING_LISTS and raw_index.isdigit():
            items = _string_list(data, container, int(raw_index), leaf)
            if kind == "remove":
                items.clear()
                return
            replacement = _string_items(after)
            if not replacement:
                raise PatchError(f"{path} rewrite has no replacement items")
            _warn_on_stale_before(", ".join(items), before, path)
            items[:] = replacement
            return

    container, index, leaf, leaf_index = _resolve(segments)

    # String-list operations: experience/0/bullets/2, experience/0/bullets/-
    if (container, leaf) in STRING_LISTS:
        items = _string_list(data, container, index, leaf)
        if leaf_index == "-":
            if kind != "add":
                raise PatchError("appending requires kind='add'")
            if not after.strip():
                raise PatchError("nothing to append")
            items.append(after.strip())
            return
        position = int(leaf_index)
        if position < 0 or position >= len(items):
            raise PatchError(
                f"{container}/{index}/{leaf} has {len(items)} item(s); "
                f"index {position} is out of range"
            )
        if kind == "remove":
            items.pop(position)
            return
        if not after.strip():
            raise PatchError("rewrite has no replacement text")
        _warn_on_stale_before(items[position], before, path)
        items[position] = after.strip()
        return

    raise PatchError(f"unsupported path {path!r}")


def _string_items(after: str) -> list[str]:
    """Parse a whole-list replacement: a JSON array, or a comma-separated line."""
    text = after.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PatchError(f"list replacement is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list):
            raise PatchError("list replacement must be a JSON array")
        return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def _resolve(segments: list[str]) -> tuple[str, int, str, str]:
    """Split "experience/0/bullets/2" into ("experience", 0, "bullets", "2")."""
    if len(segments) != 4:
        raise PatchError(
            "expected a path like 'experience/0/bullets/2' or "
            "'experience/0/bullets/-'"
        )
    container, raw_index, leaf, leaf_index = segments
    if not _SEGMENT_RE.match(container) or not _SEGMENT_RE.match(leaf):
        raise PatchError("path segments must be field names")
    if not raw_index.isdigit():
        raise PatchError(f"{container} index must be a number, got {raw_index!r}")
    if leaf_index != "-" and not leaf_index.isdigit():
        raise PatchError(f"item index must be a number or '-', got {leaf_index!r}")
    return container, int(raw_index), leaf, leaf_index


def _string_list(
    data: dict[str, Any], container: str, index: int, leaf: str
) -> list[str]:
    if container == "contact":
        return data["contact"].setdefault(leaf, [])
    entries = data.get(container)
    if not isinstance(entries, list):
        raise PatchError(f"resume has no {container} section")
    if index >= len(entries):
        raise PatchError(
            f"{container} has {len(entries)} entr(ies); index {index} is out of range"
        )
    entry = entries[index]
    value = entry.setdefault(leaf, [])
    if not isinstance(value, list):
        raise PatchError(f"{container}/{index}/{leaf} is not a list")
    return value


def _parse_object(after: str, container: str) -> dict[str, Any]:
    """An object-list addition must carry structure, not a sentence."""
    text = after.strip()
    if not text:
        raise PatchError("nothing to add")
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PatchError(f"addition is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise PatchError("addition must be a JSON object")
        return payload
    # Accept a bare string for the shapes where one field is obviously the name.
    if container == "certifications":
        return {"name": text, "issuer": "", "year": ""}
    if container == "projects":
        return {"name": text, "description": "", "bullets": [], "tech": [], "url": ""}
    if container == "skills":
        return {"group": "", "items": [part.strip() for part in text.split(",") if part.strip()]}
    raise PatchError(
        f"adding to {container} needs a JSON object, not free text"
    )


def _warn_on_stale_before(current: str, before: str, where: str) -> None:
    """A mismatched `before_text` means the resume moved under the suggestion.

    Not fatal — the user approved the *new* text — but worth a log line,
    because it usually means two runs produced overlapping suggestions.
    """
    if before.strip() and current.strip() and before.strip() != current.strip():
        log.warning(
            "suggestion at %s expected %r but found %r; applying anyway",
            where,
            before.strip()[:80],
            current.strip()[:80],
        )


def diff_preview(
    resume: ResumeContent, suggestions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Dry run, so the UI can show what each change would do before approval."""
    preview: list[dict[str, Any]] = []
    for suggestion in suggestions:
        entry = {
            "id": suggestion.get("id"),
            "path": suggestion.get("path"),
            "kind": suggestion.get("kind"),
            "before_text": suggestion.get("before_text", ""),
            "after_text": suggestion.get("after_text", ""),
            "rationale": suggestion.get("rationale", ""),
            "confidence": suggestion.get("confidence", 0),
            "evidence": suggestion.get("evidence", []),
            "applicable": True,
            "problem": "",
        }
        if not _has_evidence(suggestion):
            entry["applicable"] = False
            entry["problem"] = "no evidence supplied"
        else:
            probe = resume.model_dump()
            try:
                _apply_one(probe, suggestion)
            except PatchError as exc:
                entry["applicable"] = False
                entry["problem"] = str(exc)
        preview.append(entry)
    return preview
