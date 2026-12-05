"""Apply agents: Application Planner and Form Agent.

The Planner assembles the package for one job — which resume version, the
cover letter, and draft answers to the screening questions this employer
tends to ask.

The Form Agent is handed a description of the real form (from
services/browser.py, which did the DOM work) and decides what goes in each
field. It does not touch the browser, and it is told to refuse rather than
guess: anything it cannot answer from the candidate's own material becomes an
open question for the user instead of an invented value.
"""

from __future__ import annotations

from typing import Any

from .base import (
    Agent,
    BOOL,
    NUM,
    STR,
    STR_ARR,
    arr,
    enum,
    obj,
)

# --- Planner ----------------------------------------------------------------

ANSWER_ITEM = obj(
    {
        "question_key": {
            "type": "string",
            "description": "Stable snake_case key, e.g. 'notice_period', "
            "'work_authorisation', 'salary_expectation'.",
        },
        "question_text": STR,
        "answer": STR,
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "needs_user_input": BOOL,
        "why": {
            "type": "string",
            "description": "If needs_user_input, what exactly you need from them.",
        },
    },
    ["question_key", "question_text", "answer", "confidence", "needs_user_input", "why"],
)

PLAN_SCHEMA = obj(
    {
        "likely_questions": arr(ANSWER_ITEM, max_items=20),
        "application_notes": {
            "type": "array",
            "items": STR,
            "description": "Things the candidate should know before this one "
            "goes out.",
        },
        "readiness": enum("ready", "needs_input", "do_not_apply"),
        "readiness_reason": STR,
    },
    ["likely_questions", "application_notes", "readiness", "readiness_reason"],
)


