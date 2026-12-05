-- JobPilot schema. Applied idempotently at API startup.
-- Postgres 13+ (gen_random_uuid() is built in from 13).

CREATE TABLE IF NOT EXISTS users (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email       TEXT UNIQUE,
    display_name TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The career graph: structured facts about the user, each with provenance.
CREATE TABLE IF NOT EXISTS profiles (
    user_id     UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- Search preferences: titles, locations, remote, salary floor, visa, etc.
    preferences JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Agent-built career graph: skills w/ evidence, seniority, domains, impact.
    career_graph JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Anything the user uploads: resumes, Claude data-export zips, job descriptions.
CREATE TABLE IF NOT EXISTS uploads (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,              -- resume | claude_export | document
    filename    TEXT NOT NULL,
    content_type TEXT,
    size_bytes  BIGINT NOT NULL DEFAULT 0,
    storage_key TEXT NOT NULL,
    meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS uploads_user_kind_idx ON uploads(user_id, kind, created_at DESC);

-- Every resume version is kept. version 1 is the parsed upload; the master
-- pointer only moves when the user approves changes.
CREATE TABLE IF NOT EXISTS resumes (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    label       TEXT NOT NULL DEFAULT '',
    is_master   BOOLEAN NOT NULL DEFAULT FALSE,
    -- Structured resume (contact, summary, experience[], education[], skills[]).
    content     JSONB NOT NULL,
    source_upload_id UUID REFERENCES uploads(id) ON DELETE SET NULL,
    -- Set when this version was tailored for one specific job.
    tailored_for_job_id UUID,
    ats          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, version)
);
CREATE INDEX IF NOT EXISTS resumes_user_idx ON resumes(user_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS resumes_one_master_idx
    ON resumes(user_id) WHERE is_master;

-- Proposed resume changes. Nothing reaches the master resume until the user
-- flips one of these to 'approved'.
CREATE TABLE IF NOT EXISTS resume_suggestions (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    run_id      UUID,
    base_resume_id UUID REFERENCES resumes(id) ON DELETE CASCADE,
    -- JSON Pointer-ish path into the resume content, e.g.
    -- "experience/0/bullets/2" or "skills".
    path        TEXT NOT NULL,
    kind        TEXT NOT NULL,              -- add | rewrite | remove | reorder
    before_text TEXT NOT NULL DEFAULT '',
    after_text  TEXT NOT NULL DEFAULT '',
    rationale   TEXT NOT NULL DEFAULT '',
    -- Where the claim came from. An agent may not propose a change without one.
    evidence    JSONB NOT NULL DEFAULT '[]'::jsonb,
    confidence  REAL NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|applied
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS suggestions_user_status_idx
    ON resume_suggestions(user_id, status, created_at DESC);

-- Normalised live listings. fingerprint dedupes the same role across sources.
CREATE TABLE IF NOT EXISTS jobs (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    source      TEXT NOT NULL,
    source_job_id TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL,
    company     TEXT NOT NULL DEFAULT '',
    location    TEXT NOT NULL DEFAULT '',
    remote      BOOLEAN,
    employment_type TEXT,
    salary_min  NUMERIC,
    salary_max  NUMERIC,
    salary_currency TEXT,
    description TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL,
    apply_url   TEXT NOT NULL DEFAULT '',
    -- greenhouse | lever | ashby | workday | unknown ... decides the apply path.
    ats_vendor  TEXT NOT NULL DEFAULT 'unknown',
    posted_at   TIMESTAMPTZ,
    raw         JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS jobs_user_seen_idx ON jobs(user_id, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS jobs_user_source_idx ON jobs(user_id, source);

-- Deep scoring output. One row per job per scoring run.
CREATE TABLE IF NOT EXISTS job_scores (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_id      UUID NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    run_id      UUID,
    -- 0-100 cheap deterministic prefilter score.
    prefilter_score REAL NOT NULL DEFAULT 0,
    -- 0-100 recruiter-simulator verdict, after the critic pass.
    interview_likelihood REAL,
    fit_score   REAL,
    verdict     TEXT NOT NULL DEFAULT '',   -- strong | possible | stretch | no
    must_haves  JSONB NOT NULL DEFAULT '[]'::jsonb,
    gaps        JSONB NOT NULL DEFAULT '[]'::jsonb,
    red_flags   JSONB NOT NULL DEFAULT '[]'::jsonb,
    reasoning   TEXT NOT NULL DEFAULT '',
    critic_notes TEXT NOT NULL DEFAULT '',
    critic_adjustment REAL NOT NULL DEFAULT 0,
    -- The recruiter's recommendation, as the critic left it. The apply
    -- pipeline reads this, so it has to be stored and not recomputed.
    apply_recommended BOOLEAN NOT NULL DEFAULT FALSE,
    -- The whole merged assessment: differentiators, tailoring advice, the
    -- per-requirement verdicts. Nothing an agent paid tokens to produce is
    -- thrown away, and the chat can quote it back.
    assessment  JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_id, run_id)
);
ALTER TABLE job_scores
    ADD COLUMN IF NOT EXISTS apply_recommended BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE job_scores
    ADD COLUMN IF NOT EXISTS assessment JSONB NOT NULL DEFAULT '{}'::jsonb;
CREATE INDEX IF NOT EXISTS job_scores_user_idx
    ON job_scores(user_id, interview_likelihood DESC NULLS LAST);
-- The apply pipeline's working set: what the agents actually recommend.
CREATE INDEX IF NOT EXISTS job_scores_recommended_idx
    ON job_scores(user_id, apply_recommended)
    WHERE apply_recommended;

-- One row per Start click.
CREATE TABLE IF NOT EXISTS runs (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    pipeline    TEXT NOT NULL,              -- discover | resume | apply
    status      TEXT NOT NULL DEFAULT 'queued',
    -- queued | running | awaiting_approval | cancelling | done | failed | cancelled
    phase       TEXT NOT NULL DEFAULT '',
    progress    REAL NOT NULL DEFAULT 0,
    params      JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Checkpointed agent state, so a parked or restarted run resumes.
    state       JSONB NOT NULL DEFAULT '{}'::jsonb,
    result      JSONB NOT NULL DEFAULT '{}'::jsonb,
    error       TEXT,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    tokens_in   BIGINT NOT NULL DEFAULT 0,
    tokens_out  BIGINT NOT NULL DEFAULT 0,
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS runs_user_idx ON runs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS runs_active_idx ON runs(user_id, pipeline, status);

-- Append-only progress log. The UI's live view is a tail of this table.
CREATE TABLE IF NOT EXISTS run_events (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    agent       TEXT NOT NULL DEFAULT '',
    level       TEXT NOT NULL DEFAULT 'info',   -- info | warn | error | result
    message     TEXT NOT NULL DEFAULT '',
    data        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_events_run_idx ON run_events(run_id, id);

-- Postgres-backed work queue (FOR UPDATE SKIP LOCKED). One less Azure
-- dependency, and local dev behaves exactly like production.
CREATE TABLE IF NOT EXISTS tasks (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending|leased|done|failed
    attempts    INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error  TEXT,
    lease_until TIMESTAMPTZ,
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tasks_claim_idx
    ON tasks(status, available_at) WHERE status = 'pending';

-- The platform's own Claude-style chat. This is the history the resume
-- agents mine, and the place the user talks to the agents.
CREATE TABLE IF NOT EXISTS chat_threads (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       TEXT NOT NULL DEFAULT 'New chat',
    -- Set when the thread is scoped to a job or a run.
    context     JSONB NOT NULL DEFAULT '{}'::jsonb,
    archived    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_threads_user_idx
    ON chat_threads(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id   UUID NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,              -- user | assistant | system
    content     TEXT NOT NULL DEFAULT '',
    -- Imported history keeps its origin here (e.g. claude.ai export + conv id).
    origin      TEXT NOT NULL DEFAULT 'jobpilot',
    origin_ref  TEXT NOT NULL DEFAULT '',
    attachments JSONB NOT NULL DEFAULT '[]'::jsonb,
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    -- Set once the History Miner has read this message.
    mined_at    TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_messages_thread_idx ON chat_messages(thread_id, created_at);
CREATE INDEX IF NOT EXISTS chat_messages_unmined_idx
    ON chat_messages(user_id, created_at) WHERE mined_at IS NULL;

-- Reusable answers to screening questions, so the form agent rarely has to ask.
CREATE TABLE IF NOT EXISTS answer_bank (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    question_key TEXT NOT NULL,
    question_text TEXT NOT NULL DEFAULT '',
    answer      TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL DEFAULT 'text',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, question_key)
);

-- One application attempt per job.
CREATE TABLE IF NOT EXISTS applications (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_id      UUID NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    run_id      UUID,
    resume_id   UUID REFERENCES resumes(id) ON DELETE SET NULL,
    status      TEXT NOT NULL DEFAULT 'draft',
    -- draft | prepared | awaiting_approval | submitting | submitted
    --       | manual_handoff | blocked | failed | needs_input
    route       TEXT NOT NULL DEFAULT 'unknown',  -- auto_form | manual_handoff | blocked
    cover_letter TEXT NOT NULL DEFAULT '',
    -- Field-by-field plan the form agent will type, shown to the user first.
    form_plan   JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Questions the agent could not answer on its own.
    open_questions JSONB NOT NULL DEFAULT '[]'::jsonb,
    submitted_at TIMESTAMPTZ,
    confirmation TEXT NOT NULL DEFAULT '',
    artifacts   JSONB NOT NULL DEFAULT '[]'::jsonb,  -- screenshots, PDFs
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS applications_user_idx
    ON applications(user_id, updated_at DESC);

-- Every human gate in the system, in one auditable place.
CREATE TABLE IF NOT EXISTS approvals (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    run_id      UUID REFERENCES runs(id) ON DELETE CASCADE,
    subject_type TEXT NOT NULL,   -- job_shortlist | resume_changes | application
    subject_id  UUID,
    summary     TEXT NOT NULL DEFAULT '',
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected
    decision_note TEXT NOT NULL DEFAULT '',
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS approvals_user_status_idx
    ON approvals(user_id, status, created_at DESC);

-- Token ledger. Feeds the rolling budget that protects a subscription window.
CREATE TABLE IF NOT EXISTS claude_usage (
    id          BIGSERIAL PRIMARY KEY,
    user_id     UUID REFERENCES users(id) ON DELETE SET NULL,
    run_id      UUID,
    agent       TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    cache_read  INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ok          BOOLEAN NOT NULL DEFAULT TRUE,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS claude_usage_window_idx ON claude_usage(created_at DESC);
