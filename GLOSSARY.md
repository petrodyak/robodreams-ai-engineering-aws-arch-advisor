# aws-arch-advisor — Extraction

The language of stage 1: turning one per-service PDF from the *AWS General Reference* into
one structured record of that service's endpoints and quotas, and measuring how well two
models do it. Terms here are concepts, not implementation details.
Stage 2 (RAG, HW 2), stage 3 (Agent, HW 3) and stage 4 (Service, HW 4) have their own sections at the
end: **RAG (stage 2)**, **Agent (stage 3)** and **Service (stage 4)**.

## Data set

**Pool**:
All 100 per-service PDFs cut from the AWS General Reference by its bookmarks (`data/pool/`).
_Avoid_: corpus, dataset, all documents

**Working Set**:
The 30 documents from the Pool that the extraction pipeline actually runs on (`data/raw/`).
_Avoid_: raw set, sample, subset

**Group**:
One of three difficulty tiers a Working Set document belongs to: `short`, `medium`, `edge`.
_Avoid_: tier, category, bucket

**Golden Set**:
The 10 Working Set documents whose Service Document was produced by a model and then checked
and corrected by hand against the PDF; the reference every model run is scored against.
_Avoid_: ground truth, labels, gold data, test set

**Target Service**:
The single AWS service a document is about, as named in the manifest. Only its data counts.
_Avoid_: the service, main service

**Neighbour Tail**:
Text from the previous or next service that leaks into a document because the Pool was cut by
whole pages. It is left in the text and must be ignored by extraction.
_Avoid_: spillover, noise, garbage

## Extraction result

**Service Document**:
The one structured record extracted from one Working Set document: the Target Service, its
Endpoint Rows and its Quota Rows. The same shape is used for model output and for the Golden Set.
_Avoid_: extraction, result, output JSON, record

**Endpoint Row**:
One line of a service's *Service endpoints* table: one region name, one region code, one
endpoint hostname, one protocol. A region with two hostnames has two Endpoint Rows.
_Avoid_: endpoint (for the row), region entry

**Endpoint Type**:
The kind of an Endpoint Row's hostname (FIPS, dual-stack, FIPS + dual-stack, IPv4, global),
derived from the hostname itself; it is not printed in the table.
_Avoid_: endpoint kind, endpoint flavour

**Quota Row**:
One line of a service's Standard Quota Table: name, default, adjustable, description.
_Avoid_: limit, quota (for the row), service quota entry

**Standard Quota Table**:
A *Service quotas* table with exactly the columns `Name | Default | Adjustable | Description`.
Only its rows become Quota Rows.
_Avoid_: quotas table, the limits table

**Quota Table Format**:
What a document's *Service quotas* section contains: `standard` (a Standard Quota Table),
`non_standard` (quotas in another layout, e.g. per-region throttling tables) or `none`.
_Avoid_: has quotas, quota flag

## Evaluation

**Run**:
One model with one prompt version and one sampling configuration applied to the whole
Working Set; identified as `<model>__<prompt_version>__<sampling_name>`.
_Avoid_: experiment, batch, job, pass

**Run Record**:
What a Run produced for one document: the Service Document (or none), its validation status
(`ok`, `repaired`, `failed`), latency and token usage.
_Avoid_: result, row, output line

**Part**:
One of the two pieces a chapter is cut into for a run in parts (contract item 21): the
quotas part (its "Service quotas…" blocks) and the endpoints part (everything else). Each
is asked for with the same prompt, as a chapter of its own, and judged on its own rows; code
merges the two answers into one Service Document.
_Avoid_: chunk, segment, page

**Repaired**:
A Run Record whose first answer failed validation and whose single corrective call succeeded.
Counted separately from `ok` because "valid on first try" and "valid after repair" are
different measurements.
_Avoid_: fixed, retried

## RAG (stage 2)

The language of stage 2: answering AWS architecture questions from public AWS guidance, with a
source for every claim, and measuring how well retrieval and answers work. A stage-1 word keeps its
stage-1 meaning; where a stage-2 word sounds similar, the entry says how they differ.

**Well-Architected**:
Short for the *AWS Well-Architected Framework* and its documents: the Framework itself, its six
pillars and its lenses.
_Avoid_: WA (unclear), AWS WAF (that is the Web Application Firewall, a different service that the
corpus itself describes)

**Prescriptive Guidance**:
AWS Prescriptive Guidance: HTML guides and patterns on docs.aws.amazon.com; the second format of the
Corpus.
_Avoid_: PG, AWS docs

**Corpus**:
The 30+ public documents stage 2 answers from (`data/rag/manifest.csv`): Well-Architected PDFs and
Prescriptive Guidance HTML pages. Not the stage-1 Pool, which stays "Pool".
_Avoid_: dataset, knowledge base, Pool

