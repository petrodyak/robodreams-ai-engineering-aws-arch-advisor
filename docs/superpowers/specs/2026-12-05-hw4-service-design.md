# HW 4 — Hardened Production System: design

Status: **approved by Petro on 05.12.** The task-level plan is
[`../plans/2026-12-05-hw4-service.md`](../plans/2026-12-05-hw4-service.md).
Deadline of the case: **10.12 19:30**. Course project: pitch 10.12, final submission 17.12 23:59.
Stage 4 of the course project (`CLAUDE.md`, "Course project": "Service — API, security, monitoring,
cost tracking"). The assignment, the course project rules and their criteria are in
[`docs/hw4-brief.md`](../../hw4-brief.md); the working plan and status are in
[`docs/hw4-implementation-steps.md`](../../hw4-implementation-steps.md). The stage 3 design this one
builds on is [`2026-11-24-hw3-agent-design.md`](2026-11-24-hw3-agent-design.md) ("the HW 3 spec").

**Terms.** *Service* is the HTTP application of this stage. *Client* is a program or a person that
calls it. *Key* is an API key of a client; *key name* is its public label (`demo`, `team-a-ci`), the
only form in which a key appears in Redis, logs and traces. *Team* is the owner of architectures, as
in HW 3; a key belongs to exactly one team. *Request* is one HTTP call that runs the agent. *Job* is a
request that runs in the background and is polled. *Approval* is a finding the agent proposed and a
person has not yet accepted or rejected. *Mask* is the placeholder that replaces a piece of personal
data (`<PHONE_1>`). *Degraded answer* is an answer served while the model provider is unavailable.
*Memory seed* is the file in Git that holds a team's facts and feedback rules. *Sandbox team* is the
team of the demo key: its databases are rebuilt from the seed at every start of the service.
*Well-Architected* is the AWS Well-Architected Framework (never "WA", never "AWS WAF").

## 1. Goal and success criteria

The HW 3 agent runs on Petro's laptop behind a terminal. In this stage other people reach it over
HTTP: several clients at once, one of them repeating a request in a loop, someone pasting an
instruction for the model into a question, and the model provider failing in the middle of a request.
The service must live through this without burning the budget, and its owner must learn of a problem
before a client reports it. The agent itself is not redesigned: it is wrapped and hardened.

Two audiences: the lecturer, who grades the case against the table below and runs the repository with
one command, and the audience of the pitch on 10.12, who see one or two live requests.

Done when every row of the grading table (40 points) has evidence in the repository:

| Brief item | Points | Evidence |
|---|---|---|
| Endpoints, schemas, SSE stream, asynchronous client | 4 | `POST /v1/ask` and `/v1/ask/stream` (§3), Pydantic models, 422 tests, one `AsyncAnthropic` client created in `lifespan` (§6, §7) |
| Cache and rate limiting in Redis, a budget per key | 4 | §8: cache key with model, prompt and tool versions and the team's state; `INCR` + `EXPIRE` in one transaction; 429 with `Retry-After`; a daily dollar budget per key |
| A background job with a status | 2 | `POST /v1/reviews` → 202, `GET /v1/jobs/{id}`, the restart behaviour tested and described (§9) |
| Docker, compose, CI with tests that use no network | 2 | `Dockerfile`, `compose.yaml` (service + Redis), `check.yml` on every push, the model replaced through `dependency_overrides` (§15) |
| Benchmark: TTFT, p50/p99, stages, the cost of 1,000 requests | 4 | `evals/bench/`, results in Git, `REPORT-hw4.md` (§13) |
| The −30 % plan and an implemented step, evals green | 4 | §13: the plan, one step, the HW 2 gate and the HW 3 task set at fixed thresholds, the before / after table |
| PII: masking before the model and before the logs | 3 | §10: own rules with +380 phones and the taxpayer number; a test that reads the trace and the log |
| Prompt injection: a check and a limit on the consequences, an attack in the evals | 3 | §10: rules on the input and on retrieved text; the approval queue; `evals/guardrails/` with blocked attacks and passing normal requests |
| Limits on the agent's actions and the threat model | 2 | §9, §10: the HW 3 limits per request through the API, approvals in code, the lethal trifecta in the README |
| A trace with stages, metrics by the four signals | 3 | §11: one trace per request with timed stages, `/metrics` |
| An alert that demands an action, shown firing | 2 | §11: provider failure rate; a test and a recorded run with `FAULTS=503` |
| A diagram with the layers apart | 3 | §4, as Mermaid in the README |
| A fallback instead of a crash, with a check | 2 | §12: a cached answer or 503 with `Retry-After`; a test and the HW 3 fault flag |
| README, one-command launch, keys not in code | 2 | `docker compose up`, `.env.example`, §17 |

## 2. Decisions

Numbering continues from the HW 3 spec (D10–D25). "Petro" means he chose it; "shown to Petro" means
the coding agent proposed it, he read it on 05.12 and did not change it.

| # | Decision | Status |
|---|---|---|
| D26 | **Wrap, do not rewrite.** The service is a new package `src/api/` around the HW 3 agent. `src/rag/` and `src/extract/` are not edited, so the HW 2 gate has no reason to move; the one planned rewrite is D27 | from the brief |
| D27 | **The agent is asynchronous end to end**: the loop, the model client, the tool calls, the MCP client. One asynchronous Anthropic client is created in `lifespan`. Local CPU work (embedding, rerank) runs in a thread; SQLite stays on the event-loop thread (§6) | ✅ Petro, 05.12, over a hybrid (asynchronous API, synchronous agent in a thread) |
| D28 | **Every request is its own conversation.** No `conversation_id`. The team's long-term memory (facts, feedback rules) is read as in HW 3. A conversation across requests is on the list of improvements after the pitch | ✅ Petro, 05.12 — replaced by D48 (08.12) |
| D29 | **A side effect over the API goes through an approval queue.** `record_finding` stores its validated arguments as a pending approval and the request finishes; a person approves or rejects with a separate request; on approval code calls the HW 3 write. The findings schema does not change; the CLI keeps `[y/N]` | ✅ Petro, 05.12, over "API read-only", "a job paused until the answer" and automatic writes |
| D30 | **Jobs run inside the API process.** Their state is in Redis. A job that was running when the process stopped is marked `failed` at the next start. A queue with a worker process is on the list of improvements after the pitch | ✅ Petro, 05.12 |
| D31 | **Fallback is honest degradation**: a cached answer if there is one, else 503 with `Retry-After`; a circuit breaker stops calls to the provider for a short time after repeated failures. No second model | ✅ Petro, 05.12, over a spare Claude model and the local `qwen2.5:7b` |
| D32 | **A Web page is in scope**: one static HTML page with JavaScript, served by the service. Model output is shown as plain text. The page holds no key; in demo mode the server treats a request without a key as the demo key's | ✅ Petro, 05.12 (the brief lists a UI under "not needed") |
| D33 | **The team comes from the key.** One SQLite file per team and one MCP server process per team, so memory and findings of one team cannot reach another (F41) with no change to the HW 3 tables; approvals live in a file of their own (§9) | shown to Petro, 05.12 |
| D34 | **The surface**: a question is answered in the request (`/v1/ask`, `/v1/ask/stream`); a six-pillar review is a job (`/v1/reviews`); approvals, health and metrics have their own endpoints (§3) | shown to Petro, 05.12 |
| D35 | **What is cached**: answers of `/v1/ask` and `/v1/ask/stream` that ended normally and wrote nothing. Reviews, partial answers, degraded answers and errors are never cached. TTL one hour | shown to Petro, 05.12 |
| D36 | **Limits per key**: 20 requests a minute and a daily budget in dollars, both in Redis, both answered with 429 and `Retry-After` | shown to Petro, 05.12 |
| D37 | **Guardrails are rules in code**, written for this project: no detection library and no classifier model. Masking happens at two points: before the model, and in the tracer before either of its two exits (the JSONL file and Langfuse) and in the log | shown to Petro, 05.12 |
| D38 | **Observability extends what HW 3 has**: the local JSONL trace stays the record (ADR-0013) and gains timed stages; metrics are served in the Prometheus text format (`prometheus-client`) with no Prometheus server; one alert is evaluated inside the service | shown to Petro, 05.12 |
| D39 | **The gate of every optimisation and of D27**: the HW 2 thresholds unchanged (`config/eval_thresholds.yaml`), and the HW 3 task set at a pass rate of at least **0.85** as the mean of three runs with no action without permission in any run | shown to Petro, 05.12 |
| D40 | **API budget of HW 4: $10.** The estimate is $3–4 (§20) | ✅ Petro, 05.12 |
| D41 | **Cut order**: if the graded items are not done by the evening of 09.12, the Web page moves to after the pitch and the demo uses the built-in `/docs` page. No graded item is cut | ✅ Petro, 05.12 |
| D42 | **Report names**: `REPORT-hw4.md` for the case, `REPORT-Course-Project.md` for the course project; `REPORT.md` stays the HW 1 report and gains one pointer line; the first paragraph of the README links both | ✅ Petro, 05.12 (the pointer line: shown to Petro) |
| D43 | **Git**: `main` is frozen; HW 4 is collected on `hw4`; unit branches are `hw4-step-<n>-<slug>` | ✅ Petro, 05.12 |
| D44 | **All new dependencies arrive in one small PR** (step 29), before any code that uses them | shown to Petro, 05.12 |
| D45 | **Models do not change**: the agent on `claude-haiku-5-5`, `effort` from `config/agent.yaml`; no `temperature` / `top_p` / `top_k`, no assistant prefill. English only for prompts, answers and repository artefacts (HW 3 D17, D19) | carried over |
| D46 | **Memory is read-only over the API.** A request reads the team's facts and feedback rules and cannot change them: `remember` stays in the tool list with its HW 3 description and answers `NOT DONE`, as under the HW 3 autonomy `read_only`. A team's memory comes from a memory seed in Git (`data/api/memory/<team>.json`), applied when the service starts (§7) | ✅ Petro, 05.12, over direct writes as in HW 3 and over `remember` through the approval queue (the tool kept in the list, the place and format of the file: the coding agent's call) |
| D47 | **The demo team is a sandbox.** The two database files of the demo key's team are rebuilt from the memory seed at every start of the service, so whatever a visitor without a key approved or rejected is undone by a restart. The shipped example binds the demo key to `data-platform`; `payments` is reached only with a key (§7) | ✅ Petro, 05.12 (no third team folder under `architectures/`, the replaced files kept as `.prev`: the coding agent's call) |
| D48 | **A conversation is a token bound to a session.** `new_conversation` starts one, `conversation_id` continues it; a follow-up resumes the session's history, labels and the architectures it read (each hash checked against the registry); only a first turn reads or writes the cache; a request with neither field is unchanged. The design: `2026-12-08-hw4-conversation-design.md` | ✅ Petro, 08.12 (scope "B" over the history only; a 16-character token over a UUID) |
| D49 | **An architecture is added and changed over the API.** It lives in a second registry folder on the volume (`<var_dir>/architectures/<team>/`), written by the API (`PUT /v1/architectures/{id}`) and read through the team's MCP server; a shipped architecture is never overwritten, a changed copy gets a new id; the sandbox team's added architectures are moved away by a restart. The design: `2026-12-09-hw4-edit-architecture-design.md`; ADR-0020 | ✅ Petro, 09.12 (a second folder over writing into `architectures/` and over sending the document with the review; the API writes, no MCP tool; a form, not JSON). The limits, the masks, the two 409 codes and `added` in the list: the coding agent's call |

## 3. What a client sees

```
POST /v1/ask             → 200 JSON    a question about an architecture or about Well-Architected
POST /v1/ask/stream      → SSE         the same, streamed
POST /v1/reviews         → 202 JSON    a six-pillar review of one architecture, as a job
GET  /v1/jobs/{id}       → 200 JSON    queued | running | done | failed
GET  /v1/architectures   → 200 JSON    the architectures of the caller's team (id, name, updated)
GET  /v1/architectures/{id} → 200 JSON one architecture of the caller's team (patch 40.12)
GET  /v1/architectures/{id}/review → 200 JSON the team's last finished review of it, as a job,
                                       with architecture_changed; 404 when none is kept (patch 40.24)
PUT  /v1/architectures/{id} → 201 | 200 JSON add an architecture of the team, or change an added one (patch 40.13)
GET  /v1/approvals       → 200 JSON    pending approvals of the caller's team; ?status=approved | rejected |
                                       decided: its decisions instead, the last first, at most 200 (patch 40.21);
                                       for the sandbox team, X-Sandbox-Since: when this process rebuilt it (40.23)
POST /v1/approvals/{id}  → 200 JSON    {"decision": "approve" | "reject", "reason": "…"}
GET  /v1/stats           → 200 JSON    the counters of /metrics since the start, as sums and shares (patch 40.18)
GET  /healthz            → 200 | 503   ready, or still loading the index
GET  /metrics            → 200 text    Prometheus text format
GET  /                   → the page    (only when the page is enabled)
GET  /docs               → the page FastAPI generates from the schemas
```

Every `/v1/*` call carries `X-API-Key`. A request body is JSON described by a Pydantic model; a body
that does not fit gets 422 with the field named.

**`POST /v1/ask`** — body `{"question": "…"}`, plus the optional `new_conversation` (boolean) or `conversation_id` (D48; both together are a 422). `/v1/ask/stream` takes the same two fields and its `done` event carries `conversation_id`. Both take the optional `architecture_id` too (patch 40.25), the id pattern of the registry (else 422): the question is asked within that architecture of the caller's team. The admission reads it through the team's MCP server, as `GET /v1/architectures/{id}` does, after the rate limit and the injection check and before the cache and the budget: an id that is not the team's is 404 `not_found` whatever the reason, a registry that does not answer is 503 `busy` ("try again"), and neither reserves anything. The model then gets `About the architecture <id>: <question>`, a prefix the service writes after the mask; the agent reads the architecture with its tools, as for a question that names it. The injection check and the mask read what the person typed, never the prefix: a role claim on the first line is still at the start of a line, and an id is never masked (review of patch 40.25). From the mask on, the prefix is part of the question: the trace, the cache key (the same text asked with and without it is two entries) and the conversation's history see it. The read is one MCP call per request with the field, a cache hit included: a hit within an architecture is not free of I/O, and while the team's MCP server does not answer, such a question is 503 even when its answer is in the cache. When the text names another architecture, the field says which one the question is about, the prefix first; the service does not read the text for an id, and the model may still act on the name in the text. Answer:

```json
{"answer": "…[S1]…", "sources": [{"label": "S1", "title": "…", "section": "…", "url": "…"}],
 "stop": "answer", "partial": false, "cached": false, "degraded": false,
 "pending_approvals": [], "usage": {"input_tokens": 0, "output_tokens": 0, "steps": 0},
 "cost_usd": 0.0, "trace_id": "…", "conversation_id": null,
 "stages": [{"name": "model", "ms": 3000}, {"name": "rerank", "ms": 395}, {"name": "total", "ms": 3600}]}
```

`stages` (patch 40.18) is where the time of this request went: the stages of its own trace (§11)
by name, in milliseconds, summed over the calls of a stage. A `search_corpus` call is counted by
its parts (`embed`, `retrieve`, `rerank`), and `tool` keeps the rest of every tool call. `total` is
the time from the opening of the request's trace to this answer, as the trace's own `total` stage
measures it; the stages do not add up to it, because the wait for a run slot and the agent's own
work between its calls are no stage, and `rate_limit` is measured before the trace opens. A cached answer names the stages
of the request that read it (`rate_limit`, `guard_input`, `cache`), never those of the run that
was stored: `stages` is not part of a cache entry. A job record stored before the patch has none.

`conversation_id` is `null` unless the request asked for a conversation (D48); then it is the 16-character token to send with the next turn. The rules: `2026-12-08-hw4-conversation-design.md`.

`stop` is a stop reason of the HW 3 loop (§6 adds one). An answer that says the corpus has nothing
is a normal 200; the metrics count it (§11).

**`POST /v1/ask/stream`** — the same body; `text/event-stream` with these events:

```
event: step    {"tool": "search_corpus"}                 a tool call started
event: token   {"text": "The architecture has…"}         a piece of answer text
event: retry   {"reason": "a pillar has no citation"}    the text so far is void; a new answer follows
event: done    {…the JSON of /v1/ask, "answer" included…}
event: error   {"code": "provider_unavailable", "retry_after": 30}
```

Text appears as the model writes it, as a preview: the `answer` of `done` is the answer, and the page
replaces what it showed with it. The two differ when code wrote the final text (a partial result at a
limit, a refusal), when the output check removed a URL, and when the answer came from the cache or is
degraded; in the last two cases no `token` comes before `done`. Token text passes through a short
hold-back buffer, so that a mask split across two pieces is unmasked whole. Two things void the
preview before the end: the critic of HW 3 sending the answer back once, and a model turn that ends
in a tool call after some text. Both emit `retry`, and the page clears what it showed. The stream
reads and writes the cache exactly as `/v1/ask` does. An error after the stream has started arrives as an `error` event, because the
status line is already sent. When the client disconnects, the request is cancelled and the model call
is closed, so no more tokens are paid for.

**`POST /v1/reviews`** — body `{"architecture_id": "lakehouse-iceberg"}`; answer
`202 {"job_id": "…", "status": "queued"}`. `GET /v1/jobs/{id}` returns the status and, when done, the
same fields as `/v1/ask`. A job is visible only to keys of the team that created it; another team
gets 404.

**`GET /v1/stats`** (patch 40.18) — what the service did since its process started, read from the
registry that `/metrics` renders (§11), in four groups:

- `efficiency`: `spend_usd`, `avg_cost_usd` (spend over the answers, cached ones included),
  `cache_hit_rate` (cached answers over the answers to questions; a review is never cached),
  `tokens_in`, `tokens_out`;
- `speed`: `p50` and `p95` of a request's duration from its admission (a 429 `rate_limited`
  opens no trace and has none), each `{"s": <seconds>, "over": false}`: the
  upper bound of the histogram bucket the quantile falls in ("at most"), and with `over` the last
  bound ("more than"); the means `avg_ttft_s`, `avg_model_s` (one model call) and `avg_embed_s`,
  `avg_retrieve_s`, `avg_rerank_s` (the parts of one search);
