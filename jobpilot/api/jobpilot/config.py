"""Central configuration.

Every knob the platform has lives here and is driven by environment
variables, so switching Claude access mode, job sources or target roles
never requires a code change.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

GatewayMode = Literal["cli", "api"]

# --- Models -----------------------------------------------------------------
# Claude Opus 5.5 is the default for every agent. Per-agent overrides let you
# move bulk/high-volume agents to a cheaper model if you choose to; that is a
# cost decision for the operator, not a default we make for you.
DEFAULT_MODEL = "claude-opus-5-5"

# Effort is the quality/spend dial on Opus 5.5 (its own default is "medium").
# We set it explicitly per agent so behaviour is never implicit.
AGENT_EFFORT: dict[str, str] = {
    "profile": "high",
    "matcher": "medium",
    "recruiter_sim": "high",
    "critic": "high",
    "resume_parser": "low",
    "history_miner": "medium",
    "resume_writer": "high",
    "ats_auditor": "medium",
    "tailor": "high",
    "planner": "medium",
    "form_agent": "high",
    "chat": "high",
}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = _env(name)
    if not raw:
        return list(default or [])
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass(frozen=True)
class GatewaySettings:
    """How the platform talks to Claude.

    mode="cli"  -> drives the Claude Code CLI in headless mode, authenticated
                   with a long-lived token from `claude setup-token`. This is
                   the path that runs on a Claude subscription.
    mode="api"  -> the Anthropic SDK with an API key (pay per token).

    Read jobpilot/docs/LIMITS.md before relying on "cli" in production: the
    subscription terms are stricter about automated use than interactive use,
    and subscription usage limits roll every 5 hours.
    """

    mode: GatewayMode = "cli"
    model: str = DEFAULT_MODEL
    # Hard ceiling on concurrent Claude calls. Keeps a Start click from
    # burning a whole usage window in one burst.
    max_concurrency: int = 3
    # Rolling token budget: the platform refuses to start new Claude work once
    # the window is spent, rather than failing halfway through a run.
    budget_window_hours: int = 5
    budget_tokens_per_window: int = 2_000_000
    # Non-streaming calls stay under the SDK HTTP timeout; streaming calls get
    # room to breathe.
    max_tokens: int = 16_000
    max_tokens_streaming: int = 64_000
    request_timeout_s: float = 600.0
    # A failure that arrives this late was cut off in flight, not answered.
    # Retrying it is pointless — see gateway.base.CallTooLong. Measured
    # ceilings: 183s through the dev sandbox's proxy, 240s on Azure
    # Container Apps ingress by default. 120 sits below both, and no
    # healthy call in this app has ever taken that long.
    cutoff_after_s: float = 120.0

    # --- api mode ---
    api_key: str = ""
    # Opus 5.5 can decline a request on safety grounds (stop_reason="refusal").
    # Server-side fallback re-runs it on another model inside the same call.
    enable_refusal_fallback: bool = True

    # --- cli mode ---
    cli_binary: str = "claude"
    cli_oauth_token: str = ""
    cli_model_alias: str = "opus"
    cli_workdir: str = "/tmp/jobpilot-cli"
    cli_extra_args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Settings:
    env: str = "dev"
    database_url: str = ""
    # Single-user by default. Every table still carries user_id, so turning on
    # multi-user later is a config + auth change, not a migration of intent.
    single_user_id: str = "00000000-0000-0000-0000-000000000001"
    single_user_email: str = ""
    require_auth: bool = False

    storage_backend: str = "local"  # local | azure
    storage_local_dir: str = "/data/jobpilot"
    storage_account_url: str = ""
    storage_container: str = "jobpilot"

    worker_poll_interval_s: float = 1.0
    worker_concurrency: int = 2
    # A run that has not checked in for this long is considered dead and gets
    # requeued, so a container restart never strands a run as "running".
    run_lease_seconds: int = 900

    # Both spellings of the dev host: a browser at 127.0.0.1 is a different
    # origin from one at localhost, and the page just comes up empty.
    cors_origins: list[str] = field(
        default_factory=lambda: ["http://localhost:3000", "http://127.0.0.1:3000"]
    )

    # Triage listings per Claude call, and how many of those calls overlap.
    # Ten is a deliberate retreat from twenty-five: one call carrying
    # twenty-five structured verdicts is the longest request this app makes,
    # and the longest request is the one that gets cut off by a proxy, a
    # gateway timeout or a token refresh. Smaller calls finish; concurrency
    # keeps the wall time about the same.
    triage_batch_size: int = 10
    triage_concurrency: int = 3
    # Job sources are opt-in by name; see agents/sources.py for the registry.
    enabled_sources: list[str] = field(default_factory=list)
    adzuna_app_id: str = ""
    adzuna_app_key: str = ""
    jooble_api_key: str = ""
    usajobs_email: str = ""
    usajobs_api_key: str = ""
    # The Muse used to answer without one; it now refuses an unkeyed client.
    themuse_api_key: str = ""
    # Company job boards to scrape directly, as "<source>:<slug>" pairs,
    # e.g. "greenhouse:stripe,lever:netflix,ashby:ramp".
    company_boards: list[str] = field(default_factory=list)

    http_user_agent: str = "JobPilot/1.0 (+automated job search assistant)"
    http_timeout_s: float = 25.0
    source_fetch_concurrency: int = 6

    # Auto-apply safety rails. Domains we will never automate against, because
    # their terms forbid it; a job from one of these gets a manual hand-off.
    apply_blocklist_domains: list[str] = field(
        default_factory=lambda: [
            "linkedin.com",
            "indeed.com",
            "glassdoor.com",
            "ziprecruiter.com",
            "naukri.com",
            "monster.com",
            "dice.com",
            "shine.com",
        ]
    )
    # Nothing is ever submitted without an explicit approval record. This flag
    # exists so a deployment can additionally run in dry-run-only mode.
    apply_dry_run_only: bool = False
    playwright_headless: bool = True
    # Where Chromium lives, when it is not where Playwright expects it. An
    # image that ships its own browser (or a pinned one under /opt) drifts out
    # of step with the pip package's build number; this points at it directly
    # instead of re-downloading a second copy.
    playwright_executable_path: str = ""

    gateway: GatewaySettings = field(default_factory=GatewaySettings)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    mode = _env("CLAUDE_GATEWAY_MODE", "cli")
    if mode not in ("cli", "api"):
        raise ValueError(f"CLAUDE_GATEWAY_MODE must be 'cli' or 'api', got {mode!r}")

    gateway = GatewaySettings(
        mode=mode,  # type: ignore[arg-type]
        model=_env("CLAUDE_MODEL", DEFAULT_MODEL),
        max_concurrency=_env_int("CLAUDE_MAX_CONCURRENCY", 3),
        budget_window_hours=_env_int("CLAUDE_BUDGET_WINDOW_HOURS", 5),
        budget_tokens_per_window=_env_int("CLAUDE_BUDGET_TOKENS_PER_WINDOW", 2_000_000),
        max_tokens=_env_int("CLAUDE_MAX_TOKENS", 16_000),
        max_tokens_streaming=_env_int("CLAUDE_MAX_TOKENS_STREAMING", 64_000),
        cutoff_after_s=_env_float("CLAUDE_CUTOFF_AFTER_S", 120.0),
        api_key=_env("ANTHROPIC_API_KEY"),
        enable_refusal_fallback=_env_bool("CLAUDE_REFUSAL_FALLBACK", True),
        cli_binary=_env("CLAUDE_CLI_BINARY", "claude"),
        cli_oauth_token=_env("CLAUDE_CODE_OAUTH_TOKEN"),
        cli_model_alias=_env("CLAUDE_CLI_MODEL", "opus"),
        cli_workdir=_env("CLAUDE_CLI_WORKDIR", "/tmp/jobpilot-cli"),
        cli_extra_args=_env_list("CLAUDE_CLI_EXTRA_ARGS"),
    )

    return Settings(
        env=_env("APP_ENV", "dev"),
        database_url=_env("DATABASE_URL"),
        single_user_id=_env("SINGLE_USER_ID", "00000000-0000-0000-0000-000000000001"),
        single_user_email=_env("SINGLE_USER_EMAIL"),
        require_auth=_env_bool("REQUIRE_AUTH", False),
        storage_backend=_env("STORAGE_BACKEND", "local"),
        storage_local_dir=_env("STORAGE_LOCAL_DIR", "/data/jobpilot"),
        storage_account_url=_env("STORAGE_ACCOUNT_URL"),
        storage_container=_env("STORAGE_CONTAINER", "jobpilot"),
        worker_poll_interval_s=float(_env("WORKER_POLL_INTERVAL_S", "1.0")),
        worker_concurrency=_env_int("WORKER_CONCURRENCY", 2),
        run_lease_seconds=_env_int("RUN_LEASE_SECONDS", 900),
        cors_origins=_env_list(
            "CORS_ORIGINS", ["http://localhost:3000", "http://127.0.0.1:3000"]
        ),
        triage_batch_size=_env_int("TRIAGE_BATCH_SIZE", 10),
        triage_concurrency=_env_int("TRIAGE_CONCURRENCY", 3),
        enabled_sources=_env_list("ENABLED_SOURCES"),
        adzuna_app_id=_env("ADZUNA_APP_ID"),
        adzuna_app_key=_env("ADZUNA_APP_KEY"),
        jooble_api_key=_env("JOOBLE_API_KEY"),
        usajobs_email=_env("USAJOBS_EMAIL"),
        usajobs_api_key=_env("USAJOBS_API_KEY"),
        themuse_api_key=_env("THEMUSE_API_KEY"),
        company_boards=_env_list("COMPANY_BOARDS"),
        http_user_agent=_env("HTTP_USER_AGENT", "JobPilot/1.0 (+automated job search assistant)"),
        http_timeout_s=float(_env("HTTP_TIMEOUT_S", "25.0")),
        source_fetch_concurrency=_env_int("SOURCE_FETCH_CONCURRENCY", 6),
        apply_blocklist_domains=_env_list(
            "APPLY_BLOCKLIST_DOMAINS",
            [
                "linkedin.com",
                "indeed.com",
                "glassdoor.com",
                "ziprecruiter.com",
                "naukri.com",
                "monster.com",
                "dice.com",
                "shine.com",
            ],
        ),
        apply_dry_run_only=_env_bool("APPLY_DRY_RUN_ONLY", False),
        playwright_headless=_env_bool("PLAYWRIGHT_HEADLESS", True),
        playwright_executable_path=_env("PLAYWRIGHT_EXECUTABLE_PATH"),
        gateway=gateway,
    )


def effort_for(agent: str) -> str:
    """Effort level for an agent, overridable via JOBPILOT_EFFORT_<AGENT>."""
    override = _env(f"JOBPILOT_EFFORT_{agent.upper()}")
    if override:
        return override
    return AGENT_EFFORT.get(agent, "high")


def model_for(agent: str) -> str:
    """Model for an agent, overridable via JOBPILOT_MODEL_<AGENT>."""
    override = _env(f"JOBPILOT_MODEL_{agent.upper()}")
    if override:
        return override
    return get_settings().gateway.model
