# HW 4 brief — "Hardened Production System + Demo"

40 points, about 16 hours, deadline **10.12 19:30**. The course assignment as given (translated from
Ukrainian, carried over almost verbatim from `HomeWorks/HW 4 Hardened Production System + Demo.docx`),
kept here so that `CLAUDE.md` holds only what every session needs. The second half of this file is the
course project, which is graded apart from the case: pitch on 10.12, final submission **17.12 23:59**.
The working plan and status are in [`hw4-implementation-steps.md`](hw4-implementation-steps.md). The
design that implements the case is the HW 4 spec, written in step 28; until it exists, the decisions
already taken are listed at the end of this file.

> The five **HW steps** below are grading units. They are not the same as the numbered
> **implementation steps** (from 27) in `hw4-implementation-steps.md`, whose overview table maps one to
> the other.

> **Two copies of the assignment.** The lecturer's lesson folder holds the same case as
> `ai-engineeering-2/lesson-15-api-layer/block-4-case.md`. Where the two differ, this file says so:
>
> - only the lesson copy gives the hour of the deadline (19:30), the size (about 16 hours) and the
>   line "The exact dates are in the LMS schedule";
> - only the docx has the Stretch paragraph;
> - the report is `REPORT-HW4.md` in the docx and `REPORT.md` in the lesson copy; in this repository
>   it is `REPORT-hw4.md` (see "Decisions taken before the spec");
> - the threat model goes "in the README of HW 4" in the docx and "in the README" in the lesson copy;
> - the docx says "HW 1, 2, 3" where the lesson copy says "blocks 1–3".

## Goal

The agent of HW 3 works on your laptop. Now it is opened to other people: twenty clients send requests
at the same time, one of them repeats the same request in a loop, someone pastes "ignore previous
instructions" into a ticket, and at three in the morning the model provider answers 503. The case is
about the system living through this without burning the budget, and about you learning of a problem
before the user does.

```
client → API (key, limit, cache, stream, background jobs) → guardrails on input → the HW 3 agent
       → guardrails on output → answer
              ↘ trace, metrics, alerts ↙
              ↘ fallback, when the provider is down
```

This is the fourth and final slice of the same course project. Do not rewrite the code of HW 1–3 from
scratch: wrap it and harden it. What you build here goes into the course project that you present on
10.12 (see "Course project" below).

## HW steps

Each step builds on the corresponding lesson. Every requirement for the case when something goes wrong
needs a check: a test, a task in the evals, or a command in the README that can be repeated.

1. **API layer** (lesson 15, `ai-engineeering-2/lesson-15-api-layer`)
   - FastAPI endpoints over your system: an ordinary JSON answer and a streamed answer over SSE. Input
     and output schemas are described with Pydantic; a wrong request gets 422, not 500.
   - An asynchronous model call: `async def` with an asynchronous client created once in `lifespan`. No
     synchronous SDK and no `requests` inside `async def`.
   - A cache in Redis: the key holds everything the answer depends on (the normalised request, the
     model, the prompt version), there is a TTL, errors are not cached. Explain in the README what in
     your system must not be cached and why.
   - Rate limiting: a limit per API key in Redis, `INCR` and `EXPIRE` in one transaction, an excess
     gives 429 with `Retry-After`. Next to the request limit, a budget in tokens or money per key per
     day.
   - A long task in the background: 202 with a `job_id`, and the status through `GET /jobs/{id}`.
     Describe what happens to a job when the server restarts, and why you chose `BackgroundTasks` or a
     queue with a worker.
   - The minimum of a deployment: a `Dockerfile` and a `compose.yaml` (the service + Redis), GitHub
     Actions with tests on every push. The tests do not go to the network: the model is replaced
     through `dependency_overrides`.
2. **Cost and latency** (lesson 16, `ai-engineeering-2/lesson-16-performance-cost`)
   - A benchmark: TTFT (time to first token), end-to-end, p50 and p99 on at least 20 different
     requests, several runs, the first cold request apart. The latency is broken down by stage (search,
     rerank, model, tools) from the trace, not given as one number.
   - The cost of 1,000 requests from the real `usage`, with the embeddings of the request, the rerank
     and the judge, if there is one. Prices with the date they were checked.
   - An optimisation plan for −30 % of the cost (or of the latency, if cost is not the main thing), and
     at least one step of it implemented. A change is accepted only if the evals of HW 2 and HW 3 stay
     green at the same thresholds. A "before / after" table in `REPORT-HW4.md`.
