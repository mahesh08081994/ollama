# The agents

Eleven agent classes plus the chat pane — twelve roles in all, each with one
job, a schema it must answer in, and an effort level chosen for how much
thinking that job actually needs. The chat pane is not a class; it talks to
the same gateway under its own effort setting.

Every agent's system prompt begins with the same five house rules, placed in
the cached prefix so they cost nothing to repeat:

1. Never invent a fact about the candidate.
2. Do not inflate. An honest "no" is more useful than a hopeful "maybe".
3. The candidate decides. Propose; never act.
4. Be concrete. Name the evidence.
5. Output only what the schema asks for.

| Agent | Effort | What it does |
|---|---|---|
| `profile` | high | Builds the career graph from the resume and chat history |
| `matcher` | medium | Triages batches of 10 listings into deep_look / maybe / no |
| `recruiter_sim` | high | Screens one application against one job |
| `critic` | high | Attacks the screen's optimism |
| `resume_parser` | low | Transcribes an uploaded resume into the canonical shape |
| `history_miner` | medium | Finds career evidence in chat the resume omits |
| `resume_writer` | high | Proposes changes, each with evidence |
| `ats_auditor` | medium | Explains what a parser will struggle with |
| `tailor` | high | Reorders and rewords for one role — never adds |
| `planner` | medium | Decides whether an application is ready to send |
| `form_agent` | high | Answers one application form |
| `chat` | high | The conversational pane |

Override any of them: `JOBPILOT_EFFORT_MATCHER=low`,
`JOBPILOT_MODEL_RESUME_PARSER=claude-haiku-5-5`.

---

## The pair that decides your time

**Recruiter Simulator** scores one application the way screening actually
works: hard requirements decide, soft ones shift the odds, a two-level
seniority gap is near-fatal in either direction, domain adjacency is a
discount not a disqualification, and a skill last used five years ago reads
weaker than one in current use. Its bands are explicit — 80-100 means a
recruiter would be glad this arrived; 10-29 means screened out barring a
referral — and it is told plainly that *most applications are not 80+*.

**Critic** then audits that assessment, looking for exactly four failures:

1. Credit without evidence — the most common being a skill the candidate
   merely has exposure to, scored as met.
2. A hard requirement waved through.
3. Seniority or domain distance priced too cheaply.
4. Optimism in the prose. If the reasoning reads like an advocate rather than
   a screener, the number is probably inflated.

Its adjustment is bounded to −60..+20 and is told it will usually be negative
or zero. It is also told not to be contrarian for its own sake: if the
assessment is fair, return 0 and say so.

Both numbers survive into `job_scores`, which is why the UI can show
"−7 after review" and let you read why.

One thing testing caught: the critic was flagging correct visa and location
facts as unsupported claims, because the screener is given the candidate's
stated constraints and the critic was not. It now sees them too, marked as
coming from the candidate — evidence, not invention.

---

## The rules enforced in code

A prompt is a request, not a guarantee. Two rules matter enough to be checked:

**No resume claim without evidence.** Every suggestion carries an `evidence`
array naming a source (`resume`, `chat`, `upload`, `job_description`) and a
reference. `apply_suggestions()` refuses any suggestion that lacks one, and
the UI shows it as unapplicable rather than dropping it silently. The reason
is narrow and practical: a fabricated credential gets you caught in the
interview, and the system that wrote it is not the one in the room.

**No form field filled against the page.** `sanitise_plan()` takes the model's
plan and the page's real fields and drops anything the page did not offer,
anything the page marks sensitive, and anything that reads as a legal
attestation. Where the model and the page disagree about a field's type, the
page wins. Values are truncated to the field's own `maxlength`.

**Tailoring may not add.** The Tailor reorders, reweights and rewords for a
specific role. It may not introduce a skill, and dates and employers must
match the master resume exactly.

**Whether a form can be submitted is the page's call.** After filling, the
browser asks the page which required fields it still rejects — `:invalid`,
with each field's own validation message — and that decides whether the
application is ready or waiting on you. The form agent's own view of what is
required is an opinion; the page's is a fact. The planner's interview-prep
questions are shown but never block, because they are not fields on the page.

**The same role is screened once.** A company that posts one job in five
cities sends five listings. All five are stored, because the city matters to
you, but they are one description and one verdict: the deep screen sees one of
them and the others are named on it as "also in Munich, London". Two Claude
calls per city for the same answer is the one thing this design cannot afford.

The consequence to know about: only the surviving row carries a score, so the
default "screened only" view shows the role once. Untick it to see every city,
unscored.

---

## What the history miner will not do

It reads your chat history for things your resume does not say — a migration
you led, a number you quoted in passing, a system you own. Two constraints:

- **Curiosity is not experience.** Asking Claude how Kafka consumer groups
  work is not Kafka experience, and the prompt says so in those terms.
- **Only your words count.** A conversation is scored on what you wrote.
  Claude's replies are capped at a fifth of the digest, because assistant text
  would otherwise swamp the signal — and Claude agreeing that you sound senior
  is not evidence that you are.
