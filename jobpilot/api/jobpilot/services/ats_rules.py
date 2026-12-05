"""Deterministic ATS checks.

The score here is computed from rules, not from a model's opinion, so it is
stable: the same resume always scores the same, and every point lost names
the thing that lost it. The ATS Auditor agent adds judgement on top of this
report; it never replaces it.

"ATS-friendly" means an applicant tracking system can read the file cleanly:
one column, real text, standard headings, parseable dates, and the job's own
vocabulary present where it is true.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from ..models import ResumeContent

# --- vocabulary -------------------------------------------------------------

STANDARD_HEADINGS = {
    "experience": ("experience", "employment", "work history", "professional experience"),
    "education": ("education", "academic"),
    "skills": ("skills", "technical skills", "core competencies"),
}

# Verbs that signal an accomplishment rather than a duty.
ACTION_VERBS = {
    "architected", "automated", "built", "cut", "delivered", "designed",
    "developed", "diagnosed", "drove", "eliminated", "engineered", "expanded",
    "generated", "grew", "implemented", "improved", "increased", "introduced",
    "launched", "led", "migrated", "modernised", "modernized", "negotiated",
    "optimised", "optimized", "owned", "pioneered", "rearchitected", "rebuilt",
    "reduced", "refactored", "resolved", "scaled", "shipped", "simplified",
    "standardised", "standardized", "streamlined", "tripled", "doubled",
}

# Phrasing that describes a duty, which ATS keyword matching rewards less and
# human reviewers discount.
WEAK_OPENERS = (
    "responsible for", "worked on", "helped with", "assisted in", "tasked with",
    "involved in", "participated in", "duties included", "in charge of",
)

# Things that break text extraction or confuse parsers.
RISKY_GLYPHS = ("", "", "", "••")

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "have", "in", "is", "it", "of", "on", "or", "our", "that", "the", "their",
    "this", "to", "we", "will", "with", "you", "your", "role", "team", "work",
    "working", "experience", "years", "year", "strong", "good", "great",
    "ability", "able", "including", "etc", "plus", "preferred", "required",
    "requirements", "responsibilities", "candidate", "ideal", "across", "who",
    "what", "how", "why", "when", "all", "any", "new", "well", "also", "more",
    "other", "using", "use", "used", "like", "help", "high", "best", "about",
    # Job-ad filler. These recur in every posting, so counting them as
    # keywords would dilute coverage with words no ATS scores on.
    "need", "needs", "needed", "must", "should", "knowledge", "essential",
    "daily", "looking", "join", "joining", "opportunity", "please", "apply",
    "application", "applicants", "benefits", "salary", "company", "companies",
    "position", "job", "jobs", "hiring", "hire", "offer", "offers", "support",
    "skills", "skill", "plus", "bonus", "nice", "desirable", "familiarity",
    "proficiency", "proficient", "understanding", "knowledgeable", "within",
    "would", "etc.", "every", "both", "many", "much", "such", "than", "then",
    "there", "these", "those", "them", "they", "been", "being", "into", "over",
    "while", "where", "which", "whose", "each", "may", "can", "could", "one",
    "two", "three", "day", "days", "week", "weeks", "month", "months",
}

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-/]{1,}")
_QUANT_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*%)|(\$\s?\d)|(£\s?\d)|(€\s?\d)|(₹\s?\d)"
    r"|(\b\d+(?:\.\d+)?\s*(?:k|m|bn|b|x|ms|s|qps|rps|tps|gb|tb|pb)\b)"
    r"|(\b\d{2,}\b)",
    re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"^(present|current|now"
    r"|\d{4}"
    r"|\d{4}-\d{1,2}"
    r"|\d{1,2}/\d{4}"
    r"|(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{4})$",
    re.IGNORECASE,
)

Severity = str  # "blocker" | "warning" | "polish"


@dataclass
class Issue:
    code: str
    severity: Severity
    message: str
    fix: str = ""
    where: str = ""
    weight: float = 0.0


@dataclass
class AtsReport:
    score: float = 0.0
    max_score: float = 100.0
    issues: list[Issue] = field(default_factory=list)
    keyword_coverage: float | None = None
    matched_keywords: list[str] = field(default_factory=list)
    missing_keywords: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def grade(self) -> str:
        if self.score >= 90:
            return "excellent"
        if self.score >= 75:
            return "good"
        if self.score >= 60:
            return "needs work"
        return "poor"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["grade"] = self.grade
        return data


# --- checks -----------------------------------------------------------------
# Each check returns the points it costs. Weights total 100.

CHECK_WEIGHTS = {
    "contact": 12.0,
    "headings": 10.0,
    "layout": 14.0,
    "text_layer": 10.0,
    "dates": 10.0,
    "bullets": 16.0,
    "quantified": 8.0,
    "length": 6.0,
    "keywords": 14.0,
}


def audit(
    resume: ResumeContent,
    *,
    job_description: str = "",
    source_signals: dict[str, Any] | None = None,
) -> AtsReport:
    """Score a resume for machine readability.

    `source_signals` carries facts about the uploaded file that the structured
    content cannot show — whether the PDF had a text layer, whether it used
    tables or multiple columns. Absent, layout checks pass on the assumption
    that output will be rendered by our own single-column renderer.
    """
    signals = source_signals or {}
    report = AtsReport()
    issues: list[Issue] = []
    lost = 0.0

    # A resume with no substance must not score well by dodging the checks.
    # Layout and text-layer checks pass when no file signals are given, and the
    # date check has nothing to complain about when there are no dates — so an
    # empty document would otherwise collect their weight for free and report a
    # middling score. That number would be worse than useless: it would read as
    # "half decent" when the real problem is that nothing parsed.
    if not _has_substance(resume):
        report.max_score = 100.0
        report.score = 0.0
        report.issues = [
            Issue(
                "content.empty",
                "blocker",
                "There is no resume content to score — no experience, projects "
                "or skills were found.",
                "If you uploaded a file, it probably did not parse: check it has "
                "a real text layer, then re-upload. Otherwise fill in your "
                "experience and skills.",
                "resume",
                100.0,
            )
        ]
        report.stats = {"experience_entries": 0, "skill_items": 0, "has_summary": False}
        return report

    lost += _check_contact(resume, issues)
    lost += _check_headings(resume, issues)
    lost += _check_layout(signals, issues)
    lost += _check_text_layer(signals, issues)
    lost += _check_dates(resume, issues)
    bullet_lost, bullet_stats = _check_bullets(resume, issues)
    lost += bullet_lost
    lost += _check_quantified(resume, issues, bullet_stats)
    lost += _check_length(resume, issues, bullet_stats)

    if job_description.strip():
        keyword_lost, coverage, matched, missing = _check_keywords(resume, job_description, issues)
        lost += keyword_lost
        report.keyword_coverage = coverage
        report.matched_keywords = matched
        report.missing_keywords = missing
    else:
        # Without a target job there is nothing to measure coverage against,
        # so the weight is excluded rather than silently awarded.
        report.max_score = 100.0 - CHECK_WEIGHTS["keywords"]

    report.issues = sorted(
        issues, key=lambda i: ({"blocker": 0, "warning": 1, "polish": 2}[i.severity], -i.weight)
    )
    raw = max(0.0, report.max_score - lost)
    report.score = round(100.0 * raw / report.max_score, 1) if report.max_score else 0.0
    report.stats = {
        **bullet_stats,
        "experience_entries": len(resume.experience),
        "skill_items": len(resume.skill_set()),
        "has_summary": bool(resume.summary.strip()),
    }
    return report


def _has_substance(resume: ResumeContent) -> bool:
    """Is there enough here to audit at all?

    Contact details alone are not a resume. We require at least one piece of
    evidence a reader could assess: a job, a project, or a skills list.
    """
    return bool(resume.experience or resume.projects or resume.skill_set())


def _check_contact(resume: ResumeContent, issues: list[Issue]) -> float:
    weight = CHECK_WEIGHTS["contact"]
    contact = resume.contact
    lost = 0.0
    if not contact.name.strip():
        lost += weight * 0.4
        issues.append(
            Issue("contact.name", "blocker", "No name on the resume.",
                  "Put your full name on the first line.", "contact", weight * 0.4)
        )
    if not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", contact.email.strip()):
        lost += weight * 0.35
        issues.append(
            Issue("contact.email", "blocker", "No parseable email address.",
                  "Add a plain-text email such as you@example.com.", "contact", weight * 0.35)
        )
    digits = re.sub(r"\D", "", contact.phone)
    if len(digits) < 7:
        lost += weight * 0.15
        issues.append(
            Issue("contact.phone", "warning", "No phone number found.",
                  "Add a phone number with country code.", "contact", weight * 0.15)
        )
    if not contact.location.strip():
        lost += weight * 0.10
        issues.append(
            Issue("contact.location", "polish", "No location given.",
                  "Add 'City, Country' — many ATS filters sort on it.",
                  "contact", weight * 0.10)
        )
    return lost


def _check_headings(resume: ResumeContent, issues: list[Issue]) -> float:
    weight = CHECK_WEIGHTS["headings"]
    lost = 0.0
    per_section = weight / 3
    if not resume.experience:
        lost += per_section
        issues.append(
            Issue("headings.experience", "blocker", "No work experience section.",
                  "Add an 'Experience' section; parsers look for it by name.",
                  "experience", per_section)
        )
    if not resume.education:
        lost += per_section * 0.6
        issues.append(
            Issue("headings.education", "warning", "No education section.",
                  "Add an 'Education' section even if brief.", "education", per_section * 0.6)
        )
    if not resume.skills:
        lost += per_section
        issues.append(
            Issue("headings.skills", "blocker", "No skills section.",
                  "Add a 'Skills' section listing technologies as plain words.",
                  "skills", per_section)
        )
    return lost


def _check_layout(signals: dict[str, Any], issues: list[Issue]) -> float:
    weight = CHECK_WEIGHTS["layout"]
    lost = 0.0
    if signals.get("has_tables"):
        lost += weight * 0.4
        issues.append(
            Issue("layout.tables", "blocker",
                  "The source file uses tables. Most parsers read table cells "
                  "out of order or drop them.",
                  "Re-render as single-column flowing text.", "layout", weight * 0.4)
        )
    if signals.get("columns", 1) and signals.get("columns", 1) > 1:
        lost += weight * 0.4
        issues.append(
            Issue("layout.columns", "blocker",
                  f"The source file looks like {signals['columns']} columns. "
                  "Parsers interleave the text.",
                  "Re-render as one column.", "layout", weight * 0.4)
        )
    if signals.get("has_images"):
        lost += weight * 0.1
        issues.append(
            Issue("layout.images", "warning",
                  "Images or logos found. Anything inside them is invisible to an ATS.",
                  "Remove decorative images; never put text in one.", "layout", weight * 0.1)
        )
    if signals.get("has_text_boxes"):
        lost += weight * 0.1
        issues.append(
            Issue("layout.textboxes", "warning",
                  "Text boxes found; their content is often skipped.",
                  "Move the text into the body.", "layout", weight * 0.1)
        )
    if signals.get("header_footer_content"):
        lost += weight * 0.1
        issues.append(
            Issue("layout.headerfooter", "warning",
                  "Content sits in a page header or footer, which parsers often ignore.",
                  "Move contact details into the body.", "layout", weight * 0.1)
        )
    return min(lost, weight)


def _check_text_layer(signals: dict[str, Any], issues: list[Issue]) -> float:
    weight = CHECK_WEIGHTS["text_layer"]
    if signals.get("text_layer") is False:
        issues.append(
            Issue("text.none", "blocker",
                  "The PDF has no text layer — it is effectively an image.",
                  "Export a real PDF from the document, do not scan or screenshot it.",
                  "file", weight)
        )
        return weight
    extracted = signals.get("extracted_chars")
    if isinstance(extracted, int) and 0 < extracted < 400:
        issues.append(
            Issue("text.sparse", "warning",
                  f"Only {extracted} characters could be extracted from the file.",
                  "Check the export; parsers will see as little as we did.",
                  "file", weight * 0.5)
        )
        return weight * 0.5
    glyphs = signals.get("sample_text") or ""
    if any(glyph in glyphs for glyph in RISKY_GLYPHS):
        issues.append(
            Issue("text.glyphs", "warning",
                  "Private-use font glyphs found; these extract as garbage.",
                  "Use a standard font and real bullet characters.", "file", weight * 0.3)
        )
        return weight * 0.3
    return 0.0


def _check_dates(resume: ResumeContent, issues: list[Issue]) -> float:
    weight = CHECK_WEIGHTS["dates"]
    sections: dict[str, list[tuple[str, str, str]]] = {
        "experience": [
            (f"experience/{index}", item.start, item.end)
            for index, item in enumerate(resume.experience)
        ],
        "education": [
            (f"education/{index}", item.start, item.end)
            for index, item in enumerate(resume.education)
        ],
    }
    entries = [entry for group in sections.values() for entry in group]
    if not entries:
        return 0.0

    bad: list[str] = []
    # Consistency is judged within a section. Year-only education dates
    # alongside month-year employment dates is a normal convention, not a
    # defect, so comparing the two would be a false positive.
    inconsistent_sections: list[str] = []

    for section, group in sections.items():
        formats: set[str] = set()
        for where, start, end in group:
            for value in (start, end):
                value = (value or "").strip()
                if not value:
                    continue
                if not _DATE_RE.match(value):
                    bad.append(f"{where}: {value!r}")
                    continue
                shape = _date_shape(value)
                # "Present" marks a current role; it is not a date format.
                if shape != "present":
                    formats.add(shape)
            if not (start or "").strip():
                bad.append(f"{where}: missing start date")
        if len(formats) > 1:
            inconsistent_sections.append(f"{section} ({', '.join(sorted(formats))})")

    lost = 0.0
    if bad:
        share = min(1.0, len(bad) / max(1, len(entries) * 2))
        lost += weight * 0.7 * share
        issues.append(
            Issue("dates.unparseable", "warning",
                  f"{len(bad)} date value(s) are not in a form parsers reliably read.",
                  "Use 'Mar 2021' or '2021-03', and 'Present' for current roles.",
                  "; ".join(bad[:4]), weight * 0.7 * share)
        )
    if inconsistent_sections:
        lost += weight * 0.3
        issues.append(
            Issue("dates.inconsistent", "polish",
                  "Mixed date formats within a section: "
                  + "; ".join(inconsistent_sections),
                  "Pick one format per section and use it throughout.",
                  "dates", weight * 0.3)
        )
    return min(lost, weight)


def _date_shape(value: str) -> str:
    lowered = value.lower()
    if lowered in ("present", "current", "now"):
        return "present"
    if re.match(r"^\d{4}$", value):
        return "YYYY"
    if re.match(r"^\d{4}-\d{1,2}$", value):
        return "YYYY-MM"
    if re.match(r"^\d{1,2}/\d{4}$", value):
        return "MM/YYYY"
    return "Mon YYYY"


def _check_bullets(resume: ResumeContent, issues: list[Issue]) -> tuple[float, dict[str, Any]]:
    weight = CHECK_WEIGHTS["bullets"]
    bullets: list[tuple[str, str]] = []
    for index, job in enumerate(resume.experience):
        for bullet_index, bullet in enumerate(job.bullets):
            bullets.append((f"experience/{index}/bullets/{bullet_index}", bullet))
    for index, project in enumerate(resume.projects):
        for bullet_index, bullet in enumerate(project.bullets):
            bullets.append((f"projects/{index}/bullets/{bullet_index}", bullet))

    stats: dict[str, Any] = {
        "bullet_count": len(bullets),
        "weak_openers": 0,
        "no_action_verb": 0,
        "overlong": 0,
        "quantified": 0,
    }
    if not bullets:
        issues.append(
            Issue("bullets.none", "blocker", "No achievement bullets at all.",
                  "Give each role 3-5 bullets in 'did X, which produced Y' form.",
                  "experience", weight)
        )
        return weight, stats

    weak_examples: list[str] = []
    no_verb_examples: list[str] = []
    long_examples: list[str] = []

    for where, bullet in bullets:
        text = bullet.strip()
        lowered = text.lower()
        if any(lowered.startswith(opener) for opener in WEAK_OPENERS):
            stats["weak_openers"] += 1
            if len(weak_examples) < 3:
                weak_examples.append(where)
        first_word = re.sub(r"[^a-z]", "", lowered.split(" ")[0] if text else "")
        if first_word and first_word not in ACTION_VERBS and not first_word.endswith("ed"):
            stats["no_action_verb"] += 1
            if len(no_verb_examples) < 3:
                no_verb_examples.append(where)
        if len(text) > 240:
            stats["overlong"] += 1
            if len(long_examples) < 3:
                long_examples.append(where)
        if _QUANT_RE.search(text):
            stats["quantified"] += 1

    total = len(bullets)
    lost = 0.0
    if stats["weak_openers"]:
        share = stats["weak_openers"] / total
        cost = weight * 0.45 * min(1.0, share * 2)
        lost += cost
        issues.append(
            Issue("bullets.weak_openers", "warning",
                  f"{stats['weak_openers']} of {total} bullets open with duty language "
                  "like 'responsible for'.",
                  "Open with what you did: 'Cut deploy time 40% by ...'.",
                  "; ".join(weak_examples), cost)
        )
    if stats["no_action_verb"]:
        share = stats["no_action_verb"] / total
        cost = weight * 0.35 * min(1.0, share * 1.5)
        lost += cost
        issues.append(
            Issue("bullets.no_action_verb", "polish",
                  f"{stats['no_action_verb']} of {total} bullets do not start with a verb.",
                  "Start each bullet with a past-tense action verb.",
                  "; ".join(no_verb_examples), cost)
        )
    if stats["overlong"]:
        cost = weight * 0.2 * min(1.0, stats["overlong"] / total * 2)
        lost += cost
        issues.append(
            Issue("bullets.overlong", "polish",
                  f"{stats['overlong']} bullet(s) run past 240 characters.",
                  "Split them; one idea per bullet.", "; ".join(long_examples), cost)
        )
    return min(lost, weight), stats


def _check_quantified(
    resume: ResumeContent, issues: list[Issue], stats: dict[str, Any]
) -> float:
    weight = CHECK_WEIGHTS["quantified"]
    total = stats.get("bullet_count", 0)
    if not total:
        return 0.0
    quantified = stats.get("quantified", 0)
    ratio = quantified / total
    stats["quantified_ratio"] = round(ratio, 3)
    if ratio >= 0.4:
        return 0.0
    cost = weight * min(1.0, (0.4 - ratio) / 0.4)
    issues.append(
        Issue("bullets.unquantified", "warning",
              f"Only {quantified} of {total} bullets carry a number "
              f"({ratio:.0%}; aim for 40%+).",
              "Add the size of the result: percentage, money, latency, scale, headcount.",
              "experience", cost)
    )
    return cost


def _check_length(
    resume: ResumeContent, issues: list[Issue], stats: dict[str, Any]
) -> float:
    weight = CHECK_WEIGHTS["length"]
    words = len(resume.all_text().split())
    stats["word_count"] = words
    if words < 250:
        issues.append(
            Issue("length.thin", "warning",
                  f"Only ~{words} words of content; reviewers read this as thin.",
                  "Expand each recent role to 3-5 substantive bullets.", "resume", weight * 0.7)
        )
        return weight * 0.7
    if words > 1400:
        issues.append(
            Issue("length.bloated", "polish",
                  f"~{words} words is long enough to bury your best material.",
                  "Trim older roles to one or two lines each.", "resume", weight * 0.5)
        )
        return weight * 0.5
    return 0.0


def _check_keywords(
    resume: ResumeContent, job_description: str, issues: list[Issue]
) -> tuple[float, float, list[str], list[str]]:
    weight = CHECK_WEIGHTS["keywords"]
    wanted = extract_keywords(job_description, limit=35)
    if not wanted:
        return 0.0, 1.0, [], []

    haystack = resume.all_text().lower()
    matched = [term for term in wanted if _term_present(term, haystack)]
    missing = [term for term in wanted if term not in matched]
    coverage = len(matched) / len(wanted)

    cost = 0.0
    if coverage < 0.75:
        cost = weight * min(1.0, (0.75 - coverage) / 0.75)
        severity = "blocker" if coverage < 0.4 else "warning"
        issues.append(
            Issue("keywords.coverage", severity,
                  f"The resume covers {coverage:.0%} of the job's key terms.",
                  "Where these are genuinely true of you, use the job's own wording: "
                  + ", ".join(missing[:8]),
                  "keywords", cost)
        )
    return cost, round(coverage, 3), matched, missing


def _term_present(term: str, haystack: str) -> bool:
    if term in haystack:
        return True
    # "node.js" vs "nodejs", "ci/cd" vs "cicd"
    squashed = re.sub(r"[^a-z0-9]", "", term)
    return bool(squashed) and squashed in re.sub(r"[^a-z0-9]", "", haystack)


def extract_keywords(text: str, limit: int = 35) -> list[str]:
    """Pull the terms an ATS would index from a job description.

    Frequency-ranked single words plus two-word phrases, stopwords removed.
    Cheap on purpose: this runs over every job before any Claude call.
    """
    lowered = text.lower()
    words: list[str] = []
    for token in _WORD_RE.findall(lowered):
        # Keep "node.js", "ci/cd", "c++" and "c#"; drop sentence punctuation
        # that would otherwise make "required." a keyword distinct from
        # "required".
        word = token.rstrip("./-")
        if len(word) <= 2 or word.isdigit() or word in STOPWORDS:
            continue
        words.append(word)
    if not words:
        return []

    unigrams: dict[str, int] = {}
    for word in words:
        unigrams[word] = unigrams.get(word, 0) + 1
    bigrams: dict[str, int] = {}
    for first, second in zip(words, words[1:]):
        phrase = f"{first} {second}"
        bigrams[phrase] = bigrams.get(phrase, 0) + 1

    # Single words come first: they are what ATS keyword matchers index, and a
    # phrase must never crowd out its own parts.
    single_budget = max(1, int(limit * 0.7))
    ranked_singles = sorted(unigrams.items(), key=lambda kv: (-kv[1], kv[0]))
    out: list[str] = [term for term, _ in ranked_singles[:single_budget]]
    seen = set(out)

    # Then recurring phrases, which carry meaning their words do not
    # ("machine learning", "incident response").
    ranked_phrases = sorted(
        ((phrase, count) for phrase, count in bigrams.items() if count >= 2),
        key=lambda kv: (-kv[1], kv[0]),
    )
    for phrase, _ in ranked_phrases:
        if len(out) >= limit:
            break
        if phrase in seen:
            continue
        out.append(phrase)
        seen.add(phrase)
    return out[:limit]


def keyword_overlap(resume_text: str, keywords: Iterable[str]) -> float:
    terms = list(keywords)
    if not terms:
        return 1.0
    haystack = resume_text.lower()
    hits = sum(1 for term in terms if _term_present(term, haystack))
    return hits / len(terms)
