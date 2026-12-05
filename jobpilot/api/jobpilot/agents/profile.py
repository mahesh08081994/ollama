"""Profile Agent — builds the career graph.

Reads the resume plus whatever history is available and produces one
structured view of the candidate: skills with evidence and a real proficiency
estimate, seniority, domains, quantified impact, and the search preferences
implied by their own words.

The career graph is what the matcher and the resume writer both read, so it
is built once per run and cached on the profile row.
"""

from __future__ import annotations

from typing import Any

from .base import (
    Agent,
    BOOL,
    EVIDENCE_ITEM,
    NUM,
    STR,
    STR_ARR,
    arr,
    enum,
    obj,
)

SKILL_ITEM = obj(
    {
        "name": STR,
        "category": enum(
            "language", "framework", "platform", "tool", "domain", "practice", "soft"
        ),
        "proficiency": enum("exposure", "working", "strong", "expert"),
        "years": {"type": "number", "minimum": 0, "maximum": 50},
        "last_used_year": STR,
        "evidence": arr(EVIDENCE_ITEM, max_items=3),
    },
    ["name", "category", "proficiency", "evidence"],
)

IMPACT_ITEM = obj(
    {
        "statement": {
            "type": "string",
            "description": "One achievement, with its measured outcome.",
        },
        "metric": {
            "type": "string",
            "description": "The number and unit, e.g. '-40% p95 latency'. "
            "Empty if the source gave none.",
        },
        "scope": {
            "type": "string",
            "description": "Scale: team size, users, requests, budget.",
        },
        "evidence": arr(EVIDENCE_ITEM, max_items=3),
    },
    ["statement", "evidence"],
)

CAREER_GRAPH_SCHEMA = obj(
    {
        "headline": {
            "type": "string",
            "description": "How this candidate should be described in one line.",
        },
        "seniority": enum(
            "intern", "junior", "mid", "senior", "staff", "principal", "lead",
            "manager", "director", "executive",
        ),
        "total_years_experience": NUM,
        "primary_domains": {
            "type": "array",
            "items": STR,
            "description": "Industries or problem spaces, e.g. 'fintech payments'.",
        },
        "role_families": {
            "type": "array",
            "items": STR,
            "description": "Job families this candidate is a credible hire for.",
        },
        "skills": arr(SKILL_ITEM, max_items=60),
        "impact": arr(IMPACT_ITEM, max_items=20),
        "strengths": STR_ARR,
        "gaps": {
            "type": "array",
            "items": STR,
            "description": "Honest weaknesses relative to their target roles.",
        },
        "inferred_preferences": obj(
            {
                "titles": STR_ARR,
                "locations": STR_ARR,
                "remote_only": BOOL,
                "min_salary": {"type": ["number", "null"]},
                "salary_currency": STR,
                "notes": STR,
            },
            ["titles", "locations", "remote_only", "notes"],
        ),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "missing_information": {
            "type": "array",
            "items": STR,
            "description": "What you would need to ask the candidate to improve this.",
        },
    },
    [
        "headline",
        "seniority",
        "total_years_experience",
        "primary_domains",
        "role_families",
        "skills",
        "impact",
        "strengths",
        "gaps",
        "inferred_preferences",
        "confidence",
        "missing_information",
    ],
)


class ProfileAgent(Agent):
    name = "profile"
    system = """\
You build a candidate's career graph: a structured, evidence-backed view of \
what they can actually do.

How to judge proficiency, since this drives every later decision:
- "expert": they have designed or owned this at scale, and can be asked \
anything about it.
- "strong": used it as a primary tool on real production work.
- "working": used it, would pass a basic screen, not a selling point.
- "exposure": touched it once, or only studied it. Say so rather than \
flattering it.

Years and last-used matter. A skill last used five years ago is not the same \
asset as one used last month, and the matcher needs to know the difference.

For impact, extract only achievements that carry an outcome. "Built a \
dashboard" is not impact; "built a dashboard that cut weekly reporting from \
6 hours to 20 minutes" is. If the source states no number, leave `metric` \
empty rather than inventing one.

Be candid in `gaps`. The point of this platform is to apply where the \
candidate will get interviewed, which means knowing where they will not."""

    async def build(
        self,
        *,
        resume_text: str,
        history_digest: str = "",
        stated_preferences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sections = [f"<resume>\n{resume_text.strip()}\n</resume>"]
        if history_digest.strip():
            sections.append(
                "<conversation_history>\n"
                "Excerpts from the candidate's own chats. Treat these as their "
                "words, and as evidence you may cite with source='chat'.\n\n"
                f"{history_digest.strip()}\n</conversation_history>"
            )
        if stated_preferences:
            sections.append(
                "<stated_preferences>\n"
                "What the candidate explicitly told us they want. These "
                "override anything you infer.\n"
                f"{_render_preferences(stated_preferences)}\n</stated_preferences>"
            )

        await self.log.info("Reading resume and history into a career graph")
        graph = await self.ask_json(
            "Build the career graph for this candidate.\n\n" + "\n\n".join(sections),
            CAREER_GRAPH_SCHEMA,
            max_tokens=16_000,
        )
        await self.log.result(
            f"Career graph: {graph.get('seniority', '?')}, "
            f"{len(graph.get('skills', []))} skills, "
            f"{len(graph.get('impact', []))} quantified achievements",
            confidence=graph.get("confidence"),
            gaps=graph.get("gaps", [])[:5],
        )
        return graph


def _render_preferences(preferences: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in preferences.items():
        if value in (None, "", [], False):
            continue
        if isinstance(value, list):
            value = ", ".join(str(item) for item in value)
        lines.append(f"- {key}: {value}")
    return "\n".join(lines) or "(none given)"
