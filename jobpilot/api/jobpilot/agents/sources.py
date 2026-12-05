"""Live job sources.

Two families:

  * **Company boards** — Greenhouse, Lever, Ashby, SmartRecruiters and
    Workable publish a company's openings as JSON with no auth and no
    scraping. These are also the boards whose application forms need no
    account, which is what makes the auto-apply pipeline possible at all.
    Driven by COMPANY_BOARDS, e.g. "greenhouse:stripe,lever:netflix".

  * **Aggregators** — Remotive, Arbeitnow, Himalayas, Jobicy and The Muse are
    open; Adzuna, Jooble and USAJobs need free credentials.

Deliberately absent: LinkedIn, Indeed, Glassdoor, Naukri. They forbid
automated access, and an account that does it gets banned. See
jobpilot/docs/LIMITS.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from ..config import Settings

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{3,}")
_ENTITIES = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&#39;": "'",
    "&apos;": "'",
    "&nbsp;": " ",
    "&mdash;": "—",
    "&ndash;": "–",
    "&rsquo;": "’",
    "&lsquo;": "‘",
    "&hellip;": "…",
}

MAX_DESCRIPTION_CHARS = 20_000


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.replace("</p>", "\n\n").replace("<br>", "\n").replace("<br/>", "\n")
    text = text.replace("<br />", "\n").replace("</li>", "\n").replace("<li>", "• ")
    text = _TAG_RE.sub(" ", text)
    for entity, char in _ENTITIES.items():
        text = text.replace(entity, char)
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n\n", text)
    return text.strip()[:MAX_DESCRIPTION_CHARS]


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            parsed = datetime.fromisoformat(text) if fmt is None else datetime.strptime(text, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _looks_remote(*values: str | None) -> bool | None:
    blob = " ".join(v for v in values if v).lower()
    if not blob:
        return None
    if any(word in blob for word in ("remote", "anywhere", "work from home", "distributed")):
        if "hybrid" in blob:
            return False
        return True
    if any(word in blob for word in ("on-site", "onsite", "in office", "hybrid")):
        return False
    return None


@dataclass
class RawJob:
    source: str
    title: str
    url: str
    source_job_id: str = ""
    company: str = ""
    location: str = ""
    remote: bool | None = None
    employment_type: str = ""
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str = ""
    description: str = ""
    apply_url: str = ""
    ats_vendor: str = "unknown"
    posted_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        """Dedupe key: the same role seen twice is one job.

        Company + title + the city part of the location. Salary, posting id
        and description are deliberately excluded so a repost or a
        cross-listing collapses into the existing row.
        """
        city = (self.location or "").split(",")[0]
        basis = f"{_norm(self.company)}|{_norm(self.title)}|{_norm(city)}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:40]


FetchFn = Callable[[httpx.AsyncClient, Settings, dict[str, Any]], Awaitable[list[RawJob]]]


@dataclass
class Source:
    name: str
    label: str
    fetch: FetchFn
    # Settings attributes that must be non-empty for this source to run.
    requires: tuple[str, ...] = ()
    # True for sources driven by COMPANY_BOARDS entries rather than a query.
    board_driven: bool = False
    notes: str = ""

    def available(self, settings: Settings) -> tuple[bool, str]:
        missing = [name for name in self.requires if not getattr(settings, name, "")]
        if missing:
            return False, "missing config: " + ", ".join(missing)
        if self.board_driven and not [
            entry for entry in settings.company_boards if entry.startswith(f"{self.name}:")
        ]:
            return False, f"no COMPANY_BOARDS entries for {self.name}"
        return True, ""


def _board_slugs(settings: Settings, source: str) -> list[str]:
    slugs = []
    for entry in settings.company_boards:
        prefix, _, slug = entry.partition(":")
        if prefix.strip().lower() == source and slug.strip():
            slugs.append(slug.strip())
    return slugs


async def _get_json(
    client: httpx.AsyncClient, url: str, **kwargs: Any
) -> Any:
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response.json()


# --- company boards ---------------------------------------------------------


async def fetch_greenhouse(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for slug in _board_slugs(settings, "greenhouse"):
        data = await _get_json(
            client,
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
            params={"content": "true"},
        )
        company = (data.get("meta") or {}).get("name") or slug
        for item in data.get("jobs") or []:
            location = (item.get("location") or {}).get("name") or ""
            jobs.append(
                RawJob(
                    source="greenhouse",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("title") or "",
                    company=company,
                    location=location,
                    remote=_looks_remote(location, item.get("title")),
                    description=html_to_text(item.get("content")),
                    url=item.get("absolute_url") or "",
                    apply_url=item.get("absolute_url") or "",
                    ats_vendor="greenhouse",
                    posted_at=_parse_dt(item.get("updated_at") or item.get("first_published")),
                    raw={"board": slug, "departments": item.get("departments")},
                )
            )
    return jobs


async def fetch_lever(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for slug in _board_slugs(settings, "lever"):
        data = await _get_json(
            client, f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}
        )
        for item in data or []:
            categories = item.get("categories") or {}
            location = categories.get("location") or ""
            description = html_to_text(item.get("descriptionPlain") or item.get("description"))
            for section in item.get("lists") or []:
                description += "\n\n" + (section.get("text") or "") + "\n" + html_to_text(
                    section.get("content")
                )
            jobs.append(
                RawJob(
                    source="lever",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("text") or "",
                    company=slug,
                    location=location,
                    remote=_looks_remote(location, categories.get("commitment")),
                    employment_type=categories.get("commitment") or "",
                    description=description.strip()[:MAX_DESCRIPTION_CHARS],
                    url=item.get("hostedUrl") or "",
                    apply_url=item.get("applyUrl") or item.get("hostedUrl") or "",
                    ats_vendor="lever",
                    posted_at=_parse_dt(item.get("createdAt")),
                    raw={"board": slug, "team": categories.get("team")},
                )
            )
    return jobs


async def fetch_ashby(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for slug in _board_slugs(settings, "ashby"):
        data = await _get_json(
            client,
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
            params={"includeCompensation": "true"},
        )
        for item in data.get("jobs") or []:
            comp = item.get("compensation") or {}
            summary = (comp.get("summaryComponents") or [{}])[0] if comp else {}
            jobs.append(
                RawJob(
                    source="ashby",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("title") or "",
                    company=(data.get("organizationName") or slug),
                    location=item.get("location") or "",
                    remote=item.get("isRemote")
                    if item.get("isRemote") is not None
                    else _looks_remote(item.get("location")),
                    employment_type=item.get("employmentType") or "",
                    salary_min=_num(summary.get("minValue")),
                    salary_max=_num(summary.get("maxValue")),
                    salary_currency=summary.get("currencyCode") or "",
                    description=html_to_text(
                        item.get("descriptionHtml") or item.get("descriptionPlain")
                    ),
                    url=item.get("jobUrl") or "",
                    apply_url=item.get("applyUrl") or item.get("jobUrl") or "",
                    ats_vendor="ashby",
                    posted_at=_parse_dt(item.get("publishedAt")),
                    raw={"board": slug, "team": item.get("team")},
                )
            )
    return jobs


async def fetch_smartrecruiters(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for slug in _board_slugs(settings, "smartrecruiters"):
        data = await _get_json(
            client,
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
            params={"limit": 100},
        )
        for item in data.get("content") or []:
            location = item.get("location") or {}
            location_text = ", ".join(
                part
                for part in (location.get("city"), location.get("region"), location.get("country"))
                if part
            )
            jobs.append(
                RawJob(
                    source="smartrecruiters",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("name") or "",
                    company=(item.get("company") or {}).get("name") or slug,
                    location=location_text,
                    remote=location.get("remote"),
                    employment_type=(item.get("typeOfEmployment") or {}).get("label") or "",
                    description="",  # fetched lazily; the list endpoint omits it
                    url=item.get("ref")
                    or f"https://jobs.smartrecruiters.com/{slug}/{item.get('id')}",
                    apply_url=f"https://jobs.smartrecruiters.com/{slug}/{item.get('id')}",
                    ats_vendor="smartrecruiters",
                    posted_at=_parse_dt(item.get("releasedDate")),
                    raw={"board": slug},
                )
            )
    return jobs


async def fetch_workable(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for slug in _board_slugs(settings, "workable"):
        data = await _get_json(
            client,
            f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
            params={"details": "true"},
        )
        company = (data.get("name") or slug)
        for item in data.get("jobs") or []:
            location = ", ".join(
                part for part in (item.get("city"), item.get("state"), item.get("country")) if part
            )
            jobs.append(
                RawJob(
                    source="workable",
                    source_job_id=str(item.get("shortcode") or ""),
                    title=item.get("title") or "",
                    company=company,
                    location=location,
                    remote=_looks_remote(location, item.get("telecommuting") and "remote"),
                    employment_type=item.get("employment_type") or "",
                    description=html_to_text(item.get("description")),
                    url=item.get("url") or item.get("application_url") or "",
                    apply_url=item.get("application_url") or item.get("url") or "",
                    ats_vendor="workable",
                    posted_at=_parse_dt(item.get("published_on")),
                    raw={"board": slug},
                )
            )
    return jobs


# --- aggregators ------------------------------------------------------------


async def fetch_remotive(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for term in _terms(query):
        data = await _get_json(
            client,
            "https://remotive.com/api/remote-jobs",
            params={"search": term, "limit": 60},
        )
        for item in data.get("jobs") or []:
            jobs.append(
                RawJob(
                    source="remotive",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("title") or "",
                    company=item.get("company_name") or "",
                    location=item.get("candidate_required_location") or "Remote",
                    remote=True,
                    employment_type=item.get("job_type") or "",
                    description=html_to_text(item.get("description")),
                    url=item.get("url") or "",
                    apply_url=item.get("url") or "",
                    ats_vendor="unknown",
                    posted_at=_parse_dt(item.get("publication_date")),
                    raw={"term": term, "category": item.get("category")},
                )
            )
    return jobs


async def fetch_arbeitnow(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for page in (1, 2):
        data = await _get_json(
            client, "https://www.arbeitnow.com/api/job-board-api", params={"page": page}
        )
        for item in data.get("data") or []:
            jobs.append(
                RawJob(
                    source="arbeitnow",
                    source_job_id=str(item.get("slug") or ""),
                    title=item.get("title") or "",
                    company=item.get("company_name") or "",
                    location=item.get("location") or "",
                    remote=bool(item.get("remote")),
                    employment_type=", ".join(item.get("job_types") or []),
                    description=html_to_text(item.get("description")),
                    url=item.get("url") or "",
                    apply_url=item.get("url") or "",
                    ats_vendor="unknown",
                    posted_at=_parse_dt(item.get("created_at")),
                    raw={"tags": item.get("tags")},
                )
            )
        if not (data.get("links") or {}).get("next"):
            break
    return jobs


async def fetch_himalayas(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    data = await _get_json(
        client, "https://himalayas.app/jobs/api", params={"limit": 100}
    )
    jobs: list[RawJob] = []
    for item in data.get("jobs") or []:
        jobs.append(
            RawJob(
                source="himalayas",
                source_job_id=str(item.get("guid") or item.get("id") or ""),
                title=item.get("title") or "",
                company=item.get("companyName") or "",
                location=", ".join(item.get("locationRestrictions") or []) or "Remote",
                remote=True,
                employment_type=item.get("employmentType") or "",
                salary_min=_num(item.get("minSalary")),
                salary_max=_num(item.get("maxSalary")),
                salary_currency=item.get("salaryCurrency") or "",
                description=html_to_text(item.get("description")),
                url=item.get("applicationLink") or item.get("url") or "",
                apply_url=item.get("applicationLink") or "",
                ats_vendor="unknown",
                posted_at=_parse_dt(item.get("pubDate")),
                raw={"categories": item.get("categories")},
            )
        )
    return jobs


async def fetch_jobicy(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    data = await _get_json(
        client, "https://jobicy.com/api/v2/remote-jobs", params={"count": 50}
    )
    jobs: list[RawJob] = []
    for item in data.get("jobs") or []:
        jobs.append(
            RawJob(
                source="jobicy",
                source_job_id=str(item.get("id") or ""),
                title=item.get("jobTitle") or "",
                company=item.get("companyName") or "",
                location=item.get("jobGeo") or "Remote",
                remote=True,
                employment_type=", ".join(item.get("jobType") or []),
                salary_min=_num(item.get("annualSalaryMin")),
                salary_max=_num(item.get("annualSalaryMax")),
                salary_currency=item.get("salaryCurrency") or "",
                description=html_to_text(item.get("jobDescription")),
                url=item.get("url") or "",
                apply_url=item.get("url") or "",
                ats_vendor="unknown",
                posted_at=_parse_dt(item.get("pubDate")),
                raw={"industry": item.get("jobIndustry")},
            )
        )
    return jobs


async def fetch_themuse(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    # Pages are 1-based. Page 0 is a 404, which read as "the source is down"
    # rather than "the request was wrong".
    for page in (1, 2):
        data = await _get_json(
            client,
            "https://www.themuse.com/api/public/jobs",
            params={
                "page": page,
                "descending": "true",
                "api_key": settings.themuse_api_key,
            },
        )
        for item in data.get("results") or []:
            locations = ", ".join(loc.get("name", "") for loc in item.get("locations") or [])
            jobs.append(
                RawJob(
                    source="themuse",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("name") or "",
                    company=(item.get("company") or {}).get("name") or "",
                    location=locations,
                    remote=_looks_remote(locations),
                    employment_type=", ".join(
                        level.get("name", "") for level in item.get("levels") or []
                    ),
                    description=html_to_text(item.get("contents")),
                    url=(item.get("refs") or {}).get("landing_page") or "",
                    apply_url=(item.get("refs") or {}).get("landing_page") or "",
                    ats_vendor="unknown",
                    posted_at=_parse_dt(item.get("publication_date")),
                    raw={"categories": item.get("categories")},
                )
            )
    return jobs


async def fetch_adzuna(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    country = (query.get("adzuna_country") or "gb").lower()
    jobs: list[RawJob] = []
    for term in _terms(query):
        data = await _get_json(
            client,
            f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",
            params={
                "app_id": settings.adzuna_app_id,
                "app_key": settings.adzuna_app_key,
                "what": term,
                "results_per_page": 50,
                "content-type": "application/json",
                **({"where": query["location"]} if query.get("location") else {}),
            },
        )
        for item in data.get("results") or []:
            jobs.append(
                RawJob(
                    source="adzuna",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("title") or "",
                    company=(item.get("company") or {}).get("display_name") or "",
                    location=(item.get("location") or {}).get("display_name") or "",
                    remote=_looks_remote(
                        (item.get("location") or {}).get("display_name"), item.get("title")
                    ),
                    employment_type=item.get("contract_time") or "",
                    salary_min=_num(item.get("salary_min")),
                    salary_max=_num(item.get("salary_max")),
                    salary_currency=_adzuna_currency(country),
                    description=html_to_text(item.get("description")),
                    url=item.get("redirect_url") or "",
                    apply_url=item.get("redirect_url") or "",
                    ats_vendor="unknown",
                    posted_at=_parse_dt(item.get("created")),
                    raw={"term": term, "category": item.get("category")},
                )
            )
    return jobs


async def fetch_jooble(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    jobs: list[RawJob] = []
    for term in _terms(query):
        response = await client.post(
            f"https://jooble.org/api/{settings.jooble_api_key}",
            json={"keywords": term, "location": query.get("location") or ""},
        )
        response.raise_for_status()
        data = response.json()
        for item in data.get("jobs") or []:
            jobs.append(
                RawJob(
                    source="jooble",
                    source_job_id=str(item.get("id") or ""),
                    title=item.get("title") or "",
                    company=item.get("company") or "",
                    location=item.get("location") or "",
                    remote=_looks_remote(item.get("location"), item.get("title")),
                    employment_type=item.get("type") or "",
                    description=html_to_text(item.get("snippet")),
                    url=item.get("link") or "",
                    apply_url=item.get("link") or "",
                    ats_vendor="unknown",
                    posted_at=_parse_dt(item.get("updated")),
                    raw={"term": term, "salary": item.get("salary")},
                )
            )
    return jobs


async def fetch_usajobs(
    client: httpx.AsyncClient, settings: Settings, query: dict[str, Any]
) -> list[RawJob]:
    headers = {
        "Host": "data.usajobs.gov",
        "User-Agent": settings.usajobs_email,
        "Authorization-Key": settings.usajobs_api_key,
    }
    jobs: list[RawJob] = []
    for term in _terms(query):
        data = await _get_json(
            client,
            "https://data.usajobs.gov/api/search",
            params={"Keyword": term, "ResultsPerPage": 50},
            headers=headers,
        )
        items = ((data.get("SearchResult") or {}).get("SearchResultItems")) or []
        for entry in items:
            item = entry.get("MatchedObjectDescriptor") or {}
            pay = (item.get("PositionRemuneration") or [{}])[0]
            locations = ", ".join(
                loc.get("LocationName", "") for loc in item.get("PositionLocation") or []
            )
            jobs.append(
                RawJob(
                    source="usajobs",
                    source_job_id=str(entry.get("MatchedObjectId") or ""),
                    title=item.get("PositionTitle") or "",
                    company=(item.get("OrganizationName") or ""),
                    location=locations,
                    remote=_looks_remote(locations),
                    employment_type=", ".join(
                        schedule.get("Name", "")
                        for schedule in item.get("PositionSchedule") or []
                    ),
                    salary_min=_num(pay.get("MinimumRange")),
                    salary_max=_num(pay.get("MaximumRange")),
                    salary_currency=pay.get("CurrencyCode") or "USD",
                    description=html_to_text(
                        (item.get("UserArea") or {}).get("Details", {}).get("JobSummary")
                        or item.get("QualificationSummary")
                    ),
                    url=item.get("PositionURI") or "",
                    apply_url=(item.get("ApplyURI") or [""])[0],
                    ats_vendor="usajobs",
                    posted_at=_parse_dt(item.get("PublicationStartDate")),
                    raw={"term": term},
                )
            )
    return jobs


def _terms(query: dict[str, Any]) -> list[str]:
    terms = [t for t in (query.get("titles") or []) if t]
    return terms[:4] or ["software engineer"]


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _adzuna_currency(country: str) -> str:
    return {
        "gb": "GBP",
        "us": "USD",
        "in": "INR",
        "au": "AUD",
        "ca": "CAD",
        "de": "EUR",
        "fr": "EUR",
        "nl": "EUR",
        "sg": "SGD",
        "za": "ZAR",
    }.get(country, "")


REGISTRY: dict[str, Source] = {
    source.name: source
    for source in (
        Source("greenhouse", "Greenhouse boards", fetch_greenhouse, board_driven=True,
               notes="Auto-apply capable"),
        Source("lever", "Lever boards", fetch_lever, board_driven=True,
               notes="Auto-apply capable"),
        Source("ashby", "Ashby boards", fetch_ashby, board_driven=True,
               notes="Auto-apply capable"),
        Source("smartrecruiters", "SmartRecruiters boards", fetch_smartrecruiters,
               board_driven=True, notes="Auto-apply capable"),
        Source("workable", "Workable boards", fetch_workable, board_driven=True,
               notes="Auto-apply capable"),
        Source("remotive", "Remotive", fetch_remotive),
        Source("arbeitnow", "Arbeitnow", fetch_arbeitnow),
        Source("himalayas", "Himalayas", fetch_himalayas),
        Source("jobicy", "Jobicy", fetch_jobicy),
        Source("themuse", "The Muse", fetch_themuse,
               requires=("themuse_api_key",),
               notes="Needs a free key from themuse.com/developers/api/v2; "
                     "an unkeyed client is refused with 403."),
        Source("adzuna", "Adzuna", fetch_adzuna,
               requires=("adzuna_app_id", "adzuna_app_key")),
        Source("jooble", "Jooble", fetch_jooble, requires=("jooble_api_key",)),
        Source("usajobs", "USAJobs", fetch_usajobs,
               requires=("usajobs_email", "usajobs_api_key")),
    )
}

# Sources on by default when ENABLED_SOURCES is unset: everything that works
# with no credentials at all.
DEFAULT_SOURCES = (
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "remotive",
    "arbeitnow",
    "himalayas",
    "jobicy",
)


def active_sources(settings: Settings) -> tuple[list[Source], list[tuple[str, str]]]:
    """Split the registry into what will run and what is skipped (with reasons)."""
    names = settings.enabled_sources or list(DEFAULT_SOURCES)
    runnable: list[Source] = []
    skipped: list[tuple[str, str]] = []
    for name in names:
        source = REGISTRY.get(name)
        if source is None:
            skipped.append((name, "unknown source"))
            continue
        ok, reason = source.available(settings)
        if ok:
            runnable.append(source)
        else:
            skipped.append((name, reason))
    return runnable, skipped


@dataclass
class SourceOutcome:
    source: str
    jobs: list[RawJob] = field(default_factory=list)
    error: str = ""
    duration_ms: int = 0


async def fetch_all(
    settings: Settings,
    query: dict[str, Any],
    sources: list[Source] | None = None,
    *,
    on_done: Callable[[SourceOutcome], Awaitable[None]] | None = None,
) -> list[SourceOutcome]:
    """Fan out across sources concurrently; one failure never sinks the rest."""
    if sources is None:
        sources, _ = active_sources(settings)
    semaphore = asyncio.Semaphore(settings.source_fetch_concurrency)
    headers = {"User-Agent": settings.http_user_agent, "Accept": "application/json"}

    async with httpx.AsyncClient(
        timeout=settings.http_timeout_s, headers=headers, follow_redirects=True
    ) as client:

        async def run(source: Source) -> SourceOutcome:
            loop = asyncio.get_running_loop()
            started = loop.time()
            outcome = SourceOutcome(source=source.name)
            async with semaphore:
                try:
                    outcome.jobs = [
                        job for job in await source.fetch(client, settings, query) if job.title
                    ]
                except httpx.HTTPStatusError as exc:
                    outcome.error = f"HTTP {exc.response.status_code}"
                except httpx.HTTPError as exc:
                    outcome.error = f"network error: {type(exc).__name__}"
                except Exception as exc:  # noqa: BLE001 - one bad source must not stop a run
                    outcome.error = f"{type(exc).__name__}: {exc}"[:200]
            outcome.duration_ms = int((loop.time() - started) * 1000)
            if on_done is not None:
                await on_done(outcome)
            return outcome

        return list(await asyncio.gather(*(run(source) for source in sources)))


def dedupe(jobs: list[RawJob]) -> list[RawJob]:
    """Collapse duplicates, preferring the entry with the richest description."""
    best: dict[str, RawJob] = {}
    for job in jobs:
        key = job.fingerprint()
        incumbent = best.get(key)
        if incumbent is None:
            best[key] = job
            continue
        # Prefer a job that can be auto-applied to, then the longer description.
        incumbent_score = (
            incumbent.ats_vendor != "unknown",
            len(incumbent.description),
        )
        challenger_score = (job.ats_vendor != "unknown", len(job.description))
        if challenger_score > incumbent_score:
            best[key] = job
    return list(best.values())
