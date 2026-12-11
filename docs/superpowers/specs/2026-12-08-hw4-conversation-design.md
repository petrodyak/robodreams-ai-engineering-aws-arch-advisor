# HW 4 — A conversation over the API: design

Step 41, branch `hw4-step-41-conversation`. Approved by Petro on 08.12 in the chat (the scope "B",
the form of the id). It replaces decision D28 of the HW 4 spec
(`docs/superpowers/specs/2026-12-05-hw4-service-design.md`) with a new decision, D48, and closes the
open half of finding F42. Everything the HW 4 spec says about a request without a conversation stays
as it is.

## 1. Intent

On the page Petro asked a question, got an answer that ended with "ask me to search …", and could
not: every request was its own conversation (D28). A follow-up must see what was asked and answered
before it, and a follow-up that asks to record a finding must not need the architecture read again.

## 2. Goals, non-goals, anti-goals

**Goals**

- A client can start a conversation and continue it: the follow-up sees the earlier questions,
  answers and source labels of that conversation.
- The conversation keeps which architectures the agent read and on which version (F42): a follow-up
  can record a finding for them, and the critic knows the team's rejections in every turn.
- The page shows a conversation: the question box starts one, a follow-up box continues it.

**Non-goals**

- Continuing the conversation of a review job (`POST /v1/reviews`).
- The second half of F63: the critic still has one set of rejected best practices for all the
  architectures of a conversation.
- Rendering Markdown on the page.
- A list of a caller's conversations, deleting one, or reading its history over the API.

**Anti-goals** (a failure even if the feature works)

- A request without a conversation behaves differently from today: the benchmark, the evals, the
  end-to-end scenario and the pitch's "the same question again → `cached: yes`" must hold unchanged.
- A cached answer of one conversation is served to another, or a follow-up is answered from the
  cache.
- A visitor of the page reads another visitor's conversation.
- A finding is proposed for a version of an architecture that is no longer the current one because
  the conversation remembered an old hash.

## 3. Constraints

- 08.12 → the pitch on 10.12, 19:30. No new dependency. No paid gate run: the path of a request
  without a conversation does not change what the model sees, and D39 gates optimisations.
- The HW 3 chat (`src/agent/cli.py`) keeps its behaviour: a session it starts is a new session.
- One API process (ADR-0018), one database per team (ADR-0017), personal data masked at the model
  input and the trace writer and never stored (ADR-0019).

## 4. Approaches

1. **Server-side conversation on the HW 3 session (chosen).** The session already keeps the history
   and the labels in the team's database, with a window and a summary; the service starts a new one
   per request. A conversation is a token bound to a session, and a follow-up resumes that session.
2. **The client sends the history back.** Rejected: the history would be untrusted input that can
   forge an assistant turn or a source label (ADR-0011), and it would bypass the masks.
3. **Every response returns a conversation id, also a cache hit.** Rejected: a hit would write to
   the team's database for clients that never follow up, which changes the measured cost of a hit.

Inside approach 1, two scopes were shown: "A", the history only (a follow-up that records a finding
reads the architecture again), and "B", the history and the architecture state. Petro chose **B**.
Reading the code first showed B to be small: `record_finding` reads the hashes from a dict the
session owns, so filling that dict on resume changes neither the tool nor the approval queue, and
`approve` already refuses a finding proposed on an old version (409 `stale_approval`).

## 5. Design

### 5.1 What a client sends and gets

`POST /v1/ask` and `POST /v1/ask/stream` take two optional fields:

| Field | Meaning |
|---|---|
| `new_conversation: true` | start a conversation with this question |
| `conversation_id: "<token>"` | continue that conversation with this question |

Both together are a 422. The response (and the `done` event of the stream) has `conversation_id`:
the token when the request started or continued a conversation, else `null`.

The token is `secrets.token_urlsafe(12)`: 16 characters of `[A-Za-z0-9_-]`, 96 random bits
(Petro's choice over a UUID). It is a capability: whoever holds it and a key of the same team can
continue the conversation. It is never written to a trace, a log line or a metric; those keep the
session number.

New errors, all refused at the admission, so they are HTTP statuses on both routes:

| Status | Code | When |
|---|---|---|
| 404 | `conversation_not_found` | the token is unknown in the caller's team (another team's token included), or its session was purged (30 days) or rebuilt (the demo sandbox, D47) |
| 409 | `conversation_busy` | another request of the same conversation is still running |
| 409 | `conversation_full` | the conversation has `max_conversation_turns` exchanges (config/api.yaml, 20) |

### 5.2 Storage (the team's database, `src/agent/store.py`)

Two new tables, created with `IF NOT EXISTS`, so an existing database needs no migration:

