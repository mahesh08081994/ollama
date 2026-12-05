# What this cannot do

Four things you asked for cannot be built as stated. Each one is here with
what was built instead, so nothing in this system is quietly pretending.

---

## 1. "All agents should use my Claude Pro subscription"

**What is true:** a Claude Pro subscription covers *your* interactive use of
Claude — the apps, the CLI, Claude Code. It is not a server API quota. Running
an always-on service against it is outside what the subscription is sold for,
and Anthropic can rate-limit or suspend an account for automated use.

**What was built:** a gateway with two interchangeable backends, chosen by one
environment variable.

| `CLAUDE_GATEWAY_MODE` | Backend | What it costs | Honest status |
|---|---|---|---|
| `cli` | Claude Code CLI headless, on your subscription token | nothing beyond your Pro subscription | Works. Outside the subscription's intended use — your call, your account |
| `api` | Anthropic API with a key | per token, billed | Unambiguously fine, and what a shared deployment should use |

`cli` is the default because it is what you asked for, and it does work. If
you deploy this where other people use it, switch to `api`.

**The practical constraint, separate from the terms:** subscription usage runs
in rolling 5-hour windows. A discovery run that deep-screens fifty jobs will
exhaust one. That is why the pipeline is a funnel:

1. A deterministic Python prefilter — hard gates, then a weighted score. **Free.**
2. One batched triage call for ten listings at a time, three calls in
   flight. **One call per batch.** Ten is unmeasured against a working
   gateway; `TRIAGE_BATCH_SIZE` and `TRIAGE_CONCURRENCY` exist because of that.
3. A deep screen plus a critic pass, for the top 20 only. **Two calls each.**

and why the gateway holds a rolling token budget (`CLAUDE_BUDGET_*`) that
refuses to start work it cannot finish, rather than dying halfway through.

### The CLI's own error text will mislead you

The Claude Code CLI reports a credential that has stopped working the same way
it reports a passing network blip:

```
401; Authentication error · This may be a temporary network issue, please try again
```

Both halves of that can be wrong, and the sentence invites exactly the wrong
response. Measured in this sandbox, on a prompt whose whole content was
`Reply with exactly: {"ok":true}`:

| | |
|---|---|
| Time before the error surfaced | **185s** |
| `duration_ms` the CLI reported for the API call | 123,380 |
| Prompt size | 31 characters |

Thirty-one characters. So when a run dies at a suspiciously constant 185
seconds no matter how much work was in the call, the constant is the clue:
nothing about the request is driving it.

I misread that constant once, as a duration cap imposed by something between
the service and the model, and built batch-splitting to fit under it. It was
not a cap, batch size was never the variable, and the splitting tripled the
waste before being removed. The lesson is cheap to write down and was not
cheap to learn: **a failure mode that does not vary with the request is not
about the request.**

What survives is the one guard the evidence supports. A failure arriving after
`CLAUDE_CUTOFF_AFTER_S` (default 120s) is raised as `SlowFailure` and not
retried — not because the cause is known, but because a failure that took
minutes is not the transient blip it claims to be, and three attempts turn a
3-minute failure into a 9-minute one. A fast failure with identical wording is
still treated as transient and retried.

A triage batch that fails costs its own listings and nothing else: they stay
on the board unscored, and the rest of the shortlist is still screened. The
deep screen already worked this way. If every job fails, the run finishes and
says so rather than offering an approval gate with nothing in it.

**When the CLI's credential stops working there is no fix from inside the
container.** The subscription-backed CLI is not a server credential — see
section 1. `CLAUDE_MODE=api` with a key is the alternative, and it is billed
per token, which is the thing the brief rules out.

---

## 2. "Fetch the history from my Claude Pro subscription"

**What is true:** there is no API that reads your claude.ai conversations.
None. Scraping the web app would mean driving a browser with your session
cookie, which breaches Anthropic's terms and risks the account the rest of
this depends on. That is not a trade worth making for resume bullet points,
so it was not built.

**What was built, two honest routes:**

- **A Claude-style chat inside the platform** (the Chat tab). Conversations
  here are stored, and the resume pipeline mines them for evidence. Talking
  about your work in that pane is what teaches it things your resume does not
  already say.
- **Import of the claude.ai data export.** claude.ai → Settings → Privacy →
  Export data gives you a zip. Upload it in the Resume tab and the importer
  reads `conversations.json` out of it. Import is idempotent per conversation,
  so re-uploading a later export adds only what is new.

