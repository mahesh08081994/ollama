"""Resume agents: Parser, History Miner, Writer, ATS Auditor, Tailor.

The chain is: parse the upload into structure, mine the chat history for
evidence the resume is missing, propose changes as a reviewable diff, audit
the result for machine readability, and tailor a copy per job.

The hard rule throughout is that no agent here may assert anything about the
candidate without naming where it came from. Every proposal carries an
`evidence` array, and `services/resume_patch.py` refuses to apply a
suggestion that has none.
"""

from __future__ import annotations

from typing import Any

from ..models import ResumeContent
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
    score_0_100,
)

# --- 1. Parser --------------------------------------------------------------

RESUME_SCHEMA = obj(
    {
        "contact": obj(
            {
                "name": STR,
                "email": STR,
                "phone": STR,
                "location": STR,
                "links": STR_ARR,
            },
            ["name", "email", "phone", "location", "links"],
        ),
        "headline": STR,
        "summary": STR,
        "experience": arr(
            obj(
                {
                    "company": STR,
                    "title": STR,
                    "location": STR,
                    "start": {
                        "type": "string",
                        "description": "Normalise to 'Mon YYYY', e.g. 'Mar 2021'.",
                    },
                    "end": {
                        "type": "string",
                        "description": "'Mon YYYY', or 'Present' for a current role.",
                    },
                    "bullets": STR_ARR,
                    "tech": STR_ARR,
                },
                ["company", "title", "location", "start", "end", "bullets", "tech"],
            ),
            max_items=25,
        ),
        "education": arr(
            obj(
                {
                    "school": STR,
                    "degree": STR,
                    "field": STR,
                    "start": STR,
                    "end": STR,
                    "detail": STR,
                },
                ["school", "degree", "field", "start", "end", "detail"],
            ),
            max_items=10,
        ),
        "skills": arr(
            obj({"group": STR, "items": STR_ARR}, ["group", "items"]), max_items=12
        ),
        "projects": arr(
            obj(
                {
                    "name": STR,
                    "description": STR,
                    "bullets": STR_ARR,
                    "tech": STR_ARR,
                    "url": STR,
                },
                ["name", "description", "bullets", "tech", "url"],
            ),
            max_items=12,
        ),
        "certifications": arr(
            obj({"name": STR, "issuer": STR, "year": STR}, ["name", "issuer", "year"]),
            max_items=15,
        ),
        "parse_warnings": {
            "type": "array",
            "items": STR,
            "description": "Anything you could not read confidently, e.g. a "
            "garbled date or a section that extracted as nonsense.",
        },
    },
    [
        "contact", "headline", "summary", "experience", "education", "skills",
        "projects", "certifications", "parse_warnings",
    ],
)


class ResumeParserAgent(Agent):
    name = "resume_parser"
    system = """\
You convert the raw text of a resume into structured data. This is \
transcription, not editing.

Rules:
- Copy the candidate's own wording for bullets. Do not improve, shorten or \
rewrite them here; a later agent proposes changes the candidate reviews.
- Normalise only dates, to 'Mon YYYY' (and 'Present' for a current role). \
If a date is genuinely unreadable, leave it empty and note it in \
`parse_warnings`.
- Split skills into sensible groups (Languages, Frameworks, Cloud, Tools, \
...). If the resume had one flat list, group it yourself.
- `tech` on a role is the tools that role used, pulled from its own text.
- Do not invent a summary. If the resume has none, leave `summary` empty.
- Extracted text from a PDF can be scrambled, with columns interleaved or \
headings merged into body text. Reconstruct what the document clearly meant, \
and say in `parse_warnings` where you were unsure."""

    async def parse(self, *, raw_text: str, signals: dict[str, Any] | None = None) -> dict[str, Any]:
        note = ""
        if signals:
            flags = [key for key in ("has_tables", "has_text_boxes") if signals.get(key)]
            if signals.get("columns", 1) > 1:
                flags.append(f"{signals['columns']} columns")
            if flags:
                note = (
                    "\n\nNote: the source file used "
                    + ", ".join(flags)
                    + ", so the extracted text below may be out of order."
                )
        await self.log.info("Parsing resume text into structure")
        parsed = await self.ask_json(
            f"Structure this resume.{note}\n\n<resume_text>\n{raw_text.strip()}\n</resume_text>",
            RESUME_SCHEMA,
            max_tokens=16_000,
        )
        warnings = parsed.get("parse_warnings") or []
        await self.log.result(
            f"Parsed {len(parsed.get('experience') or [])} roles, "
            f"{sum(len(g.get('items') or []) for g in parsed.get('skills') or [])} skills"
            + (f", {len(warnings)} parse warning(s)" if warnings else ""),
            warnings=warnings[:5],
        )
        return parsed


