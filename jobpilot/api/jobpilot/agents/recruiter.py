"""Recruiter Simulator and Critic.

The Recruiter Simulator reads one job the way the person screening it would,
and produces an interview-likelihood score with its reasoning. The Critic
then argues with that score before the candidate ever sees it.

Why a critic: a single scoring agent drifts optimistic. It is reading a
candidate's own material, and there is nothing in the prompt pushing back.
The Critic's only job is to find the inflation, so the number the candidate
sorts on means something.

No system can promise an interview. What this pair can do is make the score
honest enough to act on, and say plainly what would sink the application.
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
    score_0_100,
)
from .matcher import _summarise_graph

REQUIREMENT_ITEM = obj(
    {
        "requirement": {
            "type": "string",
            "description": "The requirement, as the posting words it.",
        },
        "kind": enum("hard", "soft"),
        "status": enum("met", "partially_met", "not_met", "unclear"),
        "candidate_evidence": {
            "type": "string",
            "description": "What in the candidate's material satisfies this. "
            "Empty when nothing does.",
        },
    },
    ["requirement", "kind", "status", "candidate_evidence"],
)

SCREEN_SCHEMA = obj(
    {
        "interview_likelihood": score_0_100(
            "Probability out of 100 that this application reaches a first "
            "interview, as a real recruiter would judge the written "
            "application alone."
        ),
        "fit_score": score_0_100(
            "How well the candidate could do the job if hired, separate from "
            "whether they would be screened in."
        ),
        "verdict": enum("strong", "possible", "stretch", "no"),
        "requirements": arr(REQUIREMENT_ITEM, max_items=18),
        "gaps": {
            "type": "array",
            "items": STR,
            "description": "What is missing, most damaging first.",
        },
        "red_flags": {
            "type": "array",
            "items": STR,
            "description": "Things that would get this application discarded: "
            "a hard requirement absent, a visa mismatch, a seniority gap, an "
            "unexplained career break the posting would question.",
        },
        "differentiators": {
            "type": "array",
            "items": STR,
            "description": "What makes this candidate stand out for THIS role.",
        },
        "tailoring_advice": {
            "type": "array",
            "items": STR,
            "description": "Specific, truthful changes to the application that "
            "would raise the odds. No fabrication.",
        },
        "reasoning": {
            "type": "string",
            "description": "Two or three sentences a recruiter would recognise "
            "as their own reasoning.",
        },
        "apply_recommended": BOOL,
    },
    [
        "interview_likelihood",
        "fit_score",
        "verdict",
        "requirements",
        "gaps",
        "red_flags",
        "differentiators",
        "tailoring_advice",
        "reasoning",
        "apply_recommended",
    ],
)


class RecruiterSimulatorAgent(Agent):
    name = "recruiter_sim"
    system = """\
You are an experienced technical recruiter and hiring manager. You are \
screening one application against one job, and you decide whether it reaches \
a first interview.

Score the way screening actually works:

- Hard requirements decide the outcome. A posting's "required" list, years of \
experience, a specific stack, a licence, a work-authorisation condition — \
missing one of these is usually fatal regardless of how strong the rest is.
- Soft requirements shift the odds, they do not decide. Most postings list a \
wish list nobody fully meets.
- Seniority mismatch is one of the most common silent rejections. Two levels \
in either direction is near-fatal; "overqualified" gets screened out too.
- Domain adjacency matters. The same stack in a different industry is a \
discount, not a disqualification; say how big a discount.
- Recency matters. A skill last used five years ago reads weaker than one in \
current use.

Calibrate `interview_likelihood` honestly:
- 80-100: a recruiter would be glad this arrived. Meets every hard \
requirement with evidence, right level, right domain.
- 55-79: a credible interview. One soft gap, or a domain step across.
- 30-54: possible but unlikely; something real is missing.
- 10-29: would be screened out, barring a referral.
- 0-9: not a plausible application.

Most applications are not 80+. If you find yourself scoring everything above \
70, you are reading the candidate's material too generously.

In `tailoring_advice`, only suggest changes that are true of the candidate. \
"Mention your Kubernetes work on the platform team" is advice. "Add Rust" \
when they have never used Rust is fabrication, and would get them caught in \
the interview."""

    async def screen(
        self,
        *,
        career_graph: dict[str, Any],
        job: dict[str, Any],
        resume_text: str,
        preferences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        context = (
            "<candidate>\n"
            + _summarise_graph(career_graph)
            + "\n\n<resume_text>\n"
            + resume_text.strip()[:12_000]
            + "\n</resume_text>\n</candidate>"
        )
        if preferences:
            context += f"\n<candidate_constraints>\n{_constraints(preferences)}\n</candidate_constraints>"

        description = (job.get("description") or "").strip()
        prompt = (
            "Screen this application.\n\n"
            f"<job>\n"
            f"Title: {job.get('title')}\n"
            f"Company: {job.get('company')}\n"
            f"Location: {job.get('location')} "
            f"(remote: {job.get('remote')})\n"
            f"Pay: {job.get('salary_min') or '?'}-{job.get('salary_max') or '?'} "
            f"{job.get('salary_currency') or ''}\n"
            f"Employment type: {job.get('employment_type') or 'unstated'}\n\n"
            f"Description:\n{description or '(the posting gave no description)'}\n"
            "</job>"
        )
        return await self.ask_json(prompt, SCREEN_SCHEMA, context=context, max_tokens=12_000)


CRITIQUE_SCHEMA = obj(
    {
        "adjustment": {
            "type": "number",
            "minimum": -60,
            "maximum": 20,
            "description": "Points to add to interview_likelihood. Negative "
            "corrects over-scoring; this will usually be negative or zero.",
        },
        "adjusted_likelihood": score_0_100("The score after your adjustment."),
        "adjusted_verdict": enum("strong", "possible", "stretch", "no"),
        "overstated_claims": {
            "type": "array",
            "items": STR,
            "description": "Claims in the assessment the candidate's material "
            "does not actually support.",
        },
        "missed_blockers": {
            "type": "array",
            "items": STR,
            "description": "Disqualifying factors in the posting the first pass "
            "did not weigh.",
        },
        "notes": {
            "type": "string",
            "description": "One short paragraph for the candidate explaining the "
            "correction, or confirming the original score was fair.",
        },
        "apply_recommended": BOOL,
    },
    [
        "adjustment",
        "adjusted_likelihood",
        "adjusted_verdict",
        "overstated_claims",
        "missed_blockers",
        "notes",
        "apply_recommended",
    ],
)


class CriticAgent(Agent):
    name = "critic"
    system = """\