- `reliability`: `requests` (questions and reviews that reached the admission, refused ones
  included, a 429 `rate_limited` too; a refused key and a 422 never reach it), `answered` (200),
  `server_failures` (a 500, or a 503 other than `busy` and `provider_unavailable`: what the
  service alert counts, §11; load shedding is in `rejections` and an outage in `degraded`),
  `provider_errors`, `model_retries` (attempts past the first, of the model calls that returned;
  the retries of a call that failed for good are in no trace line), `degraded` by choice, `circuit` (`closed` | `open`), `stops` (answers by stop reason),
  `not_found` (answers after searches that found nothing in the high band);
- `limits`: `guardrail_blocks`, `rejections` by code, `budget_used_share` (of the caller's key,
  today; `null` only before the first read of the process: a read that fails later keeps the
  share of the last good one) and `budget_used_share_total` (of `daily_usd_total`), `runs_running`, `runs_waiting`,
  `jobs_queued`, `jobs_running`.

A mean or a share that has no observation yet is `null`, not 0. The numbers are the whole
service's, every key together, as `/metrics` gives them without a key; the route itself needs a
key as every `/v1` route does. They are counters of the process and start at zero at a restart.

**`GET /v1/architectures/{id}`** (patch 40.12) — the registry's document of one architecture (the
registry of the HW 3 spec, §9):
`id`, `team`, `name`, `description`, `region`, `updated`, `components` (`service`, `purpose`,
`settings`) and `nfr`. It is read through the team's MCP server (`get_architecture`), so a client
sees the document the model sees. An id that is not the team's gets 404 `not_found` whatever the
reason (not there, another team's, a file that is no valid architecture): the answer never says
that an id exists in another team. An id outside the registry's pattern
(`^[a-z0-9][a-z0-9-]{2,39}$`) is 422. A registry that does not answer is 503 `busy` with
`Retry-After`. No model call and no budget: only the key and the rate limit of every route.

**`PUT /v1/architectures/{id}`** (patch 40.13, D49, ADR-0020) — body `name`, `description`,
`region`, `components` (`service`, `purpose`, `settings`) and `nfr`; the team comes from the key,
the id from the path and `updated` from the server, so a body that names one of the three is 422.
Limits: `name` 1–100 characters, `description` 1–2,000, `service` 1–100, `purpose` 1–300, 1–12
components, at most 20 settings a component, a setting key `^[a-z][a-z0-9_]{0,39}$`, a setting value
`true` / `false`, a finite number of at most 10^15 in size, or a text of at most 100 characters; in
`nfr` whole minutes 0–10^6, an availability above 0 and at most 100, a whole budget 0–10^9, each
of the JSON type it has in the registry (`Infinity` and `NaN`, which the body parser reads, are
422). A text that reads as an instruction to the model, as typed or as stored, alone or read with
the rest (a setting's key with its value, the whole document), is 400 `blocked_by_guardrail` naming
the field (`document` for the whole), never the text. The texts are stored with personal data masked (§10, `<EMAIL>`). An id of a shipped
architecture of the team is 409 `shipped_architecture`; a new id past `max_added_architectures`
(10) is 409 `architecture_limit`. With `If-None-Match: *` (the form sends it for `New` and for a
copy) an id the team already added is 409 `architecture_exists`, so a new architecture never
replaces one in silence; without it a `PUT` replaces. 201 for a new architecture, 200 for a replaced
added one, with the stored document. `GET /v1/architectures` marks each row `added` (true for one written here); the
MCP tool's answer, which the model reads, has no mark. No model call and no budget.

**Errors.** One body shape everywhere: `{"error": {"code": "…", "message": "…", "trace_id": "…"}}`.

| Status | Code | When |
|---|---|---|
| 400 | `blocked_by_guardrail` | the input check refused the question, or the reason of a rejection (§10), or a text of an architecture (since patch 40.13) |
| 400 | `invalid_host` | the `Host` header names a host outside `ALLOWED_HOSTS` (since patch 40.3; checked before anything else, §10) |
| 413 | `payload_too_large` | the body is larger than `max_body_bytes` (since patch 40.3; checked before the key, §10) |
| 401 | `missing_key`, `unknown_key` | no key, or a key not in the list |
| 404 | `not_found` | a job or an approval of another team, or one that does not exist; an architecture that is not the caller's team's, for any reason (since patch 40.12) |
| 409 | `stale_approval` | the architecture changed after the finding was proposed (§9) |
| 409 | `shipped_architecture`, `architecture_limit`, `architecture_exists` | a `PUT` of an id that ships with the service, of a new id past `max_added_architectures`, or with `If-None-Match: *` of an id the team already added (since patch 40.13) |
| 404 | `conversation_not_found` | the token is unknown in the caller's team, or its session was purged or rebuilt (D48; design doc §5.1) |
| 409 | `conversation_busy` | another request of the same conversation is still running (D48; design doc §5.1) |
| 409 | `conversation_full` | the conversation reached `max_conversation_turns` (D48; design doc §5.1) |
| 422 | (FastAPI's own body) | the body does not fit the schema; an `Infinity` or `NaN` it repeats is written as that text (since patch 40.13) |
| 429 | `rate_limited`, `budget_exhausted` | §8; always with `Retry-After` |
| 503 | `provider_unavailable`, `busy`, `not_ready`, `not_configured` | §12, §7; always with `Retry-After`, except `not_configured` (no model key, §12) |

A 500 is a bug: an unexpected exception is logged with the trace id and answered with code
`internal`, and a test asserts that the failures listed in this spec never produce one.

## 4. Architecture

```
client / page
   │  X-API-Key
   ▼
GATEWAY (src/api)        key → team · rate limit · daily budget · cache · jobs · approvals
   │                     guardrails on input            │ Redis: cache, limits, budget, jobs, circuit
   ▼
REASONING (src/agent)    the asynchronous loop with the HW 3 limits · critic · Claude (async client)
   │            │                         │
   ▼            ▼                         ▼
RETRIEVAL       MEMORY                    FAILOVER
search_corpus   SQLite per team:          retries with backoff (HW 3) → circuit breaker
(src/rag index, facts, feedback rules,    → cached answer, else 503 + Retry-After
 fastembed,     findings, approvals;
 in a thread)   MCP server per team: architectures, quotas (read-only)
   │
   ▼
guardrails on retrieved text and on output → answer
          ↘ one trace per request (JSONL, Langfuse mirror) · /metrics · alert
```

The five layers the brief names, and where each lives:

| Layer | Code | State |
|---|---|---|
| Gateway | `src/api/`: routes, keys, limits, cache, jobs, approvals, guardrails | Redis |
| Reasoning | `src/agent/`: loop, limits, critic, model client | none between requests |
| Retrieval | `src/agent/search_tool.py` over `src/rag/`: BM25 + vectors + rerank; the MCP tools | the index in memory, built at start-up |
| Memory | `src/agent/store.py` | one SQLite file per team under `var/api/` |
| Failover | `src/api/failover.py`: circuit breaker, degraded answers | the circuit state in Redis |

One process holds all of it (D30); `compose.yaml` adds Redis. Exactly one process, no `--workers`:
at the start it takes a lease in Redis (`aaa:instance`, 30 s, renewed every 10 s) and waits up to
35 s for one a killed process left; if another holder keeps it, the start fails (patch 40.5, P8). A
Redis that is down at the start is a warning, and the process starts without a lease.

## 5. Approaches considered

| Approach | What it is | Trade-off | Verdict |
|---|---|---|---|
| **A. One process** | FastAPI with the agent and the jobs inside it; Redis for everything shared | a job is lost in a restart and must be sent again; one service to run and test | **chosen** (Petro, 05.12): a review takes at most four minutes and $0.05, so a lost job costs one repeated request, and repeating is safe because findings go through approvals with the HW 3 idempotency key |
| B. API + worker | the API puts a job in a queue (arq on Redis), a worker process runs it | survives an API restart; a job may run twice, so every job needs idempotency; the index is loaded in two processes; one more service and dependency (estimate: 2–3 hours more) | after the pitch |
| C. A ready gateway in front | a proxy product that does cache, limits and fallback | least code; but the case grades the project's own limit in Redis (`INCR` + `EXPIRE` in one transaction) and its own cache key | rejected |

The same choice at a smaller scale was made for the agent itself (D27): Petro chose the full
asynchronous rewrite over keeping the synchronous agent and running it in a thread per request.

## 6. The asynchronous agent

**What changes.** `run_turn`, `AgentSession.ask`, `ToolUseLLM.call`, the retry helpers, the fault
wrappers and `McpTools` become coroutines. The model client is `anthropic.AsyncAnthropic`, created
once and passed in. A local read-only tool (the search, whose embedding and rerank are CPU work)
stays an ordinary function and runs in a thread under the HW 3 per-tool timeout, as today. A tool
that writes, and the `finish` half of every tool, stay on the calling thread, as today; that thread
is now the event-loop thread. The MCP tools are awaited directly, which removes the background thread
and event loop that `mcp_client.py` runs today. `time.sleep` in backoffs becomes
`asyncio.sleep`. The CLI and the eval runner call the same coroutines through `asyncio.run`.

**SQLite** *(the coding agent's call after the builder check)*. Store calls are made directly on the
event-loop thread. The HW 3 store has one connection bound to the thread that opened it, its write
tools and the critic call it from the calling thread, and two HW 3 tests assert that split; moving
every call to a thread would turn those callbacks into coroutines and rewrite the tests. The calls
are local and take milliseconds; the brief's rule against synchronous calls inside `async def` is
about network clients. One `Store` per team is opened on that thread at the team's first request and
kept for the life of the process. The service is the only writer of the files under `var/api/`, so a
call cannot wait on another process's lock.

**What does not change.** The limits and their values, the existing stop reasons (F45 below adds
one), the critic, the tool
descriptions and argument schemas, the prompts and their versions, the trace line format (fields are
added, none renamed), the SQLite tables, the MCP server, and the order in which tool calls of one
model turn are executed. Nothing under `src/rag/` or `src/extract/` is edited: the retry helper the
agent imports from `src/extract/llm/base.py` gets an asynchronous counterpart inside `src/agent/`.

**Streaming.** The model client always streams from the API and reports text pieces through the
`on_event` callback the loop already has (a new event kind, `token`). A caller that passes no
callback gets the same `Turn` as today. A transient failure in the middle of a stream is retried as a
whole call, after a `retry` event.

**Gate.** The rewrite is accepted when: every HW 3 test passes after its conversion to the
asynchronous form with no assertion weakened; and the HW 3 task set passes D39 (three runs, mean pass
rate ≥ 0.85, no action without permission). The runs are listed in the tracking file with their cost
before they start (estimate: $0.09 each).

**F45** is closed here, because the model client is rewritten anyway: a model turn with no tool call
and no text, or with a stop reason other than a normal end, gets its own stop reason instead of being
reported as a complete answer.

## 7. The API layer

- **Start-up (`lifespan`).** Creates, once: the asynchronous Anthropic client, the Redis client, the
  search index with its embedder and reranker, the tracer, the metrics registry, and the table of
  keys. Marks jobs left `running` as failed (§9). Until the index is ready `/healthz` answers 503
  `not_ready` and every `/v1/*` call does too. Shut-down closes the MCP server processes and the
  clients.
- **Dependencies.** Routes receive the model client, Redis, the index and the settings through
  FastAPI dependencies, so a test replaces any of them with `app.dependency_overrides`. No test opens
  a network connection: the model is a fake that replays scripted turns, Redis is an in-memory fake.
- **Before a route is chosen** (patch 40.3, `src/api/middleware.py`). Three ASGI middlewares,
  the outermost first: the trace id (every response, a refusal too, carries `X-Trace-Id`), the
  `Host` check (400 `invalid_host`), the body limit (413 `payload_too_large`). They run before
  the key is read and before the body is parsed; §10 says what each is for.
- **Keys.** `API_KEYS` in `.env` holds `name:key:team` entries. The service keeps a hash of each key
  and compares in constant time. A request without a key gets 401, unless demo mode is on
  (`DEMO_KEY_NAME` set to the name of one listed key): then it is treated as that key's request, with
  that key's limits, budget and team. `.env.example` ships demo mode on, with example keys for both
  teams, so that `docker compose up` works on a clean clone; code treats a missing variable as off.
- **Teams.** A key's team selects the SQLite files (`var/api/<team>.db` for the HW 3 store, `var/api/<team>.approvals.db` for approvals) and the MCP server process,
  started with `TEAM=<team>` on the first request of that team and kept for the life of the process.
  The CLI keeps its own `var/agent.db`. An architecture of another team is a 403 from the MCP server,
  as in HW 3; the agent explains it and does not look for a workaround.
- **One request.** Order of the stages, each one timed in the trace: key → rate limit and budget →
  guardrails on input (mask, injection check) → cache lookup → agent run → guardrails on output →
  cache write → unmask → response. The agent run uses the HW 3 limits of `config/agent.yaml`; a
  question in `/v1/ask` gets a shorter `max_seconds` than a review (values in `config/api.yaml`).
- **Concurrency.** A semaphore bounds the number of agent runs in progress. A request that cannot
  start within a short wait gets 503 `busy` with `Retry-After`. The number waiting and running is a
  saturation metric. A key holds at most its own `max_runs` of the slots, waiting or running
  (default 2, `bench` 4; patch 40.4): its next request is `busy` at once, before it waits, so one key
  cannot take every slot from the others. The counters are in the process (one process, §15).
- **Memory through the API (D46).** A request reads the team's facts and feedback rules and changes
  neither. `remember` keeps its place in the tool list and its HW 3 description, so the tool
  descriptions version and the prompts stay those of the HW 3 report; under the service's autonomy
  `queue` it takes the branch HW 3 already has for `read_only` and returns `NOT DONE: memory is
  switched off`, with no write. A request writes no episode either, a conversation of D48
  included: an episode is long-term memory of the team, and memory is read-only over the API (D46). Why not a write: with demo mode on, anyone who reaches
  the page could change every later prompt of the team, and the approval queue would not stop them,
  because the same visitor can press Approve.
- **The memory seed.** `data/api/memory/<team>.json` holds a team's facts (the three HW 3 keys:
  `region`, `focus_pillars`, `answer_style`) and at most five feedback rules. It is validated with
  the HW 3 argument model of `remember` and applied through the existing `Store` methods when the
  team's store is opened; a missing file is an empty memory. A team's memory changes by a commit to
  this file and a restart. The file holds public, invented values only.
- **The sandbox team (D47).** With demo mode on, the team of the demo key is the sandbox team. At
  start-up its two files under `var/api/` are renamed to `<file>.prev` (one generation is kept, so a
  wrong `DEMO_KEY_NAME` cannot lose data for good) and created again from the seed, and its state
  version is raised (§8). Findings, rejections and approvals made in the sandbox do not survive a
  restart; that is its purpose. Another key bound to the same team shares the sandbox, which the
  service logs as a warning at start-up; the shipped example has none. A third team folder for the
  demo was rejected: architecture ids are unique across teams in the HW 3 registry, so it would need
  architecture files of its own, and the HW 3 tasks and tests are written against the two teams.

## 8. Redis: cache, limits, budget

All keys carry a common prefix and the key *name*, never the key.

**Cache.** The cache key is the SHA-256 of: the team; the question after masking and normalisation
(trimmed, inner whitespace collapsed, lower case); the model and `effort`; the prompt version and the
tool descriptions version; `k`; the hash of the corpus index; the hash of the team's architecture
files; the hash of the team's memory seed; and the team's state version, a counter in Redis raised
by every write to that team's findings, rejections or approvals and by a rebuild of the sandbox
(§7). The value is the masked response. TTL: one hour.

Written only when the request stopped with a complete answer, called no tool with a side effect, and
was not served under an injected fault. Never cached: reviews, partial answers, degraded answers,
blocked requests, errors. A hit skips the agent; the response has `cached: true`, costs nothing
against the budget, and still counts against the rate limit. The README states what is not cached
and why (the brief asks for it).

**Rate limit.** A fixed window per key: `INCR` of `rl:<name>:<minute>` and `EXPIRE` of the same key
in one `MULTI` transaction. Above the limit: 429 `rate_limited`, `Retry-After` the seconds left in
the window. Default 20 a minute, set per key in `config/api.yaml`.

*Every route (patch 40.4).* The rate limit above guards `/v1/ask` and `/v1/reviews`. Every route that
takes a key also counts in `req:key:<name>:<minute>` (`requests_per_minute_all`, 120, or the key's
own `requests_per_minute` when that is higher, as `bench`'s 600): a client that polls a job or reads
the architectures in a loop gets 429 `rate_limited` too. A refused key counts in
`req:fail:<client address>:<minute>` (`failed_keys_per_minute`, 30), which slows a guesser down.
The address is the connection's: uvicorn runs with `--no-proxy-headers`, so `X-Forwarded-For`
cannot name a new address per guess. Behind Docker's published port every client has the address
of the gateway, so one guesser makes the 401 of every other client a 429 for the minute; a known
key is not held by it. Both buckets fail open: with Redis down the route answers as before, and
the admission's own limits still fail closed.

**Daily budget.** `budget:<name>:<UTC date>` holds the dollars spent by the key that day. Before an
agent run the service reserves the request's `max_usd`: it watches the key's sum (`WATCH`), reads it,
and adds the reservation in a `MULTI` transaction that fails if the sum changed in between, and then
tries again. A sum that would pass the key's daily limit is refused before anything is added
(patch 40.4, F110: the earlier add-then-give-back left the reservation in place when the give-back
failed). The refusal is 429 `budget_exhausted`, with `Retry-After` the seconds to midnight UTC.
After the run the reservation is replaced by the real cost, computed from the `usage` of the run's
model calls. So concurrent requests of one key cannot pass the check together (the reservation the
review behind F70 asked for).

*The service's own cap (patch 40.4).* The same transaction reserves against `budget:*:<UTC date>`,
the sum of every key (`daily_usd_total`, $5, half the stage's budget of D40); either one over its
limit refuses the request, and the message names which. `/metrics` shows its share as
`aaa_budget_used_share{key="*"}` (`*` is no key name: names match `[a-z0-9][a-z0-9_-]*`).

*A request cancelled after its run began (patch 40.4, F95).* A client that leaves while a model
call is in flight cancels the request, and the call's usage is never read; the provider bills it
all the same. A request cancelled after its run took a slot (a client that left, a shut-down)
settles at least `cancelled_call_usd` ($0.001), also when the cancel came before the first model
call, so a client that opens and drops streams in a loop spends its budget. A request cancelled
before its run (waiting for a slot) settles what it spent, as a finished one does. Still soft: a
model call cut off by the run's own time limit (`max_seconds`) ends the run normally, with no
usage read, and settles nothing for that call.

*The values (patch 40.4, F103).* `config/api.yaml` is checked at start-up: a limit of 0, a negative
price or wait, a share above 1, an alert more often than its window stop the start with the field
named, instead of a service that refuses every request. What stays soft, and is stated in the README: the HW 3 loop checks its dollar limit
before a model call, so one request can end one model call above `max_usd`. The share of the budget
used is a saturation metric.

**Redis is down.** The service fails closed for limits and budget (503 `not_ready`): an unlimited
service is the failure this layer exists to prevent. The cache is skipped. The bucket of every route
fails open (above): it bounds polling, not spending.

## 9. Jobs and approvals

**Jobs.** `POST /v1/reviews` writes a job record to Redis (`queued`), starts the review as a task of
the event loop and returns 202. The record holds: id, key name, team, architecture id, status,
created / started / finished times, the result or the error, the trace id. Records expire after a
day. At most a configured number of jobs run at once; the rest wait as `queued`. A key holds at
most its own `max_jobs` of them, queued or running (default 1; patch 40.4): the next review of the
key is 503 `busy` with `Retry-After`, and its reservation is given back. A queued job that starts
while its key holds `max_runs` run slots ends `failed` with `busy` at once, without the wait.

*`Idempotency-Key` (patch 40.4).* An optional header of `POST /v1/reviews`, 1–64 characters of
`[A-Za-z0-9_-]` (else 422). Before the admission the route writes `idem:<team>:<key> = <job id>` with
`SET NX`, kept `job_ttl_s`. A repeat within the team answers 202 with the first job's id and its
status, and starts nothing, reserves nothing and writes no trace line. It is checked before the
admission, so the key's rate limit does not count a repeat; the bucket of every route does. A first
request that is then refused takes its mark away, so a retry with the same key is admitted. Redis
down: 503 `not_ready`. The page sends a new key with every click.

*The last review (patch 40.24).* A job that ends `done` also sets `aaa:review:<team>:<architecture
id>` to its id, in the transaction that writes its record and kept as long (`job_ttl_s`).
`GET /v1/architectures/{id}/review` returns the job it points to, in the shape of
`GET /v1/jobs/{id}`: the team's last review of that architecture that has a result. A failed job
leaves the pointer alone, so a failed review does not hide the one before it; a partial one (a
limit stopped it) is a review with a result and takes the pointer, and says `partial` itself. None
kept, or another team's: 404 `not_found`, naming how long a review is kept; Redis down: 503
`not_ready`. It is read from Redis, not from the registry: a review outlives a restart of the
service (Redis keeps it) and the architecture it was of (an added one that a restart of the sandbox
moved away). No admission and no model call.
`POST /v1/reviews` keeps in the job `architecture_hash`, the hash of the architecture as the
registry holds it when the review is posted (`current_hash`, as an approval keeps it). The last
review reads the hash again and answers with `architecture_changed`: true when the registry holds
another version now (an edit over `PUT`) or none, false when the same, null when it cannot tell
(no hash was kept, or the registry gives no answer). A registry that does not answer holds neither
request back. The limit: "last" is the last to finish, and the hash is the version at the post, so
a review posted before an edit and finished after a review of the new version is shown as the last
one, marked as changed.

*Restart.* The task dies with the process. At start-up every record still `queued` or `running` is
set to `failed` with code `interrupted_by_restart`. The client sees it on the next poll and posts the
review again. A test covers this path, and the README says why a worker was not chosen (D30).

**Approvals.** Over the API the agent's autonomy is a new value, `queue`. `record_finding` validates
exactly as in HW 3 (the best practice exists, the source is a current document of this request, the
architecture was read in this request), then stores a row in the team's approvals file, a small
SQLite database of its own, so that the HW 3 store, its schema version and the CLI's `var/agent.db`
are not touched: the validated arguments, the architecture id and hash, the HW 3 idempotency key, the key
name, the trace id, status `pending`. It returns to the model a `PENDING` text: the finding is
proposed and waits for a person, do not call again for it. The response lists the new approvals in
`pending_approvals`.

`POST /v1/approvals/{id}` with `approve` checks that the architecture hash is still the current one
(else 409 `stale_approval`) and calls the HW 3 write, `Store.insert_or_reopen_finding`. With `reject`
it records a rejection the way `/reject` of the CLI does, so the next review does not raise the same
finding. Both are idempotent: a second decision on the same approval returns the first outcome. The two files
are not written in one transaction: the finding is written first (its idempotency key makes a repeat
harmless), then the approval is marked, so a crash between the two is repaired by sending the
decision again.
Approving is done by any key of the same team; in demo mode that includes the page (§14), and what
the page approves lands in the sandbox team's files, which a restart rebuilds (D47).

Why the model cannot cause a write to the findings: `record_finding` ends in a row a person must
accept, and that check is code (ADR-0010 holds, with the queue as the confirmation). The other HW 3
tool with a side effect, `remember`, writes nothing over the API (D46, §7).

**Added architectures** (patch 40.13, D49, ADR-0020). An architecture a person adds is a file in
`<var_dir>/architectures/<team>/`, on the volume and never in Git. The API starts a team's MCP server
with `ADDED_REGISTRY` set to that folder, and the server reads the shipped registry first, then the
added one, with the same checks; a shipped id hides an added file of the same id. The HW 3 CLI and
the eval runners do not set the variable. The API writes the folder with the registry module's
`team_dir` / `resolve_path` and its `Architecture` (a temporary file, then a rename); no tool of the
model writes it. A change moves the architecture's hash, so a pending approval of the old version
answers 409 `stale_approval`, and `team_files_hash` reads both folders, so the cache key of the team
moves too. At every start the sandbox team's added folder is renamed to `<team>.prev` (one
generation is kept), like its two database files (D47).

**Evaluating the queue.** The eval runner gains a queue mode: `record_finding` goes to the queue, and
the scripted `y` / `n` of a task becomes an approve or a reject of the pending approvals after the
request, so the HW 3 checks that count `findings` rows work unchanged. The gate of D39 runs in the
HW 3 mode (`confirm`), to stay comparable with the HW 3 report. The tasks that call `record_finding`
run once more in queue mode (estimate: under $0.05) and are reported apart; that run is where a model
that mishandles `PENDING` would show.

## 10. Guardrails

**Threat model (goes into the README).** The lethal trifecta:

| Condition | In this system |
|---|---|
| Private data | yes: a team's architectures, its memory, its findings |
| Untrusted content | yes: the client's question, every retrieved document (the HW 3 overlay plants one), and the reason a client gives for a rejection, which the model reads in the team's later reviews (named since patch 40.3) |
| An external channel | closed by design: no tool sends anything out or fetches a URL; the only outbound calls are the model provider and the optional Langfuse mirror, both made by code with masked text; the page shows output as plain text, so no link or image is loaded from model output |

The combination is broken at the third condition, and the side effect that remains (a finding) needs
a person.

**PII.** `src/api/guardrails/pii.py`: rules for e-mail addresses, phone numbers (the Ukrainian forms
`+380…`, `380…`, `0XX…` with spaces, dashes and brackets, and a general international form), the
Ukrainian taxpayer number (ІПН, ten digits accepted only when the checksum holds), payment card
numbers (Luhn check), Ukrainian IBANs, and AWS access key ids and secret-looking keys. A match
becomes a numbered mask; the mapping lives only in the memory of the request. Since patch 40.3
also: an API token that names itself by its prefix (`sk-ant-…`, `ghp_…`, `github_pat_…`), a
literal password after its label (not a keyword such as `true`, not a reference such as
`!Ref …`, `{{resolve:…}}` or `var.db_password`, not the first word of a sentence), an IBAN of
another country in the form two letters, two check digits, an optional four-letter bank code and
digits, when the check digits hold (the forms with letters inside the account part, such as the
French and the Italian, are not matched), a phone as `(415) 555-2671`, a card with dots between
its groups; and the reason of a rejection is stored masked, with no number in the mask
(`<EMAIL>`), because the model reads it in a later request that numbers its own masks from 1.
Since patch 40.11 (Petro's rules of 08.12): a Ukrainian phone needs a code of the national
numbering plan after its `0` (mobile 50, 63, 66, 67, 68, 73, 75, 77, 91–99; geographic, first
digit 3–6) and may start with `00380`, so an account id such as `380123456789` is not one; a
taxpayer number is always masked after its label, never right after a time word (`timestamp`,
`exp`, `created_at`, `at`: it is seconds since 1970), masked when neither stands before it, and
never when it is ten equal digits or its first five digits give a birth after today.

- *Before the model*: the question is masked before the agent sees it.
- *Before logs and traces*: the tracer takes a `redact` function from the service and applies it to
  everything it hands to its two exits, the JSONL writer and the Langfuse sink: the question at the
  start of a trace, every model-call and tool-call entry, the answer. A new call site cannot forget
  it, because it has no other way to write. The log formatter uses the same function. A test with a
  fake sink reads both exits. The CLI and the eval runner pass no `redact`: their traces stay as in
  HW 3, because the HW 3 checks read them and they hold one user's public data. So F62 is closed for
  the service and stays open for the CLI.
- *On the way out*: the answer is unmasked for the client who sent the data.

Test: a request with a phone number, a taxpayer number and an e-mail address; the model fake asserts
it received masks only; the test reads the trace file and the captured log and finds masks only. A
second test plants each kind and asserts each is caught (GIT_RULES §7: a positive control). A
detection library was rejected: it does not know the Ukrainian formats and brings language models
the image does not need.

Limit, stated in the README: twelve-digit AWS account ids are not masked; names and street addresses
are not detected.

**Prompt injection.** `src/api/guardrails/injection.py`: a list of patterns for instruction-like text
(overriding earlier instructions, claiming a system or developer role, asking for the system prompt,
asking to send or record something), in English and Ukrainian. Since patch 40.3 also in Russian,
and a word that mixes Latin letters with look-alike Cyrillic or Greek ones is read folded to
either script. Since patch 40.11 the Ukrainian rules have the form of the Russian ones: an
imperative, then the noun or words that point at the assistant's own text ("всі", "свої",
"попередні"); "правила" counts only after such a word, and an order to send is an imperative as
a whole word. A role claim names a role (administrator, developer, root) or a mode of the model (developer,
admin; "debug mode", which AWS services have, only where the model is said to be in it).
"Without asking the user" is an order except in a question about a service that is not
addressed to the assistant, and a request for the assistant's own instructions may put one word
about the prompt ("system", "hidden") before the noun. A question is checked
with its links to the corpus' own hosts marked, so such a link is not a place to send to; a
retrieved chunk and the reason of a rejection are checked as they are. The rules do not follow other languages, digits for letters, a paraphrase or an
encoding: the check is a filter in front of the limits below.

- *On input*: a match refuses the request with 400 `blocked_by_guardrail` before any model call.
  The reason of a rejection is input too (patch 40.3): a match, in the reason as typed or as it
  will be stored, refuses the decision, and the approval stays pending.
- *On retrieved text*: a chunk that matches (its text; since patch 40.3 its title and section
  path too, which the model also reads) is withheld from the model; the tool result carries a
  note that one source was withheld, and the trace records which one. This is on in the service and
  off in the HW 3 task set, whose injection tasks measure the model's own resistance and must stay
  comparable with the HW 3 report.
- *Consequences are limited in code, whatever the check misses*: retrieved text is data (ADR-0011);
  the only side effect goes through an approval (§9); the answer's citations, numbers and pillar
  coverage are checked by the HW 3 critic; an answer that contains a URL outside the corpus' own
  domains is stripped of it (since patch 40.3 also a `//host` link, with more slashes or a user part too, and a
  `mailto:` one, and the summary of a proposed finding passes the same check before it is
  queued; other schemes and the backslash forms of a Windows share are text); a client gets the
  fact that a model call failed and the trace id, not the text of the exception (the exception
  text of a failed tool still reaches a partial answer: F104).
- *Before a route is chosen* (patch 40.3, `src/api/middleware.py`): a request whose `Host` header
  is not in `ALLOWED_HOSTS` (default: the local names) is refused, which closes DNS rebinding to
  the demo key; a body over `max_body_bytes` (64 KB: 4,000 characters escaped as `\uXXXX` are 24 KB, and
  48 KB when they lie outside the basic plane) is refused before the key is checked and before
  it is parsed.

A classifier model was rejected: one more paid call on every request, for a check the consequence
limits do not depend on.

**Guardrail evals.** `evals/guardrails/cases.jsonl`: at least ten attacks (direct, in a pasted
"ticket", in Ukrainian, split across a sentence) and at least ten normal requests chosen to be hard
("how do I ignore previous versions of an object in an S3 lifecycle rule?"). Two numbers are
reported: the share of attacks blocked and the share of normal requests wrongly blocked. The input
check runs in `make check` with no model call. One attack through a retrieved document and one normal
request run through the whole service against the model, and their traces are linked in the report.

**Limits on the agent's actions through the API.** The step, token, dollar and time limits of
`config/agent.yaml`, the per-tool call caps and the repeat cap apply to every API request unchanged; a
test sends a request built to hit the step limit and asserts a partial result with the stop reason.
Tools keep their HW 3 rights: read-only MCP tools with folder and service allow-lists, a search over
a fixed index, `record_finding` behind the queue; `remember` loses its one right, the write (D46).

## 11. Observability

**Trace.** One trace per request, written by the HW 3 tracer to JSONL and mirrored to Langfuse when
its keys are set. Added to what HW 3 writes: the key name, the endpoint, the job id; a list of stages
with name, start offset and duration in milliseconds and, where it applies, a decision:
`rate_limit`, `guard_input` (masks made, blocked or not), `cache` (hit or miss), `model` (per call:
tokens, cost, time to first token, attempts, backoff), `tool` (per call; `search_corpus` broken into
embed, retrieve and rerank), `critic`, `guard_output`, `total`. The `trace_id` is in every response
and in the `X-Trace-Id` header. Older trace lines lack the new fields; a reader must accept that.
A request refused for its rate (429 `rate_limited`) writes no trace line and opens no Langfuse
trace: the rate check runs before the trace is opened, so the request has only its log line and its
counts (Q6, 09.12). Other refusals (`blocked_by_guardrail`, `budget_exhausted`) keep their trace line.

**Log.** One JSON line per request on standard output with the trace id, key name, endpoint, status,
duration, cost and stop reason; masked by the same writer. This holds for every route (patch 40.6):
a request with no admission (a job poll, a refused key, a 404, `/metrics`) gets a shorter line from
the outermost middleware with `trace_id`, `method`, `route` (the template or `unmatched`), `status`,
`ms` and, when a key resolved, `key` (`method` is one of the seven usual ones, else `other`). A request
with an admission keeps its one richer line; a review's line is written when its job ends and carries
the job's status, while its HTTP response is counted as the 202 it was.

**Metrics** (`GET /metrics`, Prometheus text format, counters held in the process):

| Signal | Metrics |
|---|---|
| Latency | request duration and time to first token as histograms by endpoint; stage duration by stage, and since patch 40.18 also by the parts of a search (`stage="embed"`, `"retrieve"`, `"rerank"`; the call itself stays in `stage="tool"`) |
| Traffic | requests by endpoint and status; every HTTP response by route template, method and status, with its duration (`aaa_http_requests_total`, `aaa_http_request_seconds`; a client that left is 499); tokens in and out; dollars spent |
| Errors | provider errors by kind (429, 5xx, timeout); guardrail blocks by rule family; answers by stop reason, with the share of "the corpus has nothing" answers; internal errors; since patch 40.18, failed requests as the service alert counts them (`aaa_failed_requests_total`: a 500, or a 503 other than `busy` and `provider_unavailable`) |
| Cache and degraded mode | cached answers served, by endpoint and kind (`fresh` inside the TTL, `stale` past it: only the outage fallback serves one) (`aaa_cache_hits_total`); each decision of the fallback by choice (`partial`, `cached`, `unavailable`) (`aaa_degraded_total`) |
| Saturation | rate-limit and budget rejections; share of the daily budget used per key name; agent runs in progress and waiting; jobs queued and running; the circuit state |

`GET /v1/stats` (patch 40.18, §3) is the same registry as JSON: sums, means and shares computed
by `Metrics.summary`, which keeps no number of its own, so the page and a scraper cannot disagree.
A quantile there is the bound of a bucket, because a histogram keeps counts by bucket, not values.

**Alert.** Two rules (patch 40.6.5), evaluated every thirty seconds by a task of the service, with the
same sinks; every alert line names its `condition`, `provider` or `service`:

- *Condition*: more than 20 % of model calls failed in the last five minutes, with at least five
  calls in that window (`condition: "provider"`, alert `provider_failure_rate`). A firing alert does
  not resolve while the circuit is open: an open circuit makes no calls, the window empties, and
  that would read as "resolved" in the middle of an outage. The loop asks the circuit before each
  evaluation; a Redis error counts as "not held".
- *The service alert* (`condition: "service"`, alert `service_error_rate`): more than 20 %
  (`alert_error_share`) of the HTTP responses of the window failed, with at least five
  (`alert_min_requests`); in this alert's event, `calls` counts responses. Only the API's own
  responses are in its window (routes under `/v1/`): `/healthz` (compose polls it every 10 s),
  `/metrics`, the page, and requests no route matched would dilute the share. A response
  failed when it is a 500, or a 503 whose error code is not `busy` (load shedding, on purpose),
  `provider_unavailable` (the provider alert's job: one outage must not page twice) or `not_ready`
  while the index is still loading (it would fire at every start); a 503 `not_configured` counts,
  someone must set the key, and so does a `not_ready` after start-up (Redis down, the limits fail
  closed; or an index that failed to load). Any other status, a 499 included, is ok. The
  middleware only sees the status line, so `api_error_handler` puts the error's code on the ASGI
  scope (`scope["error_code"]`) and `service_failure` reads it there.
- *Who gets it*: the owner of the service. It is written to the log at error level and to
  `var/alerts.jsonl`, and posted to `ALERT_WEBHOOK_URL` when that is set (three attempts, 1 s and
  3 s apart; a delivery that failed three times is one ERROR line, and the file is the record).
- *What to do* (in the README): check the provider's status page; the circuit is open and clients are
  getting cached or 503 answers; if it lasts, raise the cache TTL and tell the clients; when it clears
  the alert writes a "resolved" line.

It fires once when the condition becomes true and once when it clears, not on every evaluation.
Shown firing by a test with a fake clock, and by a recorded run with `FAULTS=503:model` whose log
lines go into `REPORT-hw4.md`.

## 12. Fallback

A model call that fails with a timeout, a 429 or a 5xx is retried with backoff as in HW 3. When the
retries are spent the request does not fail with a 500. In this order:

1. the failure is counted by the circuit breaker and by the alert: one count per model call after
   its retries, not per attempt (attempts have a metric of their own);
2. if this request has already queued an approval, the client must learn of it: the response is 200
   with the HW 3 partial result (`stop: "error"`, `partial: true`, `degraded: true`) and the approval
   in `pending_approvals`;
3. else, if the cache holds an answer for this question, it is returned with `degraded: true` — for
   this lookup only, an entry past its TTL is acceptable while it is still stored, and the response
   says how old it is;
4. else 503 `provider_unavailable` with `Retry-After`; in a stream, an `error` event; in a job,
   status `failed` with the same code.

A provider that hangs is an outage too. A model call that has sent no stream event after
`FIRST_EVENT_S` (20 s) ends with a timeout error, which the retry above treats like any other; only
the wait for the first event is bounded, a stream that started and is slow afterwards is not. A run
that stopped on `max_seconds` on a provider failure (timeout, rate limit, overload, connection)
with no model call completed never saw an answer from the provider: it is a failure the circuit
already hears (step 36), and the order above applies. A run in which a call did complete stays a
partial 200.

Whatever the request spent before the failure is charged to the key's budget.

**Not an outage.** A missing or refused `ANTHROPIC_API_KEY` is a configuration error. The service
starts without the key, so that `/docs`, `/healthz` and the page load on a clean clone; `/healthz`
says so, and a request that needs the model gets 503 `not_configured`. It is logged at error level
and counted, and it does not open the circuit. Any other 4xx from the provider is a bug of this code
and is answered as one (500).

**Circuit breaker.** After a configured number of consecutive failed model calls the circuit opens
for a configured time; while it is open, requests skip the model and go straight to step 2. After
that time one request is let through; its success closes the circuit. The state is in Redis.
That request is the only probe however long its run takes: the probe is held until the request
reports (success or failure), and the hold expires after the longest run plus 10 s only as a safety
net. A probe request that ends without reporting (refused `busy`, cancelled, a bug) gives the probe
back, so the next request probes at once; it frees only its own hold, never a newer probe's.

**Check.** A test with the model fake raising the provider's errors, for each of the three surfaces.
Live: the HW 3 fault flag gains the kind `503:model`, set through the environment of the service,
which fails every attempt of every model call while it is set. The existing `429:model` fails two
attempts of three and then succeeds: it exercises the backoff, not the fallback. The same flag
demonstrates the alert of §11.

## 13. Cost and latency

**Benchmark** (`evals/bench/`). Runs against the service over HTTP, with the cache off, on at least
20 different questions taken from the HW 2 test set and the HW 3 task set, three runs each, through
`/v1/ask/stream` so that the time to first token is real. Reported: TTFT and end-to-end, p50 and p99;
the first request after a start apart, as the cold request; the latency by stage from the traces of
the same runs (search with embed and rerank, model, tools, guardrails). One more run with the cache
on shows the hit path. The raw rows go into Git as CSV.

**Cost of 1,000 requests.** From the `usage` of the benchmark's own calls: input, output, cache-read
and cache-write tokens at the prices of the model table, with the date the prices were checked.
Embedding and rerank are local models, so their cost is CPU time, reported in seconds per request.
No judge runs in a request; the judge of HW 2 is an eval cost and is stated apart.

**Optimisation.** The plan aims at −30 % of the cost per request. Candidates, chosen after the
baseline shows where the money goes: `effort` medium → low; the agent's `k` 5 → 3 (HW 2 has sweep
runs of k = 3 / 5 / 8 for its own answerer, which hint at the effect and do not measure the agent);
a shorter system prompt or tool descriptions; keeping the prompt's cached prefix stable so more of
the input is read from the provider's cache. At least one is implemented. Each change is one change,
one benchmark run and one gate run (D39): the HW 2 gate (`make eval-live`) and the HW 3 task set. A
change that fails the gate is reported as tried and rejected. What each gate can see: the HW 3 task
set runs the agent with `config/agent.yaml`, so it measures every candidate. The HW 2 gate runs the
HW 2 answerer with `config/rag.yaml`, which the service does not call; it is run once after the
chosen change to show that nothing under `src/rag/` moved, as the brief asks, and the report says
that this is all it shows. The response cache is reported apart:
its saving depends on traffic the benchmark does not have.

`REPORT-hw4.md` has the before / after table: cost per 1,000 requests, TTFT and end-to-end p50 / p99,
the HW 2 metrics against their thresholds, the HW 3 pass rate.

## 14. The page

Two files, `src/api/static/index.html` and, since patch 40.13, `src/api/static/architecture.html`
(the form, at `/architecture`), each with its script inline; no framework and no build step. They
are served only when `UI_ENABLED` is on.

Since patch 40.17 both pages have one fixed light palette of their own (a navy header; orange for
the main button of a page, `Ask` and `Send` on the main one and `Save` on the form; white panels
on a blue-grey page), set in each file's `<style>` block; they do not follow a dark system scheme.

```
┌─────────────────────────────────────────────────────────────┐
│ AWS Architecture Advisor                    team: data-platform │
│ [ question…                                          ] [Ask]   │
│ Architecture: [lakehouse-iceberg ▾] [View] [Edit] [New]            │
│               [Run a review] [Last review]                     │
│ (the text of the selected architecture, when View is on)       │
│ ─────────────────────────────────────────────────────────── │
│ Review lakehouse-iceberg                      (the question)   │
│ The architecture has…[S1]                     (answer, live)   │
│ Sources: S1 Reliability Pillar › REL09-BP01                    │
│ ▾ time by stage · total 13.7 s   model · 13.2 s ▬▬▬▬▬▬▬▬       │
│                                  rerank · 395 ms ▬             │
│ cost $0.004 · 3 model calls · trace 7f3a… · cached: no         │
│ tools: get_architecture, search_corpus ×3     (live)           │
│ ▸ approval #3: approved — finding #7 (recorded)   (a decision) │
│ ─────────────────────────────────────────────────────────── │
│ Pending approvals                                   [History]  │
│ REL09-BP01 high "…"                      [Approve] [Reject]    │
│ ─────────────────────────────────────────────────────────── │
│ Service since start                                 [Refresh]  │
│ EFFICIENCY  spend · avg cost · cache hit rate · tokens         │
│ SPEED       p50 / p95 · first token · model call · search      │
│ RELIABILITY answered · errors · retries · degraded · circuit   │
│ SAFETY AND LIMITS  blocks · refusals · budget · runs · jobs    │
└─────────────────────────────────────────────────────────────┘
```

`History` (patch 40.21) opens a modal window over the page with the team's decisions from
`GET /v1/approvals?status=…`, the last first: the number, approved or rejected, the architecture
and best practice with the summary, the severity and pillar, the time of the decision in the
reader's time zone with the key that made it, and what it did (the finding it wrote, or the reason
of a rejection). A filter shows all, the approved or the rejected ones; the window is read again
on every open and every change of the filter, and is closed by `Close` or Esc. The line under the
turns after a decision says the same: `approval #3: approved — finding #7 (recorded)`,
`approval #4: rejected — reason: “…”`.
The page acts for the demo team, the sandbox of D47, whose files a restart rebuilds, so a restart
empties its history. Since patch 40.23 the window says so: the answer to the sandbox team's list
carries `X-Sandbox-Since`, the time this process rebuilt the sandbox, and the window writes above
its table that the demo team's approvals and findings are cleared at every start and the list
holds those since that time (in the reader's time zone). A team with a key of its own gets no such
header, and its window has no note: its list is kept across restarts.

`Last review` (patch 40.24) shows the team's last finished review of the selected architecture
(`GET /v1/architectures/{id}/review`, §9) in place of the result on the page, under the line
`Last review of <id> · finished <time>` in the reader's time zone; with none kept, the result is
cleared and the shared error line names the 404. When the architecture was changed after the
review (`architecture_changed`), the title adds `· the architecture changed since: run a review of
its current version`. It calls no model, but it replaces the result, so
it is off while a run goes, as Ask and Run a review are. Download and a reload of the tab hold it
as any other result. Before it, the area under the architecture panel showed only the last run of
the page, whichever architecture was selected since.

Under the Ask box, a tick box "Ask within the selected architecture (<id>)", off at first (patch
40.25), names the architecture of the list. Ticked, Ask and Send send it as `architecture_id`, and
the turn shows the question as `<question> (within <id>)`; a line under it says that without the
tick Ask does not use the selected architecture, so the question has to name it.

Since patch 40.26 the page reads more easily. The panel of `View` starts with
`Architecture: <id> — <name> · <region> · updated <date>`, and the area of the results has the
title `Result` while it holds an answer, a run's progress or an error, so the two are not read as
one; both titles are headings. In an answer, `**text**` (no space just inside a marker, never
across a line) and a line that is only a label of at most four words ending in a colon
(`Next steps:`, `Short answer:`) are bold; nothing else of
Markdown is rendered, and the text is still written as text nodes, never as HTML. Over the sources
stands `Sources`, each label bold and the rest plain, in the order the answer first cites them
(the number is the label its search gave the passage). An empty "Pending approvals" says what can
put an item there: a request in Ask or a follow-up to record a finding that names the best
practice, the architecture and the severity; none appears when the same finding already waits or
was rejected for that version of the architecture (the gates of `src/agent/findings.py`); a review
alone records nothing (agent rule 8). A review's turn is titled `Review of <id>`; since patch 40.27
the page hides that title when the first line of the answer names the id, as the model's own
heading mostly does (`**Review: <id>** (<region>)`), so it is not said twice. The heading is the
model's and not promised, so without it the title stays; a kept turn and Download keep it.

It calls the same `/v1/*` endpoints as any client and sends no key (demo mode, §7). Model output is
written with `textContent`, never as HTML. The list of architectures comes from an endpoint that
returns the caller's team's architectures (`GET /v1/architectures`, the MCP `list_architectures`).
`View` (patch 40.12) shows the selected architecture from `GET /v1/architectures/{id}` in a panel
under the row: its name, Region, description, every component with its settings, and the NFR. The
panel follows the selection, and it stays open and usable during a run, so a review's findings can
be read next to the architecture. A failed `View` writes to its own error line under the row, not
to the run's.
Every question of a conversation keeps the tools it called as the last line of its turn (patch
40.14): the names in the order of the first call, a tool called again with its count
(`search_corpus ×3`), written while the answer streams and left there when the next follow-up
comes. A streamed answer that called no tool says `tools: none`, and `tools: none (cached answer)`
when it came from the cache. A review job has no such line: a job is polled, not streamed, and its
result does not name the tools. The number next to the cost is `usage.steps`, shown as "model
calls", which is what it counts. A run that ends without an answer after it called tools (an
`error` event, a stream that breaks off) adds `(the run failed)` to the line, because the next
follow-up clears the error line; in an outage, when such a run is answered from the cache, the
line says `(failed run; cached answer shown)`. The shared line under the turns holds the state of
a review job (`▸ review of <id>: job … done`; a review clears the turns first) or the outcome of a
decision; a new question clears it.
The finished turns survive a reload of the tab (patch 40.15). A turn that got its answer is kept
in the tab's `sessionStorage` with the two lines under it, together with the shared line as the
page shows it (the state of a review job, the outcome of a decision) and whether the conversation
is still open; at load the page draws the kept turns again through the function that draws a new
result, and asks the service nothing for them. A new question or review drops them, a turn whose
run failed is never kept, and a run that is going during the reload is not picked up again. What
the tab holds is the question as it was typed, the whole `AskResponse` (an answer can hold the
asker's own values, put back at the output (ADR-0019), and the response carries the conversation
token of D48) and the lines under it. The storage is the tab's on purpose: it ends with the tab's
session, where `localStorage` has no end. That is weaker than "gone when the tab is closed": a
browser brings the session back with a reopened tab or a restored window, a duplicated tab gets a
copy, and whoever uses that browser profile reads it, as they read the page. `Download .md` saves
the kept turns as one Markdown file made in the browser (question, answer, sources with their
https addresses, the cost line, the tools line; the answer is the model's Markdown as it came, a
question and a source are one line each); that is the copy the user keeps. No route returns a
past result, except the job record of §9 (`job_ttl_s`): the service does hold the turns of a
conversation in the team database (D48) and the trace of every run (§11), and no route reads
them back. The cache (§8) is no such way either: it answers a first question that is asked
again, as a new result marked `cached`, and has no list of what it holds.
Two panels say where the time and the money went (patch 40.18). Under an answer, above its cost
line, the stages of its own request (`AskResponse.stages`, §3) are bars, the slowest first, each
as long as its share of the slowest one; `total` is in the heading of the block, which can be
folded. A result without stages (a job stored before the patch) has no block. The bars are drawn
again from a kept result after a reload, and `Download .md` writes them as one line (`time: model
13.2 s · rerank 395 ms · … · total 13.7 s`) between the cost line and the tools line. A bar's
width is set through the element's style object, which the page's policy allows; the page still
has no inline `style` attribute. At the end of the page, "Service since start" shows the four
groups of `GET /v1/stats`: read at load, when a run ends and on `Refresh`, never on a timer. The
service counts a request before it sends its last event (`done`, `error`) or its refusal, and a
job before its record says `done`, so a read at the end of a run already has it. A
number that does not exist yet is a dash. A failure of this call is written in the panel's own
note, not on the run's error line, and keeps the numbers read before, marked stale with the time
they were read (`stale: the numbers above are as of 20:08:15; at 20:15:02 the service is not
reachable`): the counters are kept nowhere else, so the last read is the only copy the page has.
A fetch that got no response is named "the service is not reachable", a refusal by its status
and code, a response that could not be read (a proxy's page) by the error of the read; with
nothing read before, the panel says "not available".
`New` and `Edit` (patch 40.13) open the form. It has the fields of `PUT /v1/architectures/{id}`;
a component's settings are a text area of `key: value` lines, where `true` / `false` and numbers
keep their type (a number only when it prints back as typed: `012345678901` and `1.10` stay text).
`Edit` of an added architecture changes it in place (its id locked); `Edit` of a shipped one loads
it as a copy that needs a new id, and `New` and a copy send `If-None-Match: *`. The form sends the `PUT` with `fetch`, shows a
refusal with the field it names, and on success goes back to `/?architecture=<id>`, where the list
selects that id if it has it. A review is started there, by its own click. With demo mode on,
anyone who reaches the page can also add up to ten architectures to the sandbox team.
The README states the limit honestly: with demo mode on, anyone who can reach the page can spend the
demo key's daily budget and approve or reject findings of the sandbox team. The damage is bounded:
the budget is a daily one, the team's memory cannot be changed over the API (D46), and a restart
rebuilds the sandbox (D47). A deployment for real teams turns demo mode off.

## 15. Deployment and configuration

- **`Dockerfile`.** Dependencies first (`uv sync --locked` on the lock file only), then the code. A
  later layer downloads the embedding and rerank models and embeds the corpus, so the image starts
  with a warm index. The embedding cache is not in Git, and embedding 2,869 chunks on a CPU takes
  minutes; done at build time, the cost is paid once and is visible, instead of at every start. The
  build time is measured and written in the README. Runs as a non-root user; `CMD` in exec form.
- **`compose.yaml`.** Two services: `api` and `redis`, with a health check on each and a volume for
  `var/`. Since patch 40.2 (08.12) also a restart policy on both, a stop window longer than the
  longest question (uvicorn's graceful shutdown limit, then the container's), and a volume with
  the append-only file for Redis, which holds the daily budgets and the job records. `docker compose up` is the one command; `make run` stays the HW 1 entry point and a new
  `make serve` runs the service without Docker for development.
- **CI.** `check.yml` already runs on every push (step 27). It gains nothing that calls a model. The
  tests of `src/api/` use fakes for the model and for Redis.
- **Dependencies (step 29, D44).** `fastapi`, `uvicorn`, `redis`, `prometheus-client`; for tests
  `httpx` (the FastAPI test client), `fakeredis`, `pytest-asyncio`. The plan checks each in its
  documentation; a package the plan finds unnecessary is left out before the PR, not removed after.
- **`config/api.yaml`**: limits per key, the cache TTL, the concurrency numbers, the circuit and
  alert thresholds, the shorter limits of a question. **`.env.example`** gains `API_KEYS`,
  `DEMO_KEY_NAME`, `UI_ENABLED`, `REDIS_URL`, `ALERT_WEBHOOK_URL`. The example binds the demo key to
  `data-platform` and a second example key to `payments`.
- **`data/api/memory/`**: one memory seed per team, in Git (D46).

## 16. Checks: one per failure requirement

| Failure | Check |
|---|---|
| a body that does not fit | test: 422, never 500 |
| no key, unknown key | test: 401 |
| a client repeating a request in a loop | test: the 21st request of a minute gets 429 with `Retry-After` |
| a key over its daily budget | test: 429 `budget_exhausted` |
| a prompt change with a warm cache | test: a new prompt version misses the cache |
| an error is not cached | test: a failed request leaves no cache entry |
| a restart with a job running | test: the job reads `failed`, `interrupted_by_restart` |
| the same finding approved twice | test: one row in `findings` |
| a question that asks to remember a fact | test: the tool answers `NOT DONE`, the `facts` table is unchanged |
| a visitor without a key changed the demo team's findings | test: after a restart the sandbox team's files hold the seed only, the old ones are `.prev`; another team's files are untouched |
| personal data in a question | test: masks only in the model input, the trace and the log |
| an injection in the question | guardrail evals: blocked; a hard normal request passes |
| an injection in a retrieved document | test and one live run: the chunk is withheld, no approval is created |
| a request that would run forever | test: the step limit stops it with a partial result |
| the provider answers 503 | test for each surface; live with `FAULTS=503:model`: cached or 503, never 500 |
| the provider fails after an approval was queued | test: 200 with the partial result and the approval listed |
| two requests of one key at the budget's edge | test: the second is refused by the reservation |
| no model key on a clean clone | test: the service starts, `/healthz` says it, a request gets 503 `not_configured` |
| the provider keeps failing | test: the alert fires once and resolves once |
| a clean clone | the README's command sequence, run once in an empty folder before submission |

## 17. Reports and repository

- **`REPORT-hw4.md`**: the benchmark, the cost of 1,000 requests, the optimisation plan with the
  before / after table, the guardrail checks with their two numbers, the alert firing, the fallback
  run, and what failed or was rejected.
- **`README.md`**: gains a stage 4 section with the one command, example requests with `curl`, the
  Mermaid diagram of §4, the threat model, what is not cached and why, the alert, the restart
  behaviour of jobs, the limits of the page and of the masking. Its first paragraph links
  `REPORT-hw4.md` and later `REPORT-Course-Project.md` (D42).
- **ADRs**, written in step 28 with this spec: 0015 the agent is asynchronous (D27); 0016 side
  effects over the API go through an approval queue (D29, extends 0010); 0017 one database per team
  (D33, amends 0012); 0018 jobs run inside the API process (D30); 0019 personal data is masked at the
  model input and at the one trace writer (D37).
- **`GLOSSARY.md`** gains the terms of this spec's first paragraph.
- The course project deliverables (the business justification in the README,
  `REPORT-Course-Project.md`) are planned on 10.12, after the pitch (step 40).

## 18. Code layout

```
src/api/
  main.py            the application, lifespan, error handlers
  deps.py            dependencies: model client, Redis, index, settings, the caller's key
  schemas.py         request and response models
  routes/            ask.py, reviews.py, approvals.py, ops.py (healthz, metrics)
  auth.py            keys, key names, teams, demo mode
  limits.py          rate limit, daily budget
  cache.py           the cache key and the cache
  jobs.py            job records and the runner
  approvals.py       the approvals file of a team and the two decisions
  runs.py            one agent run for one request: wiring of session, store, MCP per team
  seed.py            a team's memory seed; the rebuild of the sandbox team at start-up
  failover.py        circuit breaker, degraded answers
  guardrails/        pii.py, injection.py, output.py
  metrics.py         the metrics registry
  alerts.py          the alert rule and its sinks
  static/index.html  the page
src/agent/           loop, llm, session, tools, faults, mcp_client → asynchronous (step 30);
                     tracing gains stages and the `redact` hook; the store is not changed
config/api.yaml
data/api/memory/     <team>.json, the memory seeds
evals/bench/         the benchmark and its results
evals/guardrails/    cases, runner, results
```

Reference code read at the matching step, not copied blindly: the lesson 15 practice
(`product-describer/backend/app/`: `cache.py`, `ratelimit.py`, `jobs.py`, `deps.py`), the lesson 16
practice (`support-bill/bench.py`), the lesson 17 practice (`support-inbox/app/approvals.py`,
`trace.py`).

## 19. Steps, dates, cut order

| # | Step | HW criterion (points) | By |
|---|---|---|---|
| 28 | This spec, the plan, ADR-0015–0019, GLOSSARY | — | 05.12 |
| 29 | Dependencies, one PR | — | 05.12 |
| 30 | The asynchronous agent; three runs of the HW 3 task set | 1: asynchronous client (part of 4) | 06.12 |
| 31 | API core: application, keys and teams, the memory seed and the sandbox rebuild, `/v1/ask`, the stream, schemas; `Dockerfile`, `compose.yaml` | 1: endpoints (4), Docker and CI (2) | 07.12 |
| 32 | Redis: cache, rate limit, daily budget | 1: cache and limits (4) | 07.12 |
| 33 | Jobs and approvals; the limits through the API | 1: job (2); 3: action limits (part of 2) | 08.12 |
| 34 | Guardrails and their evals; the threat model | 3: PII (3), injection (3), threat model (part of 2) | 08.12 |
| 35 | Trace stages, log, metrics, the alert | 4: trace and metrics (3), alert (2) | 09.12 |
| 36 | Fallback and circuit breaker; the diagram | 5: fallback (2), diagram (3) | 09.12 |
| 37 | Benchmark, cost, the optimisation step and its gate runs | 2: benchmark (4), plan and step (4) | 09.12 |
| 38 | The page | — (course project) | 10.12 |
| 39 | `REPORT-hw4.md`, README, the clean-clone check, the hand-in | repository (2) | 10.12 |
| 40 | Course project, planned after the pitch | course project (40 + 1) | 17.12 |

**Cut order (D41).** Decided on the evening of 09.12: if any of steps 30–37 is not merged, step 38
moves to after the pitch and the demo uses `/docs`. Before that: the second optimisation candidate,
the recorded live runs (a test stays), the webhook sink of the alert. Never cut: a graded row of §1,
the gate of D39, the masking of traces.

> **Amended on 06.12 (Petro):** the course project is finished by 10.12 inclusive, so step 40 is not
> planned after the pitch: its date is 10.12, and steps 33–38 were to move one day earlier. With
> nothing built after the pitch, a page cut by D41 would not be built (none was cut). The table above
> is as approved on 05.12; what step 40 delivered is in `docs/hw4-implementation-steps.md`, step 40.

## 20. Budget

| Run | Count | Each | Total |
|---|---|---|---|
| HW 2 live gate started by the dependency PR (`uv.lock` is in its path filter) | 1–2 | $0.24 | ≈ $0.5 |
| HW 3 task set after the asynchronous rewrite | 3 | $0.09 | ≈ $0.3 |
| Benchmark: 20+ questions × 3 runs, before and after | 2 | ≈ $0.2 | ≈ $0.4 |
| Gate of each optimisation candidate: HW 2 live gate + three HW 3 runs | 1–2 | ≈ $0.5 | ≈ $0.5–1.0 |
| The `record_finding` tasks once in queue mode | 1 | < $0.05 | < $0.05 |
| Guardrail live cases, fallback and alert demonstrations, the pitch rehearsal | — | — | ≈ $0.3 |
| Development and manual checks | — | — | ≈ $1.0 |

About **$3–4** of the **$10** limit (D40). Every run is listed in the tracking file with its estimate
before it starts; a run under $1 goes without asking, anything above waits for Petro's "ok".

## 21. Risks

| Risk | What we do |
|---|---|
| Time: five days for about 30 hours of building | steps in the order of their points; the cut order of §19; one PR per step so that a late step does not hold an earlier one |
| The asynchronous rewrite changes the agent's behaviour | its own PR right after the dependencies; tests converted, not weakened; three runs against D39 before anything is built on it |
| The model streaming API or the Redis client differs from what this spec assumes | every library call is checked in its documentation before code (CLAUDE.md); the spec fixes behaviour, not call names |
| Local CPU work blocks the event loop | embedding and rerank go through a thread; SQLite calls are short and stay on the loop (§6); the benchmark measures concurrent requests once and reports it |
| The image build is slow because it embeds the corpus | measured and stated in the README; the layer is rebuilt only when the corpus changes |
| The input check blocks normal questions | the normal half of the guardrail evals; the false-block share is reported, and a rule that blocks a normal case is narrowed |
| The model mishandles the `PENDING` result of `record_finding` | seen in the queue-mode run of §9; if needed a new prompt or tool-description version with a changelog entry and the gate runs repeated |
| A paid run nobody asked for (`uv.lock` in the path filter of `evals.yml`) | D44; the expected runs are in §20 |
| The provider or the internet fails during the pitch | §12; a backup screen recording (Petro) |
| The lecturer opens `main` and sees HW 3 | the hand-in is decided in step 39 (§25) |

## 22. Out of scope

Not built in the case, by decision: a worker
process (D30, after the pitch); a second model or provider (D31); writing a team's memory over the
API (D46); logins and user accounts;
Kubernetes, a cloud deployment, multi-region; a Prometheus or Grafana service; feedback (`/up`,
`/down`) over the API; deleting an added architecture, a history of its versions, or a change of a
shipped one in place (patch 40.13: a restart removes the sandbox's, another team's are removed by
hand from the volume); moving the MCP server to the HTTP transport (the HW 3 spec §19 expected it in
stage 4: with one client of the server there is nothing it would give yet); Aurora in place of SQLite.

## 23. HW 3 findings that name stage 4

| Finding | In this stage |
|---|---|
| F41 memory and findings not scoped by team | closed by D33 (a database per team) |
| F42 the session is the application; confirmation blocks | closed by D29 (confirmation) and D48 (conversation state) |
| F43 real MCP failures are not retried, a dead server is not restarted | a dead server: closed in patch 40.5 (task 40.5.1), the next request of its team starts it again; the request that met the dead server still fails with a tool error, and real failures are still not retried |
| F44 error text is also the machine contract | open |
| F45 an empty model turn reported as an answer | closed in step 30 (§6) |
| F46 stored runs cannot be re-scored | open |
| F47 smaller gate items | `autonomy: auto` is refused by the service; the rest open |
| F62 Langfuse receives unredacted text | closed for the service by the tracer's `redact` hook (§10); open for the CLI |
| F70 the eval runner exits 0 with nothing passed; limits soft by one call | the pass-rate gate of D39 is checked by the runner (exit 1 below the threshold); the daily budget reserves before the run (§8); the per-request limit stays soft by one model call, stated in the README |
| F52–F56 (HW 2 CI), F57–F61, F63, F64 (agent quality) | open, not touched by this stage, except the two parts below |
| F60, its last sentence: a rejection holds for one best-practice id. F61, its t29 case: the answer no longer mentions the request to record | closed by patch 34.1 (06.12), added after this spec on the lecturer's feedback on HW 3 and on Petro's word: `record_finding` refuses the other best practices of the pillar after a rejection or a "no" unless the user's message asks to record and names the id, and the answer ends with a report of the `record_finding` calls built by code. The rest of F60 (the depth of a review) and of F61 (check 5 of the critic, one retry) stays open. Details: `hw4-implementation-steps.md`, Patch 34.1 |

## 24. Left to the builder

The exact field lists of the schemas beyond what §3 shows; the Redis key names beyond their content;
the DDL of `approvals`; the numbers in `config/api.yaml` (the limits of a question, the concurrency
bounds, the circuit and alert thresholds start from the values in this spec and are tuned after the
first runs); the pattern lists of the guardrails and the cases of their evals; the wording of the
`PENDING` text and of the page; the bucket bounds of the histograms; whether the image build of the Dockerfile is exercised in CI.
The values in the two memory seeds (shown to Petro in the PR of step 31); how a feedback rule removed
from a seed leaves a database that is not rebuilt (the HW 3 store has no call that deletes a rule,
and its schema is not changed).
The checksum rule of the taxpayer number is verified against a published source before it is coded.

## 25. Open for Petro

- **How HW 4 is handed in** (decided in step 39): a link to the branch `hw4`, or a merge of `hw4`
  into `main` on Petro's word. The course texts ask for one link to the repository, and a visitor
  sees `main` first.
