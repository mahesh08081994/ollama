"""Domain models and API payloads.

The resume structure here is the canonical form. Everything else — parsing an
upload, proposing a change, scoring ATS friendliness, rendering a PDF,
filling a form — reads and writes this shape.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contact(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    links: list[str] = Field(default_factory=list)


class ExperienceItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    company: str = ""
    title: str = ""
    location: str = ""
    start: str = ""          # "2021-03" or "Mar 2021"
    end: str = ""            # "" or "Present"
    bullets: list[str] = Field(default_factory=list)
    tech: list[str] = Field(default_factory=list)


class EducationItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    school: str = ""
    degree: str = ""
    field: str = ""
    start: str = ""
    end: str = ""
    detail: str = ""


class SkillGroup(BaseModel):
    model_config = ConfigDict(extra="allow")

    group: str = ""
    items: list[str] = Field(default_factory=list)


class ProjectItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = ""
    description: str = ""
    bullets: list[str] = Field(default_factory=list)
    tech: list[str] = Field(default_factory=list)
    url: str = ""


class Certification(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = ""
    issuer: str = ""
    year: str = ""


class ResumeContent(BaseModel):
    """The canonical resume."""

    model_config = ConfigDict(extra="allow")

    contact: Contact = Field(default_factory=Contact)
    headline: str = ""
    summary: str = ""
    experience: list[ExperienceItem] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)

    def all_text(self) -> str:
        """Flatten for keyword coverage and prompt context."""
        parts: list[str] = [self.headline, self.summary]
        for job in self.experience:
            parts += [job.title, job.company, job.location, *job.bullets, *job.tech]
        for school in self.education:
            parts += [school.school, school.degree, school.field, school.detail]
        for group in self.skills:
            parts += [group.group, *group.items]
        for project in self.projects:
            parts += [project.name, project.description, *project.bullets, *project.tech]
        for cert in self.certifications:
            parts += [cert.name, cert.issuer]
        return "\n".join(part for part in parts if part)

    def skill_set(self) -> set[str]:
        out: set[str] = set()
        for group in self.skills:
            out.update(item.strip().lower() for item in group.items if item.strip())
        for job in self.experience:
            out.update(item.strip().lower() for item in job.tech if item.strip())
        for project in self.projects:
            out.update(item.strip().lower() for item in project.tech if item.strip())
        return out


# --- API payloads -----------------------------------------------------------


class Preferences(BaseModel):
    """What the user is looking for. Drives the prefilter and the scouts."""

    model_config = ConfigDict(extra="allow")

    titles: list[str] = Field(default_factory=list)
    seniority: str = ""
    locations: list[str] = Field(default_factory=list)
    remote_only: bool = False
    hybrid_ok: bool = True
    relocate_ok: bool = False
    min_salary: float | None = None
    salary_currency: str = ""
    must_have_skills: list[str] = Field(default_factory=list)
    nice_to_have_skills: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    exclude_companies: list[str] = Field(default_factory=list)
    visa_status: str = ""
    needs_sponsorship: bool = False
    adzuna_country: str = "gb"
    notes: str = ""


class StartRunRequest(BaseModel):
    pipeline: Literal["discover", "resume", "apply"]
    params: dict[str, Any] = Field(default_factory=dict)


class RunSummary(BaseModel):
    id: str
    pipeline: str
    status: str
    phase: str = ""
    progress: float = 0
    error: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict[str, Any] = Field(default_factory=dict)


class SuggestionDecision(BaseModel):
    ids: list[str]
    decision: Literal["approved", "rejected"]
    note: str = ""


class ApprovalDecision(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str = ""
    # For a shortlist approval: which jobs the user actually picked.
    selected_ids: list[str] = Field(default_factory=list)


class ChatRequest(BaseModel):
    thread_id: str | None = None
    message: str
    # Optional job/run the question is about, so the agents get context.
    context: dict[str, Any] = Field(default_factory=dict)


class AnswerUpsert(BaseModel):
    question_key: str
    question_text: str = ""
    answer: str = ""
    kind: str = "text"
