# JobPilot

A multi-agent job search platform that runs on Azure Container Apps and uses
Claude for every agent.

Three sections, each with its own Start button:

1. **Find jobs** — queries every configured board live, filters against your
   preferences without spending a token, then screens the survivors the way a
   recruiter would, with a second agent checking the first one's optimism.
2. **Resume** — reads your uploaded resume, mines your chat history for things
   it does not already say, audits it for ATS readability, and proposes each
   change for approval. Every suggestion has to cite a source.
3. **Apply** — tailors the resume per role, fills the application form in a
   real browser, screenshots it, and stops. Nothing is sent until you approve.

Nothing runs on a schedule. Nothing is written or submitted without you.

**Read [docs/LIMITS.md](docs/LIMITS.md) first.** Four things in the original
brief cannot be built as stated — the Claude Pro subscription is not a server
API, no API reads your claude.ai history, LinkedIn and Indeed forbid automated
applying, and no system can promise an interview. That document says what was
built instead and why.

---

## Running it locally

```bash
cp .env.example .env         # then fill in your Claude credential
docker compose up --build
```

The UI is on http://localhost:3000, the API on http://localhost:8000.

For `CLAUDE_GATEWAY_MODE=cli` (the Claude Pro subscription path), generate a
token on your own machine with `claude setup-token` and put it in
`CLAUDE_CODE_OAUTH_TOKEN`. Compose also mounts `~/.claude` read-only, so an
existing Claude Code login on your machine works without copying anything.

For `CLAUDE_GATEWAY_MODE=api`, set `ANTHROPIC_API_KEY` instead.

### Without Docker

```bash
# API
cd api
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql://jobpilot:jobpilot@localhost:5432/jobpilot
uvicorn jobpilot.main:app --reload

# worker, in another shell, same environment
python -m jobpilot.worker

# web
cd web && npm install
NEXT_PUBLIC_API_BASE=http://localhost:8000/api npm run dev
```

The schema is applied on API startup and every statement is idempotent, so
there is no migration step to remember.

### Choosing which boards to search

`COMPANY_BOARDS` is the highest-signal setting in the whole app, because a
company board is where an application can actually be submitted. Each entry
is `<vendor>:<slug>`:

```
COMPANY_BOARDS=greenhouse:stripe,greenhouse:databricks,ashby:ramp,smartrecruiters:Visa,lever:gopuff,workable:hotjar
```

The slug is the board's own name, which is often *not* the company's name —
there is no way to guess it. Open the company's careers page and read it out
of the URL: `boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`,
`jobs.ashbyhq.com/<slug>`, `apply.workable.com/<slug>`. A wrong slug is a 404
and nothing more: a bad or rate-limited source is reported against its own
name and the other nine carry on. From a real run of the list above:

```
greenhouse: 1597 listing(s)      jobicy: 50 listing(s)
arbeitnow:   600 listing(s)      himalayas: 20 listing(s)
ashby:       185 listing(s)      workable: 0 listing(s)
remotive:     60 listing(s)      smartrecruiters: 0 listing(s)
lever: HTTP 404 (bad slug)       themuse: HTTP 404
```

The aggregators (`remotive`, `arbeitnow`, `himalayas`, `jobicy`) need no slugs
and no keys. The Muse now refuses this client, and Workable rate-limits by IP,
so treat those two as best-effort. `ENABLED_SOURCES` narrows the list;
unset, everything in the registry runs.

---

## Deploying to Azure

```bash
azd up
```

Then set the Claude credential, which is deliberately not in any template:

```bash
az keyvault secret set --vault-name <vault> --name claude-credential --value <token>
```

[docs/DEPLOY.md](docs/DEPLOY.md) covers sign-in, costs and what to check.

---

## Layout

```
jobpilot/
  api/
    jobpilot/
      agents/        the Claude-facing agents, one per job
      pipelines/     the three runs, their stages and approval gates
      routers/       the HTTP surface
      services/      ATS rules, resume I/O and patching, browser, storage
      gateway/       Claude, via the CLI or the API
      queue.py       the Postgres work queue
      schema.sql     16 tables, every statement idempotent
    tests/           230 tests; the 10 needing Postgres skip without it
  web/               Next.js: three Start buttons, live logs, approval gates
  infra/             Bicep for Container Apps, Postgres, Blob, Key Vault
  docs/
```

---

## How it is put together

**The queue is Postgres**, claimed with `FOR UPDATE SKIP LOCKED` and held on a
heartbeated lease. That removes a managed dependency, makes local development
identical to production, and means a dead worker's task is reclaimed rather
than lost.

**Progress is a table, not a socket.** Agents write to `run_events`; the API
tails it over SSE. So the log survives a reload, reconnects from where it left
off, and works across replicas.

**Approval gates park the run.** The pipeline raises, the run is stored as
`awaiting_approval`, and the worker moves on. Your decision is written to the
database and the run resumes from that record — not from anything held in
memory, so closing the tab mid-decision loses nothing.

**Cost control is the funnel.** Free deterministic prefilter, then one batched
triage call per ten listings (three in flight at once), then two calls each
for the top 20 only. The gateway holds a rolling token budget and refuses work
it cannot finish. Ten is a retreat from twenty-five: fewer, larger calls are
cheaper on paper, but a call carrying twenty-five structured verdicts runs for
minutes, and long calls are the ones that get cut off mid-flight — the dev
proxy severs any request at 183s, Container Apps ingress at 240s. A triage
batch that gets cut off halves itself and retries the halves, so the ceiling
is discovered rather than configured; `TRIAGE_BATCH_SIZE` and
`TRIAGE_CONCURRENCY` only decide where it starts looking. See
[docs/LIMITS.md](docs/LIMITS.md#how-long-one-call-may-take-is-not-yours-to-decide).

**Two rules are enforced in code, not prompts.** A resume suggestion with no
evidence is refused by `apply_suggestions()`. A form plan is checked against
the real page by `sanitise_plan()`, which drops invented selectors, sensitive
fields and legal attestations regardless of what the model asked for.

More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
[docs/AGENTS.md](docs/AGENTS.md).

---

## Tests

```bash
cd api && pytest                 # 275 tests, no database needed
JOBPILOT_TEST_DATABASE_URL=postgresql://... pytest    # all 285
```

They cover the deterministic half: ATS scoring, the prefilter, duplicate
collapsing, resume patching and its evidence rule, export parsing, JSON
extraction and what is worth retrying, form-plan sanitising, which fields the
page itself is blocking, source availability, row serialisation, and the run
lifecycle against real Postgres.

What tests cannot cover is whether the agents behave, so all three pipelines
were run end to end against real Claude, real Postgres, a real headless
browser and live job boards. The fixes that came out of those runs are in the
git history, each commit saying what the run showed.
