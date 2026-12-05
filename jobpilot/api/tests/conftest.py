"""Shared fixtures.

These tests cover the deterministic half of the platform: scoring, patching,
parsing and sanitising. Nothing here calls Claude or touches Postgres, so the
suite runs in a second and can gate every commit.
"""

from __future__ import annotations

import pytest

from jobpilot.models import (
    Certification,
    Contact,
    EducationItem,
    ExperienceItem,
    Preferences,
    ProjectItem,
    ResumeContent,
    SkillGroup,
)


@pytest.fixture
def resume() -> ResumeContent:
    """A clean, realistic resume that should score well."""
    return ResumeContent(
        contact=Contact(
            name="Asha Rao",
            email="asha@example.com",
            phone="+91 98765 43210",
            location="Bengaluru, India",
            links=["https://github.com/example"],
        ),
        headline="Senior Backend Engineer — payments and platform",
        summary=(
            "Backend engineer with eight years building payment systems at "
            "scale. I own services end to end, from schema to on-call."
        ),
        experience=[
            ExperienceItem(
                company="Northwind Payments",
                title="Senior Backend Engineer",
                location="Bengaluru, India",
                start="Mar 2021",
                end="Present",
                bullets=[
                    "Rebuilt the settlement pipeline in Python, cutting end-of-day "
                    "reconciliation from 4 hours to 18 minutes.",
                    "Led the migration of 40 services to Kubernetes with no "
                    "customer-visible downtime.",
                    "Reduced payment failure rate from 2.1% to 0.4% by adding "
                    "idempotent retries across three providers.",
                ],
                tech=["Python", "PostgreSQL", "Kubernetes", "Kafka"],
            ),
            ExperienceItem(
                company="Tillmore",
                title="Backend Engineer",
                location="Pune, India",
                start="Jul 2017",
                end="Feb 2021",
                bullets=[
                    "Built the merchant onboarding API serving 12,000 requests "
                    "per minute at peak.",
                    "Cut p99 latency by 60% by replacing per-request joins with "
                    "a denormalised read model.",
                ],
                tech=["Python", "Django", "Redis"],
            ),
        ],
        education=[
            EducationItem(
                school="BITS Pilani",
                degree="B.E.",
                field="Computer Science",
                start="2013",
                end="2017",
            )
        ],
        skills=[
            SkillGroup(group="Languages", items=["Python", "Go", "SQL"]),
            SkillGroup(
                group="Infrastructure",
                items=["Kubernetes", "Docker", "Terraform", "AWS"],
            ),
        ],
        projects=[
            ProjectItem(
                name="ledgerdiff",
                description="Open-source double-entry ledger reconciler.",
                bullets=["Used by three fintechs in production."],
                tech=["Go"],
            )
        ],
        certifications=[
            Certification(name="CKA", issuer="CNCF", year="2022"),
        ],
    )


@pytest.fixture
def prefs() -> Preferences:
    return Preferences(
        titles=["Senior Backend Engineer", "Staff Engineer", "Platform Engineer"],
        seniority="senior",
        locations=["Bengaluru", "Remote"],
        remote_only=False,
        hybrid_ok=True,
        min_salary=4_000_000,
        salary_currency="INR",
        must_have_skills=["Python", "PostgreSQL"],
        nice_to_have_skills=["Kubernetes", "Kafka"],
        exclude_keywords=["unpaid", "commission only"],
        exclude_companies=["Acme Scams Ltd"],
        visa_status="Indian citizen",
    )