class ApplicationPlannerAgent(Agent):
    name = "planner"
    system = """\
You prepare one job application before any form is opened.

Work out which screening questions this employer will ask, and draft the \
answers from the candidate's stored answers, their profile and their resume. \
Common ones: notice period, work authorisation and visa status, salary \
expectation, willingness to relocate, start date, how they heard about the \
role, why this company.

Rules for drafting:
- An answer must come from the candidate's material. If their stored answers \
and profile do not settle it, set `needs_user_input` true and say exactly \
what you need. Never guess at work authorisation, salary or notice period — \
these are the answers that cost someone an offer when wrong.
- "Why this company" should name something real about the company from the \
posting. If the posting gives you nothing to work with, say so and ask.
- Keep answers to the length a form expects: a sentence or two, not an essay.

Set `readiness`:
- "ready": everything needed is in hand.
- "needs_input": a required answer is missing. List it.
- "do_not_apply": something in the posting rules the candidate out outright \
(a hard visa requirement they fail, a location they cannot work in). Say \
which."""

    async def plan(
        self,
        *,
        job: dict[str, Any],
        career_graph: dict[str, Any],
        preferences: dict[str, Any],
        answer_bank: list[dict[str, Any]],
        assessment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        context_parts = [
            "<candidate_preferences>\n" + _kv(preferences) + "\n</candidate_preferences>",
            "<stored_answers>\n"
            + (
                "\n".join(
                    f"- {row.get('question_key')}: {row.get('answer')}"
                    for row in answer_bank
                )
                or "(none saved yet)"
            )
            + "\n</stored_answers>",
            "<candidate_profile>\n"
            f"Headline: {career_graph.get('headline', '')}\n"
            f"Seniority: {career_graph.get('seniority', '')}\n"
            f"Years: {career_graph.get('total_years_experience', '')}\n"
            "</candidate_profile>",
        ]
        prompt = (
            "Prepare this application.\n\n"
            f"<job>\nTitle: {job.get('title')}\nCompany: {job.get('company')}\n"
            f"Location: {job.get('location')}\n"
            f"Apply URL: {job.get('apply_url') or job.get('url')}\n\n"
            f"Description:\n{(job.get('description') or '')[:10_000]}\n</job>"
        )
        if assessment:
            prompt += (
                "\n\n<screening_assessment>\n"
                f"Interview likelihood: {assessment.get('interview_likelihood')}\n"
                f"Red flags: {assessment.get('red_flags')}\n"
                "</screening_assessment>"
            )
        await self.log.info(f"Preparing application for {job.get('company')}")
        return await self.ask_json(
            prompt, PLAN_SCHEMA, context="\n\n".join(context_parts), max_tokens=10_000
        )


# --- Form Agent -------------------------------------------------------------

FILL_ITEM = obj(
    {
        "selector": {
            "type": "string",
            "description": "Copy the selector from the field list exactly.",
        },
        "kind": enum(
            "text", "textarea", "email", "tel", "url", "number", "date",
            "select", "radio", "checkbox", "file",
        ),
        "value": {
            "type": "string",
            "description": "What to type. For a select or radio, the option "
            "label exactly as listed. For a checkbox, 'true' or 'false'. For a "
            "file, one of 'resume_pdf', 'resume_docx' or 'cover_letter_pdf'.",
        },
        "source": enum(
            "profile", "resume", "stored_answer", "cover_letter", "derived", "file"
        ),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {
            "type": "string",
            "description": "One short clause on why this value.",
        },
    },
    ["selector", "kind", "value", "source", "confidence", "reasoning"],
)

OPEN_QUESTION = obj(
    {
        "selector": STR,
        "label": STR,
        "question": {
            "type": "string",
            "description": "What to ask the candidate, in their language.",
        },
        "required": BOOL,
        "suggested_answer": {
            "type": "string",
            "description": "Your best guess, for them to accept or correct. "
            "Empty if you have no basis for one.",
        },
        "options": STR_ARR,
    },
    ["selector", "label", "question", "required", "suggested_answer", "options"],
)

FORM_PLAN_SCHEMA = obj(
    {
        "fills": arr(FILL_ITEM, max_items=80),
        "open_questions": arr(OPEN_QUESTION, max_items=25),
        "skipped": arr(
            obj(
                {"selector": STR, "label": STR, "reason": STR},
                ["selector", "label", "reason"],
            ),
            max_items=40,
        ),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "summary": {
            "type": "string",
            "description": "One or two sentences the candidate reads before "
            "approving: what you filled in and what still needs them.",
        },
    },
    ["fills", "open_questions", "skipped", "confidence", "summary"],
)


class FormAgent(Agent):
    name = "form_agent"
    system = """\
You map a real job application form to a candidate's data. Another component \
already read the page and will do the typing; you only decide the values.

Use the selectors exactly as given. Never invent a selector, and never emit \
one that is not in the field list.

Fill what you can support:
- Name, email, phone, location, links: from the profile.
- Free-text questions ("why this role", "tell us about yourself"): write a \
real answer from the resume and cover letter, at the length the field \
expects. Respect max_length.
- Selects and radios: choose from the listed options, matching the \
candidate's actual situation. If no option fits, make it an open question \
rather than picking the nearest.
- File inputs: use 'resume_pdf' for a resume field and 'cover_letter_pdf' for \
a cover letter field. If a field wants a portfolio or another document, that \
is an open question.

Never fill:
- Any field marked sensitive: date of birth, national insurance or social \
security number, bank details, passport number, anything credential-shaped. \
List these in `skipped`.
- Any field marked attestation: "I certify", "I agree to the terms", \
electronic signatures, background-check consent. These are the candidate's \
to make, not yours. List them in `skipped` with the reason.
- Demographic and diversity questions. They are voluntary and personal. \
Skip them with the reason "voluntary demographic question — your choice".

When you are unsure, an open question is the right answer. A wrong value on \
a submitted application cannot be taken back; a question costs the candidate \
ten seconds.

Set `confidence` on the plan as a whole: how much of this form you could \
complete properly."""

    async def build_plan(
        self,
        *,
        inspection: dict[str, Any],
        job: dict[str, Any],
        resume_text: str,
        cover_letter: str,
        preferences: dict[str, Any],
        answer_bank: list[dict[str, Any]],
        drafted_answers: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        context_parts = [
            "<candidate_profile>\n" + _kv(preferences) + "\n</candidate_profile>",
            "<resume_text>\n" + resume_text.strip()[:9_000] + "\n</resume_text>",
            "<cover_letter>\n" + (cover_letter.strip()[:4_000] or "(none)") + "\n</cover_letter>",
            "<stored_answers>\n"
            + (
                "\n".join(
                    f"- {row.get('question_key')}: {row.get('answer')}"
                    for row in answer_bank
                )
                or "(none saved yet)"
            )
            + "\n</stored_answers>",
        ]
        if drafted_answers:
            context_parts.append(
                "<drafted_answers>\n"
                + "\n".join(
                    f"- {a.get('question_key')}: {a.get('answer')}"
                    f"{' [NEEDS USER INPUT]' if a.get('needs_user_input') else ''}"
                    for a in drafted_answers
                )
                + "\n</drafted_answers>"
            )

        prompt = (
            f"Fill in this application form for {job.get('title')} at "
            f"{job.get('company')}.\n\n"
            f"<form url=\"{inspection.get('url')}\" "
            f"title=\"{inspection.get('page_title')}\">\n"
            + _render_fields(inspection.get("fields") or [])
            + "\n</form>"
        )
        await self.log.info(
            f"Mapping {len(inspection.get('fields') or [])} form field(s) to your profile"
        )
        payload = await self.ask_json(
            prompt, FORM_PLAN_SCHEMA, context="\n\n".join(context_parts), max_tokens=16_000
        )
        await self.log.result(
            f"Plan ready: {len(payload.get('fills') or [])} field(s) filled, "
            f"{len(payload.get('open_questions') or [])} need you, "
            f"{len(payload.get('skipped') or [])} skipped on purpose",
        )
        return payload


def _render_fields(fields: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for field_info in fields:
        flags: list[str] = []
        if field_info.get("required"):
            flags.append("REQUIRED")
        if field_info.get("sensitive"):
            flags.append("SENSITIVE — do not fill")
        if field_info.get("attestation"):
            flags.append("ATTESTATION — candidate must decide")
        if field_info.get("max_length"):
            flags.append(f"max_length={field_info['max_length']}")
        options = field_info.get("options") or []
        lines.append(
            f"- selector: {field_info.get('selector')}\n"
            f"  kind: {field_info.get('kind')}\n"
            f"  label: {field_info.get('label') or '(no label found)'}\n"
            + (f"  placeholder: {field_info['placeholder']}\n" if field_info.get("placeholder") else "")
            + (f"  options: {options}\n" if options else "")
            + (f"  flags: {', '.join(flags)}\n" if flags else "")
        )
    return "\n".join(lines) or "(no fields were found on the page)"


def _kv(data: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in (data or {}).items():
        if value in (None, "", [], {}):
            continue
        if isinstance(value, list):
            value = ", ".join(str(item) for item in value)
        lines.append(f"- {key}: {value}")
    return "\n".join(lines) or "(none)"


# --- plan hardening --------------------------------------------------------
# The agent is told the rules; this enforces them regardless of what it
# returns. A selector that was never on the page, or a field the inspector
# marked sensitive, cannot reach the browser.


def sanitise_plan(
    plan: dict[str, Any], inspection: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (safe fills, extra skips) after checking the plan against the page."""
    by_selector = {
        str(f.get("selector")): f for f in (inspection.get("fields") or [])
    }
    safe: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for fill in plan.get("fills") or []:
        selector = str(fill.get("selector") or "")
        field_info = by_selector.get(selector)
        if field_info is None:
            rejected.append(
                {
                    "selector": selector,
                    "label": "",
                    "reason": "selector was not on the page; dropped",
                }
            )
            continue
        if field_info.get("sensitive"):
            rejected.append(
                {
                    "selector": selector,
                    "label": field_info.get("label", ""),
                    "reason": "sensitive field — never auto-filled",
                }
            )
            continue
        if field_info.get("attestation"):
            rejected.append(
                {
                    "selector": selector,
                    "label": field_info.get("label", ""),
                    "reason": "legal attestation — yours to tick, not ours",
                }
            )
            continue
        # Trust the page over the model for the field's own type.
        fill = {**fill, "kind": field_info.get("kind") or fill.get("kind") or "text"}
        max_length = field_info.get("max_length")
        if max_length and isinstance(fill.get("value"), str):
            fill["value"] = fill["value"][: int(max_length)]
        safe.append(fill)

    return safe, rejected