- `conversations (token PRIMARY KEY, session_id UNIQUE → sessions ON DELETE CASCADE)`.
- `session_architectures (session_id → sessions ON DELETE CASCADE, architecture_id,
  architecture_hash, seq, PRIMARY KEY (session_id, architecture_id))`: one row per architecture read
  in the session, rewritten with a higher `seq` when it is read again; the highest `seq` is the
  architecture read last.

The session writes its `session_architectures` row whenever `get_architecture` returns (the chat of
HW 3 too: the row is state of the session, and it is never read there).

### 5.3 The first turn

A question with `new_conversation` is a question without history, so it is admitted exactly as a
request without a conversation, the cache lookup included.

- **A run:** after the run, the service binds a fresh token to the session the run used.
- **A cache hit:** the service opens a session and writes into it what the run would have left: the
  exchange (the masked question, the cached answer), the labels and the architectures read. For
  that, a cache entry now also holds the run's label map and architecture hashes (`CACHE_FORMAT`
  2: old entries stop matching). The cache key holds the hash of the team's architecture files, so
  the stored hashes are those of the current files.

### 5.4 A follow-up

In order, at the admission: the trace is opened and the rate limit is checked, as today, so a
caller over its rate reads nothing of a conversation; the token is resolved to its session (404);
the question's masks are numbered after the highest mask number of each kind in the conversation's
stored messages, so `<EMAIL_1>` of an earlier turn is never reused for another value (the trace
keeps the question as the model gets it); the injection check; the turn cap (409); the conversation
is taken (409 when it is busy) and held until the request ends, freed when the admission closes;
the reservation. **No cache**: nothing is looked up, nothing is stored, and the fallback has no
stored answer, so an outage is a 503.

A first turn answered in the degraded mode (a stored answer served during an outage, spec §12)
starts no conversation: its `conversation_id` is `null`.

The history holds what the client got: a follow-up that fails after its run (a 503 or a 500) or
is cancelled after it leaves no turn in the conversation, and a partial answer that is served is
stored as served (the failed call's text replaced, patch 40.3); the labels and architecture rows
of the failed run stay, and the rows are verified again before the next follow-up.

Then the run resumes the session: the HW 3 context builder gives the model the memory block, the
summary of the dropped history, the recent history and the question (`history_budget_tokens`). The
labels continue from the session's label map.

Before the run, the service reads the session's `session_architectures` rows and checks each hash
against the registry with the same call `approve` uses (`current_hash`). A row whose architecture
changed, is gone, or could not be checked (the registry did not answer) is deleted, and the
architecture counts as not read: `record_finding` then answers "read the architecture with
get_architecture first", as today. The rows that hold fill the session's `arch_hashes`, and the
newest of them is `last_arch`.

A mask of an earlier turn that appears in a follow-up's answer stays a mask in the response: the
value was never stored (ADR-0019). This is a stated limit.

### 5.5 The session (`src/agent/session.py`)

`AgentSession` takes an optional `resume`: the session id, the verified architectures and the
architecture read last. With it, `_start` uses that session instead of a new one, the request
number continues from the number of stored exchanges, and `questions` is filled from the stored
user messages. Without it nothing changes.

### 5.6 The page (`src/api/static/index.html`)

```
[ question                                   ] [Ask]            ← starts a new conversation
Architecture: [ … ] [Run a review]
──────────────────────────────────────────────
Q  How to load CSV from S3 into Aurora?
   answer … sources … cost · model calls · trace · cached · degraded
   tools: … (patch 40.14: the tools of this turn)
Q  And for PostgreSQL?
   answer …
[ Ask a follow-up…                           ] [Send]           ← continues it
```

"Ask" sends `new_conversation: true`, clears the result and shows the first turn. Each turn is
appended under the previous one with its question above it. The follow-up box appears once a
response carried a `conversation_id` and sends it; a 404 or `conversation_full` hides the box and
says to ask a new question. A review hides it too (non-goal). Everything is still written with
`textContent`; the Content-Security-Policy hashes follow the file by themselves.

## 6. Documents changed with the code

The HW 4 spec (D48 in §2 with D28 marked replaced, §3, §22, the F42 row of §23), `GLOSSARY.md`
("Conversation"), `README.md` (the API, the limits, the threat model row for the token),
`REPORT-Course-Project.md` (§5.2 and the scenario), `docs/hw4-implementation-steps.md` (the row and
the section of step 41, the improvement moved out of "after the pitch", F42 closed), `docs/pitch.md`
(one optional line).

## 7. Left to the builder

The names of functions and of the new module in `src/api/`; where exactly in `admit` each check
sits, as long as the order of §5.4 holds and every refusal is an HTTP status; the wording of the
page.