# --- 2. History Miner -------------------------------------------------------

FINDING_ITEM = obj(
    {
        "kind": enum(
            "skill", "achievement", "project", "tool", "certification",
            "responsibility", "metric", "preference",
        ),
        "statement": {
            "type": "string",
            "description": "The fact, in one sentence, written as it could "
            "appear on a resume.",
        },
        "detail": {
            "type": "string",
            "description": "Supporting specifics: scale, numbers, timeframe, "
            "your role in it.",
        },
        "already_on_resume": BOOL,
        "suggested_section": enum(
            "summary", "experience", "skills", "projects", "certifications", "none"
        ),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence": arr(EVIDENCE_ITEM, max_items=3),
    },
    [
        "kind", "statement", "detail", "already_on_resume",
        "suggested_section", "confidence", "evidence",
    ],
)

MINING_SCHEMA = obj(
    {
        "findings": arr(FINDING_ITEM, max_items=40),
        "themes": {
            "type": "array",
            "items": STR,
            "description": "What this history says about the candidate overall.",
        },
        "questions_for_candidate": {
            "type": "array",
            "items": STR,
            "description": "Where a short answer from them would turn a weak "
            "finding into a strong resume line.",
        },
    },
    ["findings", "themes", "questions_for_candidate"],
)


class HistoryMinerAgent(Agent):
    name = "history_miner"
    system = """\
You read a candidate's own conversation history and extract career evidence \
their resume does not yet show.

What counts as a finding:
- Work they describe doing: a system they built, a problem they debugged, a \
migration they ran, a team they led.
- Tools and technologies they clearly used, as opposed to asked about. \
"How do I write a Dockerfile" is not Docker experience. "My Dockerfile \
builds are taking 9 minutes, here's my setup" is.
- Numbers: scale, latency, cost, headcount, revenue, time saved.
- Preferences they state about the work they want.

What does not count:
- Curiosity. Reading or asking about a technology is not using it.
- Anything the assistant said. Only the candidate's own words are evidence \
about the candidate.
- Hypotheticals, tutorials they were following, or someone else's work they \
were discussing.

Set `already_on_resume` honestly by checking the resume you are given; a \
finding already present is not an addition, though it may still be worth \
strengthening.

Be conservative with `confidence`. A single ambiguous mention is 0.3, not \
0.8. The candidate has to defend every line of this in an interview.

Every finding needs an `evidence` entry pointing at the conversation it came \
from, with a short quote in the candidate's own words."""

    async def mine(
        self,
        *,
        resume: ResumeContent,
        conversation_digest: str,
    ) -> dict[str, Any]:
        context = (
            "<current_resume>\n"
            + resume.all_text()[:10_000]
            + "\n</current_resume>"
        )
        await self.log.info("Mining conversation history for resume evidence")
        payload = await self.ask_json(
            "Extract career evidence from this history that the resume does "
            "not already show.\n\n"
            f"<conversations>\n{conversation_digest}\n</conversations>",
            MINING_SCHEMA,
            context=context,
            max_tokens=16_000,
        )
        findings = payload.get("findings") or []
        new = [f for f in findings if not f.get("already_on_resume")]
        await self.log.result(
            f"Found {len(new)} item(s) not on the resume "
            f"(of {len(findings)} total)",
            questions=payload.get("questions_for_candidate", [])[:5],
        )
        return payload


# --- 3. Writer --------------------------------------------------------------

