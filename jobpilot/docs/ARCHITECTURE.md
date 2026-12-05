# Architecture

## The shape

```
     browser
        │  SSE for the live log, plain JSON for everything else
        ▼
   ┌─────────┐        ┌──────────────┐
   │   api   │───────▶│   Postgres   │◀───────┐
   │ 1 replica        │ store+queue  │        │
   └─────────┘        └──────────────┘        │
        │                                     │
        │ enqueue                      claim  │  FOR UPDATE SKIP LOCKED
        ▼                                     │
   ┌──────────────────────────────────────────┴──┐
   │  worker — scales to zero between runs        │
   │    pipelines → agents → gateway → Claude     │
   │    Chromium for forms and PDF rendering      │
   └──────────────────────────────────────────────┘
                        │
                        ▼
                   Blob storage
            resumes, screenshots, uploads
```

Three Container Apps. The API holds one replica always, because it serves the
SSE streams the Start buttons read and a cold start mid-run would drop them.
The worker and the web app both scale to zero.

## Why Postgres is the queue

The obvious choice was Service Bus. Postgres won on three counts:

- **One less managed service** to provision, authenticate to and pay for.
- **Local development is identical to production.** The same claim query runs
  against a compose container and a Flexible Server.
- **The queue already knows who owns a run.** A worker holds a lease and
  heartbeats it every 60 seconds, so "is anyone working on this?" is a query,
  not a guess. The run reaper depends on that — see below.

The claim is a single statement:

```sql
WITH picked AS (
    SELECT id FROM tasks
    WHERE status = 'pending' AND available_at <= now()
    ORDER BY id FOR UPDATE SKIP LOCKED LIMIT $1
)
UPDATE tasks t
SET status = 'leased', attempts = t.attempts + 1,
    lease_until = now() + make_interval(secs => $2)
FROM picked WHERE t.id = picked.id
RETURNING t.id, t.run_id, t.kind, t.payload, t.attempts, t.max_attempts
```

`SKIP LOCKED` means two workers racing for the same row never both get it, and
neither blocks. An expired lease is reclaimed, so a worker dying mid-task
loses nothing but time.

## Progress, and why it is a table

Agents write to `run_events`. The API tails that table and emits SSE. This is
slower than pushing from memory and it is worth it:

- the log survives a page reload and an API restart
- a reconnect resumes from the last event id rather than replaying
- it works across replicas, because there is no per-process state

## Approval gates

Each pipeline reaches a point where it must not proceed alone. It calls
`ctx.park_for_approval(...)`, which writes an `approvals` row and raises
`RunParked`. The worker treats that as success and moves on; the run sits in
`awaiting_approval` indefinitely, costing nothing.

Your decision writes `selected_ids` into the approval payload and enqueues a
`resume_after_approval` task. The run resumes **from that record**, not from
anything held in memory — so an approval survives a worker restart, and
closing the tab mid-decision loses nothing.

Parked runs are never reaped, because having no worker is the whole point of
being parked.

## The run reaper

A run leaves `running` or `cancelling` only because a worker moves it. If the
worker dies — crashed, evicted, scaled to zero mid-task — the run keeps that
state for ever, `active_run` keeps reporting it, and the section's Start button
never comes back. Pressing Stop with no worker alive used to brick that section
permanently.

So `active_run` sweeps first: a run in a working state with no pending task and
no unexpired lease has nobody behind it, and is marked finished with an
explanation. A run that is genuinely working holds a heartbeated lease and is
left alone; a queued run with a pending task is waiting for a cold start, not
abandoned.

## Cost control

Subscription usage runs in rolling 5-hour windows, so the expensive stage has
to be the smallest one. Discovery is a funnel:

| Stage | What it does | Claude calls |
|---|---|---|
| Fetch | every configured source, concurrently | 0 |
| Prefilter | hard gates then a weighted score, in Python | 0 |
| Triage | batches of 25 listings | 1 per batch |
| Deep screen | recruiter simulator, top 20 only | 1 each |
| Critic | audits each screen | 1 each |

Two hundred listings cost roughly 48 calls, not 200. On top of that the
gateway holds a rolling token budget and a concurrency semaphore, and records
every call in `claude_usage` so the budget is measured rather than assumed.

## The gateway

One interface, two backends:

- **cli** — `claude -p --output-format json --model X --effort L --max-turns 1
  --tools "" --strict-mcp-config --setting-sources "" --no-session-persistence
  --system-prompt "..."`. Replacing the system prompt and dropping the built-in
  tools cuts per-call overhead from about 11k tokens to about 1.1k, which is
  what makes subscription-backed agents viable at all. It also pops
  `ANTHROPIC_API_KEY` from the environment so a stray key cannot shadow the
  subscription token.
- **api** — the Anthropic API, with a JSON schema constraining the output.

The CLI returns prose, so `extract_json` finds the JSON in it: a bare object,
a fenced block, or a balanced scan that ignores braces inside strings. If it
still cannot parse, the gateway re-asks once with the bad output attached.

## Data model

Sixteen tables. The ones that carry the design:

- `runs` — one row per Start click, with checkpointed `state` so a resumed run
  does not redo finished work
- `tasks` — the queue
- `run_events` — the live log
- `approvals` — the gates, and your decisions
- `resumes` — versioned, never overwritten; a partial unique index enforces
  exactly one master
- `resume_suggestions` — each with its evidence
- `jobs` / `job_scores` — a fingerprint of company + title + city collapses
  reposts and cross-listings; scores keep both the original and the corrected
  number
- `chat_threads` / `chat_messages` — the history the resume miner reads
- `answer_bank` — your words for the questions forms keep asking
- `claude_usage` — the token ledger the budget is computed from

Every statement in `schema.sql` is idempotent, including the `ALTER TABLE ...
ADD COLUMN IF NOT EXISTS` lines, so the API applies it on startup and there is
no migration tool.

## Security

- **Identity**: Container Apps built-in auth (Entra ID) validates the token and
  passes the principal in a header. The API never handles a token. With
  `REQUIRE_AUTH=true` a request with no principal is rejected rather than
  falling back to the owner.
- **Secrets**: Key Vault, read through a user-assigned managed identity. No
  connection string or API key is in a template or an environment variable.
  Storage has `allowSharedKeyAccess: false`, so there is no account key to leak.
- **Uploads**: the claude.ai export is parsed in memory and never extracted to
  disk, and members are matched on base name so a path inside the archive is
  never trusted. Storage keys are sanitised and checked against a per-user
  prefix before a file is served.
- **The browser** refuses blocklisted domains before it opens, never fills
  sensitive or attestation fields, and re-checks for a CAPTCHA after typing —
  if one appeared, it will not submit.