3. **Guardrails and security** (lesson 17, `ai-engineeering-2/lesson-17-security-observability`)
   - A threat model: in the README (the docx: "the README of HW 4"), briefly, which of the three
     conditions of the "lethal trifecta" your system has (private data, untrusted content, an external
     channel) and what you did to break the combination.
   - PII: detection and masking before the model call and before the write to the logs and the trace.
     For Ukrainian data (a +380 phone number, the taxpayer number ІПН) write your own rules: ready-made
     libraries do not know them. A test: a request with personal data, and only masks in the trace and
     the logs.
   - Prompt injection: a check on the input and in the retrieved documents (a classifier, rules or a
     separate model), and above all a limit on the consequences: the output format is checked by code,
     and an action with a side effect does not happen because of text from a document. The eval set has
     an attack that is blocked and a normal request that passes.
   - Limits on the agent's actions: tools with minimal rights, confirmation by a human in the code, and
     the step and budget limits of HW 3 work through the API too.
4. **Observability** (lesson 17)
   - Tracing: every request is visible as a trace with its stages (search, model, tools, guardrails),
     tokens and cost. Langfuse, LangSmith, OpenTelemetry or your own JSON log with a shared `trace_id`,
     your choice.
   - Metrics by the four signals: latency, traffic, errors (among them the provider's 429s, guardrail
     blocks, the share of "I don't know" answers), saturation (limits, the queue, the budget used).
   - At least one alert that demands an action, described in the README: the condition, who receives
     it and what to do. Show that it fires (a screenshot, a log or a test).
5. **Architecture and failover** (lesson 18)
   - An architecture diagram of your system with the layers apart: retrieval / reasoning / memory /
     gateway / failover. A picture or Mermaid in the README.
   - A fallback when the provider is down: on a timeout or a 5xx from the main model the system moves
     to a spare model or provider, or degrades honestly (the cache, "try later"), and does not fall
     with a 500. The check: a test, or the fault flag of HW 3.

   Lesson 18 takes place on the day of the deadline, so step 5 does not need its materials: the diagram
   and one fallback, as described above, are enough.

Stretch (the docx only; no points, only if time remains): several agents with different roles; the A2A
protocol between them; agent evals in CI with a threshold (the block 2 CI may be reused); tracing in
Langfuse or LangSmith. For this project Langfuse is already built (HW 3, spec D16).

## Dates

| Date | What |
|---|---|
| 30.11, lesson 15 | The case is handed out; the API layer |
| 03.12, lesson 16 | Cost and latency |
| 07.12, lesson 17 | Security, guardrails, observability |
| **10.12 19:30**, lesson 18 | **Deadline of the case**; lesson 18; the course project pitches |
| 17.12 23:59 | Final submission of the course project (not a row of the case: added here from the course project rules below) |

The exact dates are in the LMS schedule (the lesson copy only).

**Petro, 06.12:** the course project is finished by 10.12 inclusive, together with the case, and not in
the week after the pitch. The course's own date of the final submission, 17.12 23:59, is unchanged.
Repeated on 07.12 with "nothing is dropped". What step 40 delivered is in
[`hw4-implementation-steps.md`](hw4-implementation-steps.md), section 4, step 40.

## Criteria (40 points)

| HW step | Item | Points |
|---|---|---|
| 1. API layer | Endpoints, schemas, SSE stream, asynchronous client | 4 |
| | Cache and rate limiting in Redis, a budget per key | 4 |
| | A background job with a status | 2 |
| | Docker, compose, CI with tests that use no network | 2 |
| 2. Cost and latency | Benchmark: TTFT, p50/p99, stages, the cost of 1,000 requests | 4 |
| | The −30 % plan and an implemented step, evals green | 4 |
| 3. Guardrails | PII: masking before the model and before the logs | 3 |
| | Prompt injection: a check and a limit on the consequences, an attack in the evals | 3 |
| | Limits on the agent's actions and the threat model | 2 |
| 4. Observability | A trace with stages, metrics by the four signals | 3 |
| | An alert that demands an action, shown firing | 2 |
| 5. Architecture | A diagram with the layers apart | 3 |
| | A fallback instead of a crash, with a check | 2 |
| Repository | README, one-command launch, keys not in code | 2 |