SUGGESTION_ITEM = obj(
    {
        "path": {
            "type": "string",
            "description": "Where the change goes, as a slash path into the "
            "resume: 'summary', 'headline', 'skills', "
            "'experience/0/bullets/2' to change a bullet, "
            "'experience/0/bullets/-' to append one, "
            "'projects/-' to append a project.",
        },
        "kind": enum("add", "rewrite", "remove"),
        "before_text": {
            "type": "string",
            "description": "The existing text being changed. Empty for an add.",
        },
        "after_text": {
            "type": "string",
            "description": "The proposed text. Empty for a remove.",
        },
        "rationale": {
            "type": "string",
            "description": "One sentence: why this is better. Name the effect.",
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence": arr(EVIDENCE_ITEM, max_items=3),
    },
    ["path", "kind", "before_text", "after_text", "rationale", "confidence", "evidence"],
)

WRITER_SCHEMA = obj(
    {
        "suggestions": arr(SUGGESTION_ITEM, max_items=40),
        "summary_of_changes": {
            "type": "string",
            "description": "Two or three sentences the candidate can read "
            "before looking at the diff.",
        },
    },
    ["suggestions", "summary_of_changes"],
)


class ResumeWriterAgent(Agent):
    name = "resume_writer"
    system = """\
You propose improvements to a resume as a reviewable list of changes. You do \
not rewrite the document; the candidate approves each change individually.

How to write a bullet:
- Lead with a past-tense action verb.
- Say what changed, with a number: "Cut p95 checkout latency from 1.9s to \
420ms by replacing the session cache", not "Worked on performance \
improvements".
- One idea per bullet. Under about 220 characters.
- Name the technology where it is load-bearing, because that is what keyword \
matching reads.

Where the numbers come from: the candidate's resume, or their own words in \
the mined findings. If a bullet would be stronger with a metric you do not \
have, do not invent one — propose the rewrite without it and note in \
`rationale` that a number would strengthen it.

What to propose, in priority order:
1. Rewrite duty-phrased bullets ("responsible for...") into outcomes.
2. Add findings from the history that are genuinely missing and genuinely \
theirs.
3. Add missing keywords the candidate truthfully has, using the vocabulary \
the target roles use.
4. Tighten the summary to the roles they are actually targeting.
5. Remove material that is stale or irrelevant to the target.

Do not propose cosmetic edits. Every change should move either the ATS score \
or a human reviewer's impression, and `rationale` should say which.

Every suggestion needs evidence. A rewrite cites the resume line it changes; \
an addition cites the chat or document it came from. No evidence, no \
suggestion."""

    async def propose(
        self,
        *,
        resume: ResumeContent,
        findings: list[dict[str, Any]] | None = None,
        ats_report: dict[str, Any] | None = None,
        target_titles: list[str] | None = None,
        job_description: str = "",
    ) -> dict[str, Any]:
        sections = [
            "<current_resume_json>\n"
            + resume.model_dump_json(indent=1)
            + "\n</current_resume_json>"
        ]
        if findings:
            sections.append(
                "<mined_findings>\n"
                "Evidence from the candidate's own history, with the quotes "
                "it came from. A number, a role or a scope inside a quote is "
                "established fact you may use: these are the candidate's own "
                "words about their own work.\n"
                "already_on_resume=false means the resume does not mention "
                "this at all — consider adding it.\n"
                "already_on_resume=true means the resume mentions the topic, "
                "NOT that it says as much as the evidence does. Compare them. "
                "If the evidence carries a number, a scope or an ownership "
                "level the resume leaves out, strengthening that line is "
                "usually the single most valuable change you can make — a "
                "vague line about work the candidate can actually quantify is "
                "exactly what loses them the screen. Do not ask the candidate "
                "for a figure that is already quoted here.\n"
                + _render_findings(findings)
                + "\n</mined_findings>"
            )
        if ats_report:
            sections.append(
                "<ats_report>\n"
                "Deterministic machine-readability findings. Fix the blockers "
                "first.\n" + _render_ats(ats_report) + "\n</ats_report>"
            )
        if target_titles:
            sections.append(
                "<target_roles>\n" + ", ".join(target_titles) + "\n</target_roles>"
            )
        if job_description.strip():
            sections.append(
                "<target_job_description>\n"
                + job_description.strip()[:8_000]
                + "\n</target_job_description>"
            )

        await self.log.info("Drafting resume changes for your review")
        payload = await self.ask_json(
            "Propose changes to this resume.\n\n" + "\n\n".join(sections),
            WRITER_SCHEMA,
            max_tokens=16_000,
        )
        suggestions = payload.get("suggestions") or []
        await self.log.result(
            f"{len(suggestions)} change(s) proposed, awaiting your approval",
            kinds={
                kind: sum(1 for s in suggestions if s.get("kind") == kind)
                for kind in ("add", "rewrite", "remove")
            },
        )
        return payload


# --- 4. ATS Auditor --------------------------------------------------------

ATS_REVIEW_SCHEMA = obj(
    {
        "verdict": enum("excellent", "good", "needs_work", "poor"),
        "explanation": {
            "type": "string",
            "description": "What a parser and a human reviewer each see. Two "
            "or three sentences.",
        },
        "additional_issues": arr(
            obj(
                {
                    "issue": STR,
                    "severity": enum("blocker", "warning", "polish"),
                    "fix": STR,
                    "where": STR,
                },
                ["issue", "severity", "fix", "where"],
            ),
            max_items=15,
        ),
        "keyword_opportunities": arr(
            obj(
                {
                    "term": STR,
                    "truthful_for_candidate": BOOL,
                    "where_to_add": STR,
                    "suggested_phrasing": STR,
                },
                ["term", "truthful_for_candidate", "where_to_add", "suggested_phrasing"],
            ),
            max_items=20,
        ),
        "priority_order": {
            "type": "array",
            "items": STR,
            "description": "What to fix first, in order, as short imperatives.",
        },
    },
    [
        "verdict", "explanation", "additional_issues",
        "keyword_opportunities", "priority_order",
    ],
)


class AtsAuditorAgent(Agent):
    name = "ats_auditor"
    system = """\
You review a resume for applicant tracking systems, on top of a \
deterministic rule report you are given.

The numeric score is not yours to set — it comes from the rules, so it stays \
stable between runs. Your job is the judgement the rules cannot make:

- Problems the rules cannot see: a heading a parser will not recognise, a \
job title that hides seniority, an acronym used without its expansion (ATS \
keyword matching will miss "K8s" when the posting says "Kubernetes"), a \
date range implying a gap that needs explaining.
- Keyword opportunities. For each term the resume is missing, say whether it \
is actually true of this candidate based on their material. Mark \
`truthful_for_candidate` false where it is not, and never suggest adding it \
anyway.
- What to fix first, when fixing everything is not worth it.

Do not repeat issues already in the rule report; the candidate sees both."""

    async def review(
        self,
        *,
        resume: ResumeContent,
        ats_report: dict[str, Any],
        job_description: str = "",
        career_graph: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        context_parts = [
            "<resume_json>\n" + resume.model_dump_json(indent=1) + "\n</resume_json>",
            "<rule_report>\n" + _render_ats(ats_report) + "\n</rule_report>",
        ]
        if career_graph:
            skills = career_graph.get("skills") or []
            context_parts.append(
                "<candidate_skill_truth>\n"
                + "\n".join(
                    f"- {s.get('name')}: {s.get('proficiency')}"
                    for s in skills[:50]
                )
                + "\n</candidate_skill_truth>"
            )
        prompt = "Review this resume's ATS readiness."
        if job_description.strip():
            prompt += (
                "\n\n<target_job_description>\n"
                + job_description.strip()[:8_000]
                + "\n</target_job_description>"
            )
        await self.log.info(
            f"Auditing ATS readiness (rule score {ats_report.get('score')})"
        )
        return await self.ask_json(
            prompt,
            ATS_REVIEW_SCHEMA,
            context="\n\n".join(context_parts),
            max_tokens=12_000,
        )


# --- 5. Tailor --------------------------------------------------------------

TAILOR_SCHEMA = obj(
    {
        "resume": RESUME_SCHEMA,
        "changes_made": {
            "type": "array",
            "items": STR,
            "description": "What you changed from the master, and why, one "
            "line each.",
        },
        "cover_letter": {
            "type": "string",
            "description": "Short cover letter: 3 paragraphs, under 250 words, "
            "no cliches, specific to this company and role.",
        },
        "honesty_check": {
            "type": "string",
            "description": "Confirm every statement traces to the master "
            "resume, or name what you could not support.",
        },
    },
    ["resume", "changes_made", "cover_letter", "honesty_check"],
)


class TailorAgent(Agent):
    name = "tailor"
    system = """\
You produce a version of a resume aimed at one specific job, plus a short \
cover letter.

You may: reorder bullets and roles so the relevant work comes first, reword \
a bullet to use the posting's vocabulary where it means the same thing, \
promote a matching project, trim material irrelevant to this role, and \
rewrite the summary for this job.

You may not: add a skill, employer, date, qualification or achievement that \
is not in the master resume. Reordering and rewording is tailoring; adding \
is lying, and it gets found out in the interview.

Two specific things to get right:
- Mirror the posting's wording where it is genuinely the same thing. If they \
say "observability" and the resume says "monitoring", use theirs.
- Keep every date and employer identical to the master. An ATS that \
cross-checks a later application will flag a discrepancy.

The cover letter should read like the candidate wrote it: concrete, specific \
to this company, no "I am writing to express my interest". Lead with the \
strongest match. Three short paragraphs."""

    async def tailor(
        self,
        *,
        resume: ResumeContent,
        job: dict[str, Any],
        assessment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        context = (
            "<master_resume_json>\n"
            + resume.model_dump_json(indent=1)
            + "\n</master_resume_json>"
        )
        prompt_parts = [
            "Tailor this resume for the job below, and write the cover letter.",
            f"<job>\nTitle: {job.get('title')}\nCompany: {job.get('company')}\n"
            f"Location: {job.get('location')}\n\n"
            f"Description:\n{(job.get('description') or '')[:12_000]}\n</job>",
        ]
        if assessment:
            prompt_parts.append(
                "<screening_assessment>\n"
                f"Interview likelihood: {assessment.get('interview_likelihood')}\n"
                f"Gaps: {assessment.get('gaps')}\n"
                f"Differentiators: {assessment.get('differentiators')}\n"
                f"Tailoring advice: {assessment.get('tailoring_advice')}\n"
                "</screening_assessment>"
            )
        await self.log.info(
            f"Tailoring resume for {job.get('title')} at {job.get('company')}"
        )
        payload = await self.ask_json(
            "\n\n".join(prompt_parts),
            TAILOR_SCHEMA,
            context=context,
            max_tokens=24_000,
        )
        await self.log.result(
            f"Tailored copy ready ({len(payload.get('changes_made') or [])} changes)",
            honesty_check=payload.get("honesty_check", "")[:300],
        )
        return payload


# --- rendering helpers ------------------------------------------------------


def _render_findings(findings: list[dict[str, Any]]) -> str:
    """Render mined findings for the writer, quotes included.

    The quote is the point. Without it the writer sees only the miner's
    paraphrase, and then declines to use facts that are sitting right there —
    in testing it wrote "a before/after failure rate is not in the material"
    about a conversation where the candidate had said "we were at 2.1% and
    got it to 0.4%". A writer told to cite its evidence has to be shown the
    evidence, not a summary of it.
    """
    lines: list[str] = []
    for finding in findings[:40]:
        lines.append(
            f"- ({finding.get('kind')}, confidence "
            f"{finding.get('confidence')}, on_resume="
            f"{finding.get('already_on_resume')}) "
            f"{finding.get('statement')}"
            f"{' — ' + finding['detail'] if finding.get('detail') else ''}"
        )
        for item in (finding.get("evidence") or [])[:3]:
            quote = (item.get("quote") or "").strip()
            reference = f"{item.get('source')}: {item.get('reference')}"
            if quote:
                lines.append(f'    [{reference}] "{quote[:400]}"')
            else:
                lines.append(f"    [{reference}]")
    return "\n".join(lines) or "(none)"


def _render_ats(report: dict[str, Any]) -> str:
    lines = [
        f"score: {report.get('score')}/100 ({report.get('grade', '')})",
    ]
    if report.get("keyword_coverage") is not None:
        lines.append(f"keyword coverage: {report['keyword_coverage']}")
        missing = report.get("missing_keywords") or []
        if missing:
            lines.append("missing keywords: " + ", ".join(missing[:20]))
    for issue in report.get("issues") or []:
        lines.append(
            f"- [{issue.get('severity')}] {issue.get('code')}: "
            f"{issue.get('message')} -> {issue.get('fix')}"
            + (f" ({issue.get('where')})" if issue.get("where") else "")
        )
    return "\n".join(lines)