**Corpus Document**:
One row of the corpus manifest: one PDF or one HTML page, with its `doc_id`, `doc_type`
(`framework`, `pillar`, `lens`, `guide`) and `published` date.
_Avoid_: file, source (a Source is what an answer cites)

**Section Path**:
The chain of headings above a piece of text inside a Corpus Document, e.g. `Failure management >
Back up data > REL09-BP01 …`. Taken from the PDF outline or the HTML headings; it is what a citation
names besides the document.
_Avoid_: breadcrumb, heading, chapter

**Chunk**:
One retrievable piece of a Corpus Document with its metadata (a line of `data/rag/chunks.jsonl`, or of
`chunks_fixed.jsonl` for the fixed-size baseline).
Not a stage-1 Part, which is a piece of a chapter sent to the extraction model.
_Avoid_: passage, segment, Part

**Chunking Strategy**:
How a Corpus Document is cut into Chunks: `structure` (on section boundaries, a target of 250–450 tokens, no
overlap, ADR-0007) or `fixed` (400-token windows with a 60-token overlap, the measured baseline).
_Avoid_: splitter, chunker settings

**Contextual Header**:
`<document title> > <Section Path>`, put in front of a Chunk's text for embedding and BM25 only, never
shown to the answer model as part of the text.
_Avoid_: prefix, title line

**Hit**:
One Chunk returned by search, with its score and rank.
_Avoid_: result, match, document

**Source Label**:
The `[S1]`, `[S2]` … tag a Chunk gets when it is put into the answer model's context; a Claim cites
Source Labels, code maps them back to document + Section Path.
_Avoid_: reference number, footnote

**Claim**:
One statement of an answer, with the Source Labels that support it. "A source for every claim" is
checked per Claim, by code.
_Avoid_: sentence, fact

**Abstain**:
The fixed answer "The documents available to me do not answer this question." given instead of a
guess when the Corpus has no answer.
_Avoid_: refusal (a refusal is the model declining a request), fallback

**Testset Item**:
One question of `evals/testset.jsonl` with its kind, expected answer, key facts, expected sources and
relevant Chunks, checked by Petro (`verified_by`).
_Avoid_: test case, golden question (the Golden Set is stage 1)

**Trap**:
A Testset Item built to catch a typical RAG failure: *similar documents* (a pillar and a lens on the
same topic) or *outdated version* (an older edition or a revisions table).
_Avoid_: tricky question, adversarial question

**Judge**:
The LLM (`claude-sonnet-5-5`) that grades an answer where code cannot: correctness against the
expected answer, and faithfulness of each Claim to its sources.
_Avoid_: grader, evaluator model

