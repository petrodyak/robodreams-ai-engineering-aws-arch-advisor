# Implementation steps — HW 4 (Hardened Production System + Demo)

Working plan and execution log for stage 4 up to the deadline of the case, **10.12 19:30**, and of the
course project, **17.12 23:59**. The assignment, the course project rules and the decisions taken before
the spec are in [`hw4-brief.md`](hw4-brief.md); how we work with Git is in [`GIT_RULES.md`](GIT_RULES.md).
The spec and the task-level plan do not exist yet: step 28 writes them, and this header then links
them. HW 3 is tracked, frozen, in [`hw3-implementation-steps.md`](hw3-implementation-steps.md); step
numbers and finding numbers continue from it (steps from 27, findings from F71).

> **Maintenance rule:** a step's entry in this file (status + the "Done" subsection) is updated
> **in the same PR** as the step's code, not afterwards. A step is not finished until its entry exists here.

> **Status comes from git, not from prose.** If a row here and `git log --oneline origin/hw4` disagree,
> git is right.

Statuses: ✅ merged (PR, sha) · 🔄 in progress (branch or open PR) · ⬜ not started · ⏸ blocked

## 1. Standing rules

Apply to every step and are not repeated in the steps:

- **`main` is frozen.** It stays as submitted for HW 3 (tag `hw3-submitted`, the merge of PR #62,
  10aac24). HW 4 is collected on the integration branch `hw4`. A unit branch is cut from an up-to-date
  `hw4`, is named `hw4-step-<n>-<slug>` (a follow-up: `hw4-patch-<n>.<m>-<slug>`), and its PR has `hw4`
  as the base. Nothing is merged into `main` without Petro's explicit word (Petro, 05.12).
- **The spec is the source of truth** once step 28 is merged. Code is checked against the spec; a
  decision that changes it is first a spec amendment (and an ADR if a principle changes), then code.
  Until then the source is [`hw4-brief.md`](hw4-brief.md), its decisions table included.
- **Wrap and harden, do not rewrite.** The behaviour of the HW 1–3 code changes only where the brief
  demands it. The one planned rewrite is the agent loop going asynchronous (step 29), and it is accepted
  only with the HW 3 task set green at the same thresholds.
- **Every failure requirement has a check that can be repeated:** a test, a task in the evals, or a
  command in the README.
- **Money before the run.** Before every paid Claude run, an estimate, stated; a run under $1 goes
  without asking, anything above waits for Petro's "ok". Actual spend goes into section 5 after the
  run. The limit of HW 4 is not confirmed yet (working assumption: $10; the spec fixes it).
- **Keys only in `.env`**, only `.env.example` in Git; CI reads the `ANTHROPIC_API_KEY` repository
  secret.
- **Nothing in `data/` is deleted** — only moved.
- **One branch = one step = one PR**; before a PR, `make check` is green; commit, push, PR and merge
  only on Petro's word.
- **Status rows.** A step's own PR sets its row to `🔄 PR #N` (a `docs:` commit after `gh pr create`).
  The next step's PR flips it to `✅ PR #N (merge sha)`. The last row is closed by the pre-submission
  check against the brief.
- **A finding is not fixed inside someone else's step.** It is recorded under "Deferred findings" (from
  F71) with the step where it will be closed, and closed separately.
- **English only** for every repository artefact, prompt, tool description, eval request and agent
  answer.
- **Entries are short:** the "Done" subsection is at most 10 lines.
- **Terms:** "Well-Architected" for the AWS Well-Architected Framework — never "WA", never "AWS WAF"
  (that is the Web Application Firewall).

## 2. Prerequisites

| What | Who | Needed before step | Status |
|---|---|---|---|
| `.env` with `ANTHROPIC_API_KEY` and the Langfuse keys (the same as HW 3) | Petro | 29 | ✅ (HW 1, HW 3) |
| Docker Desktop (or another Docker engine with `docker compose`) on the laptop | Petro | 30 | ⬜ not checked |
| Read and approve the HW 4 spec; confirm the open questions of the brief (fallback kind, API budget, demo-key guards) | Petro | 29 | ⬜ |
| "ok" on the estimate of the HW 3 task-set runs that prove the asynchronous rewrite | Petro | 29 | ⬜ |
| "ok" on the estimate of the benchmark runs (≥ 20 requests, several runs) and of the HW 2 + HW 3 eval runs after the optimisation step | Petro | 36 | ⬜ |
| Decide how HW 4 is handed in: a link to the branch `hw4`, or a merge of `hw4` into `main` | Petro | 38 | ⬜ |
| The pitch: the problem in one minute, the demo scenario, a backup screen recording | Petro | 10.12 | ⬜ |

## 3. Steps overview