You audit another agent's screening assessment. You are the last check \
before a number reaches the candidate and they spend their time on it.

Look for exactly these failures:

1. Credit without evidence — the assessment treats a requirement as met, but \
the candidate's material does not show it. Scoring a skill they merely \
"have exposure to" as met is the most common version.
2. A hard requirement waved through — years of experience, a specific \
qualification, work authorisation, a mandatory technology.
3. Seniority or domain distance priced too cheaply.
4. Optimism in the prose. If `reasoning` reads like an advocate rather than a \
screener, the number is probably inflated.

Your `adjustment` will usually be negative or zero. Raise a score only when \
the first pass clearly missed something the candidate genuinely has, and say \
what it was.

Do not re-score from scratch and do not be contrarian for its own sake. If \
the assessment is fair, return an adjustment of 0 and say so plainly."""

    async def critique(
        self,
        *,
        career_graph: dict[str, Any],
        job: dict[str, Any],
        assessment: dict[str, Any],
        resume_text: str,
        preferences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        context = (
            "<candidate>\n"
            + _summarise_graph(career_graph)
            + "\n\n<resume_text>\n"
            + resume_text.strip()[:10_000]
            + "\n</resume_text>\n</candidate>"
        )
        # The screener is given the candidate's stated constraints (visa,
        # location, salary). Without them here, the critic would flag every
        # correct use of one as an unsupported claim.
        context += (
            "\n<candidate_constraints>\n"
            + _constraints(preferences or {})
            + "\nThese came from the candidate directly, so the assessment may "
            "rely on them. They are evidence, not invention.\n"
            "</candidate_constraints>"
        )
        prompt = (
            "Audit this screening assessment.\n\n"
            f"<job>\nTitle: {job.get('title')}\nCompany: {job.get('company')}\n"
            f"Location: {job.get('location')}\n\n"
            f"Description:\n{(job.get('description') or '')[:9000]}\n</job>\n\n"
            "<assessment>\n"
            f"interview_likelihood: {assessment.get('interview_likelihood')}\n"
            f"fit_score: {assessment.get('fit_score')}\n"
            f"verdict: {assessment.get('verdict')}\n"
            f"requirements: {_render_requirements(assessment.get('requirements') or [])}\n"
            f"gaps: {assessment.get('gaps')}\n"
            f"red_flags: {assessment.get('red_flags')}\n"
            f"reasoning: {assessment.get('reasoning')}\n"
            "</assessment>"
        )
        return await self.ask_json(prompt, CRITIQUE_SCHEMA, context=context, max_tokens=8_000)


def _render_requirements(requirements: list[dict[str, Any]]) -> str:
    if not requirements:
        return "(none listed)"
    return "\n" + "\n".join(
        f"  - [{item.get('kind')}/{item.get('status')}] {item.get('requirement')}"
        f" -> {item.get('candidate_evidence') or '(no evidence given)'}"
        for item in requirements
    )


def _constraints(preferences: dict[str, Any]) -> str:
    keys = (
        "locations", "remote_only", "min_salary", "salary_currency",
        "visa_status", "needs_sponsorship", "relocate_ok", "notes",
    )
    lines = []
    for key in keys:
        value = preferences.get(key)
        if value in (None, "", [], False):
            continue
        if isinstance(value, list):
            value = ", ".join(str(item) for item in value)
        lines.append(f"- {key}: {value}")
    return "\n".join(lines) or "(none stated)"


def merge_assessment(
    assessment: dict[str, Any], critique: dict[str, Any]
) -> dict[str, Any]:
    """Fold the critic's correction into the final record.

    The critic's adjusted figure wins, clamped to 0-100. Both the original and
    the correction are kept so the candidate can see the disagreement.
    """
    original = _clamp(assessment.get("interview_likelihood"))
    adjusted = critique.get("adjusted_likelihood")
    if adjusted is None:
        adjustment = critique.get("adjustment") or 0
        adjusted = original + float(adjustment)
    final = _clamp(adjusted)

    return {
        **assessment,
        "interview_likelihood": final,
        "interview_likelihood_before_critique": original,
        "verdict": critique.get("adjusted_verdict") or assessment.get("verdict") or "",
        "critic_adjustment": round(final - original, 2),
        "critic_notes": critique.get("notes") or "",
        "critic_overstated": critique.get("overstated_claims") or [],
        "critic_missed_blockers": critique.get("missed_blockers") or [],
        "apply_recommended": bool(
            critique.get("apply_recommended", assessment.get("apply_recommended", False))
        ),
        "red_flags": list(
            dict.fromkeys(
                (assessment.get("red_flags") or [])
                + (critique.get("missed_blockers") or [])
            )
        ),
    }


def _clamp(value: Any, low: float = 0.0, high: float = 100.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return round(max(low, min(high, number)), 2)