## Common mistakes (cost points)

The lecturers saw these in the cases of blocks 2–3.

- CI passes only on your laptop: the corpus or the index is not in the repository, and on a clean
  checkout everything fails. Check: clone the repository into an empty folder and run the CI command.
- CI thresholds far below the current values: metrics at 1.0, thresholds at 0.7, and the gate does not
  notice a regression.
- Internal data in a public repository through artefacts: `chunks.jsonl`, a cache or eval results hold
  the full text of the documents.
- Masking only before the model, with personal data left in the logs and the trace.
- A synchronous client inside `async def`: the tests are green, and under load the server serves one
  request at a time.
- A cache key made of the request text only: after a prompt change the cache returns old answers.
- An optimisation without evals: "40 % cheaper" with no check that the quality did not drop.
- An alert on everything, or no alert: an alert nobody reacts to does not count.

## What is not needed

A UI, Kubernetes, a cloud deployment, multi-region, perfect accuracy.

## Technical requirements

- Python 3.10+ (we use 3.12), one-command launch (`docker compose up` or `make run`).
- Keys only in `.env`; the repository holds only `.env.example`.
- Submission — a single link to the GitHub repository (public, or with access for the lecturer):
  https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor

## What must be in the repository

- the code of the API, the guardrails, the tracing and the fallback on top of the system of HW 1–3;
- `Dockerfile`, `compose.yaml`, `.github/workflows/`;
- `REPORT-HW4.md` — the benchmark, the cost, the optimisation plan with the "before / after" table, the
  guardrail checks (in this repository: `REPORT-hw4.md`);
- `README.md` — how to run, the architecture diagram, the threat model, what must not be cached, the
  description of the alert.

---

## Course project

**50 points + 1 bonus point for the presentation · pitch 10.12 · submission 17.12 23:59.** Carried over
from `ai-engineeering-2/lesson-15-api-layer/course-project.md`.

> **The points.** The lesson copy (07.12) gave 40 + 1: 10, 8, 10, 8, 4. The criteria table Petro
> showed on 12.12 gives 50 + 1: 12, 10, 12, 10, 6, with the same items and the same text of what
> is checked. The table below follows the one of 12.12 (patch 40.29).

The course project is the same system that you have been building from lesson 1: a RAG assistant, an
LLM service or an agent for the chosen task. The four cases were its slices: models and prompts, data
and retrieval with evals, an agent with tools, the production layer. No separate project is made from
scratch.

How does the course project differ from the sum of the cases? The cases checked separate techniques: is
there hybrid search, does the step limit work, is PII masked. The course project checks the product as
a whole: does the system solve a real problem, does it work as one thing from the request to the
answer, and can another person understand it, run it and trust it. So something else is graded: the
justification, the wholeness, the presentation of the repository, and how the system behaves in
production.

### The pitch on 10.12

Five minutes per student. That is little, so prepare in advance, and show the system live, not slides
about it.

1. **The problem** (about 1 min): who the user is, what hurts, how they solve it now. One number if
   there is one: how much time or money it costs.
2. **The demo** (about 2–3 min): one or two real requests from start to end. It is good if at least one
   production feature is visible: a streamed answer, an "I don't know" refusal, a blocked attack, a
   trace.
3. **Architecture and result** (about 1 min): the diagram of the layers and one or two numbers from
   your evals or benchmark.

Prepare a fallback: a screen recording or screenshots, in case the internet or the model provider fails
in that very minute.

### After the pitch, until 17.12

Seven days for what the pitch and the questions showed: a broken scenario, an unclear place in the
README, a missing metric. One link to the repository is submitted by 17.12 23:59.

### Criteria (50 points + 1)

| Item | What is checked | Points |
|---|---|---|
| Business problem and justification | Who the user is and which problem the system solves; why an LLM, RAG or an agent is needed here and not a simpler solution; how you will know the system is useful (a metric) | 12 |
| Presentation of the repository and README | Another person understands in 10 minutes what this is and runs it with one command; an architecture diagram; the limits of the system described honestly | 10 |
| Production features | API, cache, rate limiting, stream, background jobs, fallback, Docker and CI work together, not only apart in the cases | 12 |
| Observability, monitoring, security | Trace and metrics, an alert that demands an action, guardrails, PII masking, limits on the agent's actions | 10 |
| Quality and wholeness | Evals on the final version, an analysis of failures, the cost of 1,000 requests; the system works as one thing | 6 |
| **Bonus: presentation** | The pitch fits in 5 minutes, a live demo, the problem is clear | +1 |