**Provisional from step 29 on.** The list below is the coding agent's draft from the brief and the
decisions of 05.12; Petro has confirmed only steps 27 and 28. Step 28 (the spec and the plan) fixes the
split, the order, the dates and the cut order, and this table is then rewritten from the plan.

| # | Step | Branch | Who / Petro's time | Points (HW criterion) | By | Status |
|---|---|---|---|---|---|---|
| 27 | Kickoff: `main` frozen, the `hw4` branch and the `hw4-` branch names in `GIT_RULES.md` and `CLAUDE.md`, `check.yml` on every push to a branch, the brief, this file | `hw4-step-27-hw4-kickoff` | review ~15 min | repository (2, part) | 05.12 | 🔄 PR #63 |
| 28 | Design: the HW 4 spec and the task-level plan, ADRs for the new principles, GLOSSARY, `.env.example` | `hw4-step-28-…` | read and approve ~45 min | — (everything below is checked against it) | 05.12 | ⬜ |
| 29 | The agent loop, its model client, its tools and the MCP client go asynchronous; the HW 3 task set at the same thresholds | `hw4-step-29-…` | review ~45 min; "ok" on the runs | 1: asynchronous client (part of 4) | 06.12 | ⬜ |
| 30 | API core: FastAPI application, `lifespan`, Pydantic schemas, JSON and SSE endpoints, API keys, tests through `dependency_overrides`; `Dockerfile`, `compose.yaml` with Redis, CI | `hw4-step-30-…` | review ~45 min; Docker installed | 1: endpoints, schemas, SSE, asynchronous client (4); Docker, compose, CI (2) | 07.12 | ⬜ |
| 31 | Redis: the answer cache, the rate limit per key, the daily budget per key | `hw4-step-31-…` | review ~30 min | 1: cache, rate limiting, budget (4) | 07.12 | ⬜ |
| 32 | Background jobs (202, `GET /jobs/{id}`) and the approval queue for `record_finding`; the HW 3 limits through the API | `hw4-step-32-…` | review ~30 min | 1: background job (2); 3: limits on the agent's actions (part of 2) | 08.12 | ⬜ |
| 33 | Guardrails: PII masking before the model and before the logs and the trace (+380 phone, ІПН), the injection check on the input and on retrieved text, the eval tasks, the threat model | `hw4-step-33-…` | review ~45 min | 3: PII (3), injection (3), threat model (part of 2) | 08.12 | ⬜ |
| 34 | Observability: one trace per API request with stages, tokens and cost; metrics by the four signals; one alert, shown firing | `hw4-step-34-…` | review ~30 min | 4: trace and metrics (3), alert (2) | 09.12 | ⬜ |
| 35 | Fallback when the provider is down, checked with the HW 3 fault flag; the architecture diagram | `hw4-step-35-…` | review ~20 min | 5: fallback (2), diagram (3) | 09.12 | ⬜ |
| 36 | Benchmark (TTFT, end-to-end, p50/p99, cold request, stages), the cost of 1,000 requests, the −30 % plan and one implemented step, HW 2 + HW 3 evals at the same thresholds | `hw4-step-36-…` | "ok" on the estimates; read the table ~20 min | 2: benchmark (4), plan and step (4) | 09.12 | ⬜ |
| 37 | Web UI: one static page served by the API, the demo key on the server | `hw4-step-37-…` | try it ~15 min | not graded in the case; course project: production features, the live demo | 10.12 | ⬜ |
| 38 | `REPORT-hw4.md`, README (how to run, diagram, threat model, what is not cached, the alert), the pre-submission check against the brief | `hw4-step-38-…` | read ~30 min | repository (2) | 10.12 | ⬜ |
| 39+ | Course project, after the pitch: `REPORT-Course-Project.md`, the business problem and its justification in the README, what the pitch showed | `hw4-step-39-…` | to be planned on 10.12 | course project (40 + 1) | 17.12 | ⬜ |

## 4. Steps

For every step: **goal · files · done when · open** (the plan) and **done** (the log, after the
merge). The entries of steps 29–39 are written when step 28 fixes the plan.

### Step 27 — Kickoff

- **Goal:** HW 3 is submitted, so `main` must stay as it is, and HW 4 needs a place to be collected, a
  rule for its branch names and the two documents every later step reads first.
- **Files:** `docs/GIT_RULES.md` (§2 naming, the checklist, the header, §1 on CI), `CLAUDE.md` (the
  Git rules, the stage list, the "Read before you work on…" table, the structure block),
  `.github/workflows/check.yml` (every push to a branch, where it was pushes to `main` only),
  `tests/test_ci_workflows.py` (one test for that trigger: 813 tests), `README.md` (one sentence on
  CI), `docs/hw4-brief.md` (new), this file (new), `docs/hw3-implementation-steps.md` (the frozen
  line; row 26.3 names its merge). Outside the files: the local tag `hw3-submitted` on 10aac24 and
  the branch `hw4` cut from `main`. No application code, prompt, task or run.
