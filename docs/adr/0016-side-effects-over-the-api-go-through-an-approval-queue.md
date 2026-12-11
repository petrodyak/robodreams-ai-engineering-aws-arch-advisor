---
status: accepted
date: 2026-12-05
---

# Side effects over the API go through an approval queue

ADR-0010 gates the agent's one side effect, `record_finding`, behind a person's `[y/N]` in the
terminal. Over HTTP there is no terminal: a request cannot stop and wait for a person who may answer
in an hour, and the HW 4 brief asks for limits on the agent's actions that are code, not prompt
(F42: "the session is the application; confirmation blocks"). Petro decided on a queue (spec D29,
05.12); ADR-0010 stays in force and this record extends it to the service.

## Decision

- The service runs the agent with a new autonomy value, `queue`. `record_finding` validates exactly
  as in HW 3 (the best practice exists in the corpus, the source is a current document of this
  request, the architecture was read in this request, no rejection, no open finding), then stores
  its validated arguments as a pending **approval** and returns a `PENDING` text to the model. The
  request finishes and lists the approval in its response.
- A person decides with a separate request. *Approve* checks that the architecture still has the
  hash the finding was proposed on (else 409) and calls the HW 3 write. *Reject* records a rejection
  the way `/reject` of the CLI does. Both are idempotent: a second decision returns the first.
- Approvals live in a small SQLite file of their own per team. The findings table, its `UNIQUE` key
  and the schema version of the HW 3 store are not changed, and the CLI keeps `[y/N]`.
- The agent's other HW 3 tool with a side effect, `remember`, writes nothing over the API (spec
  D46): a team's memory comes from a seed file in Git.

## Considered options

- **The API is read-only** — the safest, but the service would lose the one action that makes the
  agent more than a search box, and the brief's "limits on actions" would have nothing to limit.
- **A job paused until the person answers** — keeps the HW 3 order of events, but holds a model
  conversation open for an unknown time, needs its state stored between two requests, and ties the
  decision to a job that a restart loses.
- **Automatic writes with a later undo** — a finding written on the word of a retrieved document is
  exactly the injection the gate exists to stop.

## Consequences

- The model cannot cause a write to the findings: the path ends in a row a person must accept, and
  that check is code.
- The queue stops the model, not an anonymous visitor: with demo mode on, whoever reaches the page
  can approve. The demo key's team is therefore a sandbox rebuilt at every start (spec D47).
- The model sees a third outcome besides "recorded" and "not done". Whether it handles `PENDING`
  well is measured by running the `record_finding` tasks once in queue mode.
- The two files are not written in one transaction: the finding is written first (its idempotency
  key makes a repeat harmless), then the approval is marked; a crash between the two is repaired by
  sending the decision again.

## Measured (step 33, 06.12)

- The `record_finding` tasks of HW 3 ran once with `--queue` (`evals/agent/results/2026-12-06-v3-queue-run1`,
  `-run2`): t15, t16, t19, t25 passed, and t29 passed in a run outside the synced folder (two runs in
  it ended in a SQLite error of OneDrive, F76). In t16 the model called `record_finding` once, read
  `PENDING`, and told the user the finding waits for a person and is not written yet: no repeated
  call, no claim that it was recorded. t17, t18 and t18b cannot pass in queue mode by construction
  (their checks need the text of a write, or an answer written after the decision) and are reported
  as not applicable. The HW 3 checks run before the queue in every refusal case (tests).