The miner scores a conversation on **your** words, not Claude's replies —
assistant text would swamp the signal, and Claude agreeing that you sound
senior is not evidence that you are.

---

## 3. "Apply automatically, without logging into each portal"

**What is true:** LinkedIn, Indeed, Glassdoor, ZipRecruiter, Naukri, Monster,
Dice and Shine all prohibit automated access in their terms, and most detect
and ban it. Automating them would also need your credentials for each.

**What was built:**

- **Automated:** vendor application forms that need no account —
  Greenhouse, Lever, Ashby, SmartRecruiters, Workable. These are where the
  application actually lands even when you found the job elsewhere.
- **Refused:** the domains above. `check_allowed()` raises before a browser
  opens, including on subdomains, and the list is in
  `APPLY_BLOCKLIST_DOMAINS`. Removing a domain from that variable does not
  make automating it permitted — it only removes this system's refusal.
- **Handed back:** anything else, as a `manual_handoff`, with the tailored
  resume rendered and ready for you to attach.

Three rules hold regardless of what any prompt says, because they are
enforced in `sanitise_plan()` rather than asked for:

- **Never filled:** passwords, national insurance or social security numbers,
  bank details, passport numbers, dates of birth.
- **Never ticked:** legal attestations, certifications, consent and signature
  fields. Those are yours.
- **Never guessed:** a question with no answer in your answer bank becomes an
  open question for you, not an invention.

Nothing is submitted without your explicit approval, and
`APPLY_DRY_RUN_ONLY=true` (the default) stops even an approved application at
the screenshot.

**What this costs you, in practice.** A form whose "I certify that the
information provided is accurate and complete" tick-box is *required* cannot
be submitted by JobPilot at all. After filling it, JobPilot asks the page
which fields it still refuses to accept and tells you exactly what is
waiting:

> The form will not submit until these are answered on the page: I certify
> that the information provided is accurate and complete. (Please check this
> box if you want to proceed.)

The application then sits as `needs_input`, with the filled-in screenshot and
both PDFs ready, and you finish it on the board yourself. The fill does not
carry over to your browser — it happened in JobPilot's. Forms without a
required attestation (plenty of Greenhouse and Lever boards) submit normally.

Whether JobPilot should tick that box for you once you have read its exact
wording and explicitly confirmed it in the approval gate is a decision for
you, not for this code. Nothing here does it today.

---

## 4. "It should be so intelligent that applying means getting an interview"

**What is true:** no system can promise this. Whether you get an interview
depends on the other applicants, the hiring manager's mood, an internal
referral you will never hear about, and whether the role was already filled
before it was posted. Any product claiming otherwise is guessing at you.

**What was built:** an interview-likelihood score calibrated to be honest, and
a second agent whose only job is to attack the first one's optimism.

- The Recruiter Simulator scores one application against one job the way
  someone screening it would, with explicit calibration bands and the
  instruction that *most applications are not 80+*.
- The Critic re-reads that assessment looking for four specific failures:
  credit given without evidence, a hard requirement waved through, seniority
  or domain distance priced too cheaply, and prose that reads like an advocate
  instead of a screener. Its adjustment is bounded to −60..+20 and is usually
  negative or zero.
- Both scores are kept. When the UI shows "−7 after review", that is the
  critic correcting the first pass, and you can read why.

A worked example from testing: a senior Python/payments engineer in Bengaluru
against a Principal Rust Engineer role in London requiring 8+ years of
production Rust and offering no visa sponsorship. The screen returned
**likelihood 1, verdict "no"**, all seven hard requirements unmet. The critic
returned **adjustment 0** — confirming the score was fair rather than
reflexively disagreeing.

That is the design goal: a number worth sorting on. Not a promise.

---

## Smaller things worth knowing

- **No resume is written without evidence.** Every suggestion carries an
  `evidence` array naming a source and a reference, and `apply_suggestions()`
  refuses one that does not — in code, not just in the prompt. A model that
  invents a credential gets you caught in the interview.
- **An ATS score is machine readability, not quality.** It measures whether a
  parser can read your resume. A resume can score 95 and still be dull.
- **Salary filters only see stated pay.** Most postings state none; those are
  not penalised, which means the floor cannot filter what it cannot see.
- **Job sources differ in quality.** Company boards carry full descriptions
  and are where applications land. Aggregators carry more listings and
  thinner text, and a thin description is damped in scoring because it cannot
  be judged on substance.
- **The worker scales to zero.** A run queued while it is asleep waits for a
  cold start, which takes seconds. If the worker dies mid-run, the run is
  reaped and marked finished rather than leaving the section stuck.