- **Done when:** `make check` green; the branch `hw4` exists on GitHub and the PR of this step has it
  as the base.
- **Open:** Petro's word to merge PR #63 into `hw4`. The five open questions at the end of the brief
  wait for the spec (step 28).
- **Done:** PR #63, base `hw4`. `main`, `hw4` and the tag `hw3-submitted` are 10aac24 on GitHub
  (`git ls-remote`, 05.12). `make check`: 813 passed, one test new (the push trigger of `check.yml`).
  - The push of this branch started `check` before the pull request existed, which is the new rule
    at work; the push of `hw4` started nothing, because `hw4` holds the old `check.yml` until this
    PR is merged.
  - An independent review against the Ukrainian originals found eight things, all fixed before
    the commit (section 9). No paid run: the PR touches no path of `evals.yml`.
  - Not done here: `docs/coding-agent-memory.md` is not refreshed with the HW 4 rules.

## 5. Run matrix and budget

| Run id | Step | Required | Cost estimate | Actual |
|---|---|---|---|---|
| — | | | | |

**API budget:** not confirmed (working assumption $10 for the whole of HW 4; the spec fixes it). Spent:
**$0**.

## 6. Deferred findings

Numbering continues from HW 3 (F33–F70 are in `hw3-implementation-steps.md`). Findings of HW 3 that
name stage 4 as the place to close them are taken up by the spec in step 28, each with the step that
closes it or the reason it stays open.

| # | Finding | Found in | Closed in | Status |
|---|---|---|---|---|
| — | | | | |

## 7. Risks

| Risk | What we do |
|---|---|
| Time: about 16 hours for the case, plus the asynchronous rewrite, the approval queue and the UI (the coding agent's estimate: 10–12 hours more), in five days | the spec sets a cut order; the graded items of the case come before what the case does not grade |
| The asynchronous rewrite changes the agent's behaviour | it is its own PR, first after the design; the HW 3 task set at the same thresholds is the gate; the HW 3 tests are converted, not weakened |
| Local CPU work (fastembed embedding and rerank) blocks the event loop | it runs in a thread or a worker, decided in the spec; the benchmark of step 36 shows the stage |
| Docker or Redis is missing on the laptop or behaves differently in CI | the prerequisite is checked before step 30; tests use no network and no real Redis unless CI starts one as a service |
| The demo key lets anyone who reaches the page spend the budget and approve findings | the same rate limit and daily budget as any key, one demo team, the limit stated in the README |
| The provider or the internet fails during the pitch | the fallback of step 35; a backup screen recording (Petro) |
| A paid run nobody asked for: `evals.yml` starts the live HW 2 evals (≈ $0.24) on every push to a pull request that changes one of its paths, whatever the base branch, and `uv.lock` is one of them. Every HW 4 step that adds a dependency (`uv add`) pays for it | dependencies are added in as few PRs as possible (FastAPI, Redis and the server in one step); each such PR states the expected runs in section 5 before it is opened; the spec decides whether `uv.lock` stays in the path filter |
| The lecturer opens `main` and sees HW 3 | the hand-in is decided before step 38; the README of `main` is not touched without Petro's word |

## 8. Plan change log

| Date | What changed |
|---|---|
| 05.12 | First version, written in step 27 before the spec. Decided by Petro on 05.12: the report names, the asynchronous agent, the approval queue, a simple Web UI with a server-side demo key, `main` frozen, the integration branch `hw4`, branch names `hw4-step-<n>-<slug>` (all in `hw4-brief.md`). Steps 29–39 are a draft until step 28 |

## 9. AI-first log

What the coding agent generated and what had to be corrected.

| Date | Step | What was generated | What had to be corrected | Commit |
|---|---|---|---|---|
| 05.12 | 27 | the kickoff documents and the `check.yml` trigger `[main, hw4]`, with a comment that every push of HW 4 work is checked | an independent review (a subagent with the originals) found eight things, all fixed on Petro's word before the commit: a unit branch pushed with no pull request was not checked, so the trigger became every branch, with a test; the brief had replaced the lecturer's example of a justification with a paraphrase and dropped three sentences; the "two copies" note named half of the differences | 791c1cb |
| 05.12 | 27 | three recommendations before any code: a hybrid (asynchronous RAG path, synchronous agent in a thread), the UI postponed until after 10.12, a login with a cookie session for the page | Petro overruled all three: the full asynchronous rewrite, the UI now, a server-side demo key. The recommended branch names `step-27-…` became `hw4-step-27-…` | — |

## 10. Pre-submission check (step 38)

Filled in by step 38 against the criteria table and the "What must be in the repository" list of
[`hw4-brief.md`](hw4-brief.md).