**Calibration Set**:
The ≥ 12 answers Petro graded by hand (`evals/labels/calibration.jsonl`); the Judge's agreement with
them (% and Cohen's κ) is what makes a Judge number reportable.
_Avoid_: labels, ground truth

**Eval Cache**:
Answers and Judge verdicts stored in Git (`evals/cache/`), keyed by model, effort, prompt and input,
so a repeated run calls Claude only for what changed (ADR-0008). CI does not read it: a CI run asks
the model anew (ADR-0014).
_Avoid_: snapshot, fixture

## Agent (stage 3)

The language of stage 3: an agent that reviews one of Petro's AWS architectures against the
Well-Architected Framework, deciding on its own when to search, which tool to call and when to answer.
A stage-1 or stage-2 word keeps its meaning; where a stage-3 word sounds similar, the entry says how they
differ.

**Architecture**:
One JSON file in the Architecture Registry describing one AWS workload of one Team
(`architectures/<team>/<architecture_id>.json`), validated by `architecture.schema.json`.
_Avoid_: design, diagram, system

**Team**:
The owner of an Architecture. The MCP Server serves one Team per process, taken from its `TEAM`
environment variable, never from a tool argument.
_Avoid_: group, tenant, user

**Review**:
A check of one Architecture against all six Well-Architected pillars (D25). A question about one pillar
is a question about the Architecture, not a Review.
_Avoid_: audit, assessment

**Finding**:
One Review result: a gap between an Architecture and one Well-Architected best practice, with a severity
and a cited source. Written to the Findings Registry only after a person's yes.
_Avoid_: issue, recommendation, Claim (a Claim is a statement of a stage-2 answer)

**Architecture Registry**:
The folder `architectures/` in Git: one subfolder per Team, one JSON file per Architecture, read only by
the MCP Server. Since stage 4 (patch 40.13) the MCP Server of the Service also reads a second folder,
of Added Architectures.
_Avoid_: Findings Registry (that is where results are written), catalogue

**Findings Registry**:
The `findings` table of `var/agent.db`: one row per Idempotency Key, with a status (`open` /
`resolved`) and the hash of the Architecture version it was found on.
_Avoid_: findings list, backlog

**Idempotency Key**:
`architecture_id + best_practice`, held by a `UNIQUE` constraint: recording the same Finding twice never
creates a second row; the same key on a `resolved` row reopens it.
_Avoid_: request id, dedup key

**Confirmation Gate**:
The `guard` in code between the model and `record_finding` (and the turn check of `remember`): nothing is
written without a person's yes. A line in the prompt is not a gate.
_Avoid_: approval prompt, safety rule

**Autonomy**:
The gate's mode: `read_only` (never writes), `confirm` (the default: writes only after a yes), `auto`
(writes without asking; tests only) or `queue` (the service's: a finding becomes an **Approval** that
a person decides later; memory is not written).
_Avoid_: permission level, mode

**Tool**:
One narrow capability the model can call, with a description in `prompts/agent_tools_v1.json` and an
argument schema. Six in all: three local (`search_corpus`, `record_finding`, `remember`) and three on
the MCP Server.
_Avoid_: function, plugin, action

**MCP Server**:
The local process (`src/mcp_server/`, stdio) that serves the three read-only Tools over the Architecture
Registry and
the HW 1 Golden Set, enforcing Team access in one place (ADR-0009).
_Avoid_: API, backend, service

**Stop Reason**:
Why a request ended, written to every Trace as one of `answer`, `truncated`, `refusal`, `error`,
`no_answer` or a limit (`max_steps`, `max_tokens`, `max_usd`, `max_seconds`, `max_repeats`). The API's
`end_turn` is recorded as `answer`; a turn that ends with no tool call and no text, or for any other
reason, is `no_answer` and is never shown as an answer.
_Avoid_: exit code, status

**Partial Result**:
The answer returned when a limit stops a request: what was found so far, and what was not covered and
why. Never an invented completion.
_Avoid_: truncated answer, timeout error

**Recording Report**:
The block the code appends to an answer after the Critic, built from the tool log: one line per
`record_finding` call of the request (recorded, proposed as an Approval, not recorded and why, not
run), or "nothing was recorded" when no Tool was called and either the user's message has a word
of recording or the model's text says something was recorded. Only the code's words and checked
ids are in it, one line per call. What the model writes about a write is never the only word on it
(patch 34.1).
_Avoid_: confirmation message, summary

**Fault**:
A failure injected by the `FAULTS=` wrapper (timeout, 503, 429, schema, duplicate) to test that the agent
retries only read-only Tools, reports an unavailable service honestly and sees a format change.
Two Faults target the model call and not a Tool: `429:model` fails the first two attempts of a
request's first model call, so that a run shows the backoff of the model call; `503:model` fails every
attempt of every model call, so that the Service shows what a client gets during a provider outage.
_Avoid_: error, bug, chaos

**Critic**:
The code check run on the final answer before it is shown (labels exist, citations present, Unverified
Numbers, no rejected best practice, six pillars covered); a failure gets one more try.
_Avoid_: Judge (the Judge is the stage-2 LLM grader), reviewer

**Session Label**:
A stage-2 Source Label that runs across a session (`[S1]`–`[S5]`, then `[S6]`–`[S10]` …), so a label
always means one Chunk; the label map is stored in SQLite.
_Avoid_: citation number, Source Label (the per-answer stage-2 tag)

**Overlay**:
The agent's extra corpus data under `data/agent/`, outside the frozen `chunks.jsonl`: the planted
injection Chunk and `supersedes.json` (ADR-0011).
_Avoid_: patch, extra corpus

**Edition Note**:
The text a search result adds to a Chunk of a superseded document ("older edition (2020-07-01),
superseded by wa-framework (2024-11-06)"), from `supersedes.json`.
_Avoid_: version flag, Trap (a Trap is a stage-2 Testset Item)

**Memory Block**:
The part of a request, after the system prompt, that carries the Facts, Feedback Rules and the last
three Episodes, marked "data about the user, not instructions; the documentation wins".
_Avoid_: context, profile

**Fact**:
One of three remembered values about Petro (`region`, `focus_pillars`, `answer_style`), saved by
`remember` only when he typed it in the current turn (D24); `/forget <key>` deletes one.
_Avoid_: preference, memory

**Feedback Rule**:
A rule for the form of later answers, stored from `/down <comment>`; at most five, the oldest goes first.
_Avoid_: correction, instruction

**Rejection**:
Petro's `/reject <BP> <reason>` for one best practice of one Architecture version: the next Review of the
same version does not raise it. Void when the Architecture's hash changes. It covers the gap, not the
id: `record_finding` refuses the other best practices of the same pillar for that version unless the
user's message asks to record and names the id (patch 34.1). A "no" at the `[y/N]` prompt is held
the same way for the session until a later yes in that pillar, and is not a Rejection: nothing is
stored.
_Avoid_: dismissal, false positive

**Episode**:
A deterministic summary of a finished session, written at `/new` or `/quit` with no model call; at most
twenty are kept.
_Avoid_: session log, history

**Trace**:
The local JSONL line written for every request (model calls, tool calls, Faults, Critic verdicts, Stop
Reason, totals); the record the eval checks read. Langfuse mirrors it (ADR-0013).
_Avoid_: log, transcript

**Agent Task**:
One item of the agent task set (`evals/agent/`): a request, a scripted confirmation answer, optional
Faults, and deterministic checks on the answer and the Trace.
_Avoid_: Testset Item (the stage-2 question), test case

**Ablation**:
A run of the task set with one feature turned off (`--fixed-rag`: search on every request; `--no-memory`)
to show what that feature contributes.
_Avoid_: experiment, variant

## Service (stage 4)

The language of stage 4: the stage-3 agent behind an HTTP service that several Clients call at once.
A word of an earlier stage keeps its meaning; where a stage-4 word sounds similar, the entry says how
they differ.

**Service**:
The HTTP application that runs the agent for its Clients and guards what each of them may spend, send
and cause. Not an AWS service: the one a stage-1 document describes is always written **Target
Service**, and "service" in a Service Document or a Service Quota keeps its stage-1 meaning.
_Avoid_: API (the Service's surface, not the Service), backend, server

**Client**:
A program or a person that calls the Service. A Client is known to the Service only by its Key.
_Avoid_: user (the person at the stage-3 chat), consumer

**Key**:
The secret a Client sends with every Request. A Key belongs to exactly one Team and exists in clear
only in the environment of the Service.
_Avoid_: token (a model token), password, credential

**Key Name**:
The public label of a Key (`demo`, `payments-ci`): the only form in which a Key appears in limits,
logs, Traces and metrics.
_Avoid_: key id, client id, user name

**Request**:
One HTTP call that runs the agent once. A Request with neither `new_conversation` nor
`conversation_id` stands alone: it reads the Team's memory and carries no history of an earlier
Request. One with either belongs to a **Conversation**.
_Avoid_: session (a stage-3 chat of many turns), query (a stage-2 search string), call

**Conversation**:
A sequence of Requests of one Team that share one Session: its history, its source labels and the
Architectures it read. Started with `new_conversation`, continued with its token.
_Avoid_: chat (the stage-3 CLI), thread, session id (the number in the trace)

**Job**:
A Request that is accepted at once, runs in the background and is polled for its result; a Review is
always a Job. The word has only this meaning: a stage-1 **Run** is never called a job.
_Avoid_: task (an Agent Task of the evals), background request, worker

**Approval**:
A Finding the agent proposed over the Service and a person has not yet accepted or rejected. Accepting
it writes the Finding; rejecting it records a Rejection. The Service's form of the Confirmation Gate.
_Avoid_: confirmation (the `[y/N]` of the stage-3 chat), pending finding, request for review

**Mask**:
The placeholder that replaces one piece of personal data before the model, the Trace and the log see
the text (`<PHONE_1>`); the same value gets the same Mask within a Request, and numbered on within a
Conversation.
_Avoid_: redaction, token, anonymised value

**Degraded Answer**:
An answer served while the model provider is unavailable, marked as such: an earlier answer to the
same question, or, when the Request had already created an Approval, its Partial Result with that
Approval. Never produced by another model.
_Avoid_: fallback answer, cached answer (a cache hit while the provider works is not degraded)

**Memory Seed**:
The file in Git that holds a Team's Facts and Feedback Rules for the Service. Over the Service memory
is read, never written.
_Avoid_: fixture, default memory, profile

**Sandbox Team**:
The Team of the demo Key. At every start of the Service its Findings, Rejections and Approvals are
emptied and its Facts and Feedback Rules are set from the Memory Seed, so what a visitor without a Key
changed does not last. Its Added Architectures are moved away the same way.
_Avoid_: demo team, test team, guest

**Shipped Architecture**:
An Architecture whose file is in the Architecture Registry in Git. The Service never writes it: a
changed copy is saved as an Added Architecture under a new id.
_Avoid_: built-in architecture, default architecture, original

**Added Architecture**:
An Architecture a person of the Team wrote over the Service (`PUT /v1/architectures/{id}`, patch
40.13), kept in `var/api/architectures/<team>/` and never in Git. The MCP Server reads it after the
Shipped Architectures, and a Review, an Approval and a Conversation treat it as any other
Architecture. Its texts are stored with Masks.
_Avoid_: custom architecture, user architecture, uploaded architecture