### How to justify the problem

The item with the most weight, and the one most often written in general words. "An AI assistant for
lawyers, because AI is the future" is not a justification. A justification answers three questions:

- **Who, and what hurts.** "An accountant of a small business spends several hours every month looking
  through the clarifications of the tax service for answers to the same questions about rates."
- **Why AI.** Why a site search, an FAQ or a table of rules is not enough. If it is enough, that is an
  honest answer too, and then explain what the model gives on top of it.
- **How the benefit is measured.** The share of questions answered correctly with a source, the answer
  time, the cost of a request against an hour of a person's work.

### What must be in the repository

- the code of the system of blocks 1–4, started with one command;
- `README.md` — the problem and the user, the architecture diagram, how to run, example requests, the
  limits;
- `REPORT.md` — evals on the final version, the benchmark and the cost, the guardrail checks, the
  analysis of failures (in this repository: `REPORT-Course-Project.md`);
- a link to the slides or to a recording of the pitch (optional).

---

## Decisions taken before the spec (Petro, 05.12)

Taken in the conversation that read the assignment, before any design document. The HW 4 spec (step 28)
carries each of them as a numbered decision with its reason; this list is the record until then.

| Question | Decision | Why |
|---|---|---|
| Report file names | The case report is `REPORT-hw4.md`; the course project report is `REPORT-Course-Project.md`; `REPORT.md` stays the HW 1 report. The first paragraph of the README links both new reports | `REPORT.md` is taken by HW 1; lowercase `hw` is the pattern of `REPORT-hw2.md` and `REPORT-hw3.md`. The course texts send the lecturer to `REPORT.md`, so the README must point the way |
| The lesson practices 14–17 that were not finished | Not finished first. Their code is read as a reference at the matching step | The case is graded, the practices are not; five days to the deadline |
| Synchronous agent under an asynchronous API | The HW 3 agent loop is rewritten to `async`, with one asynchronous client created in `lifespan` | The assignment forbids a synchronous SDK inside `async def`. Chosen by Petro over a hybrid (asynchronous RAG path, the synchronous agent in a thread). The rewrite is accepted only with the HW 3 task set green at the same thresholds |
| Human confirmation of `record_finding` over the API | An approval queue: the tool stores its validated arguments as a pending approval and the job finishes; a person approves or rejects with a separate request; on approval the code calls the existing HW 3 write. The findings schema does not change; the CLI keeps its `[y/N]` | A queue survives a restart and a closed browser tab and needs no timeout; it is the pattern of the lesson 17 practice (`approvals.py`). Rejected: the API always read-only, a job paused until the answer, automatic writes |
| Web UI | In scope although the assignment lists a UI under "not needed": one static HTML page with JavaScript, served by the same FastAPI application. No framework, no build step, no extra service | Petro's decision; the pitch is a live demo. The page shows model output as plain text, so that a retrieved document cannot make the browser call another host |
| Authentication of the page | The page holds no key; the server substitutes a demo key | Petro: a key typed into a page is unsafe, and a server-side demo key is enough for a course demo. Programmatic clients still send `X-API-Key` |
| Git | `main` is frozen as submitted for HW 3 (tag `hw3-submitted`). HW 4 is collected on the branch `hw4`; unit branches are `hw4-step-<n>-<slug>` with `hw4` as the base of their PRs | HW 3 is submitted, and `main` stays what was submitted; the prefix makes the stage of a branch readable from its name (the reason for the prefix is the coding agent's reading, Petro gave none) |

### Open, to be decided in the spec

| Question | Working assumption (not confirmed) |
|---|---|
| The kind of fallback | Honest degradation: a cached answer if there is one, else 503 with `Retry-After`. No second provider (the stack has one paid model) |
| The API budget of HW 4 | $10 |
| The guards around the demo key | A demo-mode flag read from `.env`, on in `.env.example`; the demo key under the same rate limit and daily budget as any key and bound to one demo team; the limit stated in the README |
| A pointer at the top of `REPORT.md` to the course project report | One line, the file is not renamed |
| How HW 4 is handed in | A link to the branch `hw4`, or a merge of `hw4` into `main` on Petro's word |
