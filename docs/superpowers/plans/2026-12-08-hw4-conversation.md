# HW 4 — A Conversation over the API: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A client of the service can start a conversation and continue it: a follow-up sees the
earlier turns, their source labels and the architectures the agent read.

**Architecture:** A conversation is a random token bound to an HW 3 session in the team's database.
A follow-up resumes that session (history, labels) and gets back the architecture hashes it read,
each checked against the registry first. A request without a conversation runs exactly as before.

**Tech Stack:** Python 3.12, FastAPI, SQLite (`src/agent/store.py`), Redis (cache, limits), `uv`,
pytest. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-08-hw4-conversation-design.md` (this step), on top of
`docs/superpowers/specs/2026-12-05-hw4-service-design.md` (the service).

## Global Constraints

- Branch `hw4-step-41-conversation`, cut from `origin/hw4` (2ca0b91), worktree
  `.claude/worktrees/hw4-step-41-conversation`. The PR's base is `hw4`. `main` is frozen.
- **No commit, push or PR inside a task.** The unit is one commit, made on Petro's word after the
  last task; every task ends with its tests green, not with a commit (`docs/GIT_RULES.md` §0).
- Run commands with `UV_PROJECT_ENVIRONMENT=<main checkout>/.venv` so the worktree builds no second
  environment. Baseline on 08.12: `make check` green, **1613 passed**.
- Never edit an expected value to make a test pass.
- A request without `new_conversation` and without `conversation_id` must return what it returns
  today, field for field, except the new `conversation_id: null`.
- The token: `secrets.token_urlsafe(12)`, 16 characters, pattern `^[A-Za-z0-9_-]{16}$`. Never in a
  trace line, a log line or a metric label.
- Errors: 404 `conversation_not_found`, 409 `conversation_busy`, 409 `conversation_full`; a body
  with both fields is a 422. All are HTTP statuses on `/v1/ask` and on `/v1/ask/stream`.
- `max_conversation_turns: 20` in `config/api.yaml`.
- Every repository artefact in English. "Well-Architected", never "WA".
- Paid calls: the live check of Task 8 only, ≈ $0.05 in all (under the $1 rule; HW 4 spend so far
  ≈ $2.57 of $10).
- Patch 40.11 (not merged yet) also edits `src/api/guardrails/pii.py` and `src/api/runs.py`: keep the
  edits to `Masker` and `admit` small and local, the second PR to merge resolves the overlap.

## Review Focus

1. **The demo team's database is rebuilt at a restart (D47)** while a page still holds a token: the
   follow-up is a 404 and the page falls back to "ask a new question" (Tasks 5, 7).
2. **A client leaves in the middle of a streamed follow-up:** the conversation must be free for the
   next request, and a double click must get a 409, not two interleaved turns (Task 5).
3. **An architecture file changed, or the registry did not answer, between two turns:** the
   follow-up still answers, and `record_finding` asks for a new read instead of proposing on the old
   hash (Task 5).
4. **Personal data in a follow-up when the history already has masks:** the new value gets a number
   no earlier turn used, and only this request's values are unmasked in the response (Tasks 4, 5).
5. **A token of one team sent with another team's key,** or a well-formed token that never existed:
   404 with the same body, and nothing of the other team's conversation in the trace (Task 5).

---

## File Structure

| File | Responsibility in this step |
|---|---|
| `src/agent/store.py` | tables `conversations`, `session_architectures` and their six methods |
| `src/agent/session.py` | `Resume`; a session that continues a stored one; writes the architecture rows |
| `src/api/guardrails/pii.py` | a masker that starts its numbers after given ones; `last_masks` |
| `src/api/conversations.py` (new) | the token, the in-process "taken" set, verifying stored hashes, the session a cache hit leaves |
| `src/api/schemas.py`, `src/api/settings.py`, `config/api.yaml` | the two request fields, the response field, the turn cap |
| `src/api/runs.py`, `src/api/deps.py`, `src/api/cache.py` | the admission of a first turn and of a follow-up, the run that resumes, the cache entry of format 2 |
| `src/api/static/index.html` | the turns and the follow-up box |
| `scripts/demo_scenario.py` | two more steps of the end-to-end scenario |

---

### Task 1: The spec amendment (D48 replaces D28)

The tracking file's standing rule: a decision that changes the spec is a spec amendment first.

**Files:**
- Modify: `docs/superpowers/specs/2026-12-05-hw4-service-design.md` (§2 the D28 row and a new D48
  row; §3 the fields and the errors; §22 the "conversation" line; §23 the F42 row)

- [ ] **Step 1:** In §2 mark D28 "replaced by D48 (08.12)" without deleting its text, and add the
  row: `| D48 | **A conversation is a token bound to a session.** `new_conversation` starts one,
  `conversation_id` continues it; a follow-up resumes the session's history, labels and the
  architectures it read (each hash checked against the registry); only a first turn reads or
  writes the cache; a request with neither field is unchanged. The design:
  `2026-12-08-hw4-conversation-design.md` | ✅ Petro, 08.12 (scope "B" over the history only; a
  16-character token over a UUID) |`
- [ ] **Step 2:** In §3 add the two request fields, the response field and the three errors, each
  in one line with a pointer to the design doc. In §22 remove the conversation from "out of scope".
  In §23 change the F42 row to "closed by D29 (confirmation) and D48 (conversation state)".
- [ ] **Step 3:** `grep -n "D28\|D48\|F42" docs/superpowers/specs/2026-12-05-hw4-service-design.md`
  shows every mention consistent with the above.

---

### Task 2: The store keeps conversations and the architectures a session read

**Files:**
- Modify: `src/agent/store.py`
- Test: `tests/test_agent_store.py`

**Interfaces — Produces** (methods of `Store`):
- `add_conversation(self, token: str, session_id: int) -> None`
- `conversation_session(self, token: str) -> int | None`
- `exchanges(self, session_id: int) -> int` — the number of stored user messages
- `note_architecture(self, session_id: int, architecture_id: str, architecture_hash: str) -> None`
- `architectures(self, session_id: int) -> dict[str, str]` — id → hash, the one read last is last
- `forget_architecture(self, session_id: int, architecture_id: str) -> None`

Schema (both `CREATE TABLE IF NOT EXISTS`, next to `labels`):

```sql
conversations (token TEXT PRIMARY KEY,
               session_id INTEGER NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE)
session_architectures (session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                       architecture_id TEXT NOT NULL, architecture_hash TEXT NOT NULL,
                       seq INTEGER NOT NULL, PRIMARY KEY (session_id, architecture_id))
```

- [ ] **Step 1: Write the failing tests**

```python
def test_a_conversation_token_names_one_session(store):
    sid = store.new_session("payments")
    store.add_conversation("kX3vT9qLm2ZpA7cR", sid)
    assert store.conversation_session("kX3vT9qLm2ZpA7cR") == sid
    assert store.conversation_session("AAAAAAAAAAAAAAAA") is None

def test_the_architecture_read_again_becomes_the_last(store):
    sid = store.new_session("payments")
    store.note_architecture(sid, "a", "h1")
    store.note_architecture(sid, "b", "h2")
    store.note_architecture(sid, "a", "h3")
    assert list(store.architectures(sid).items()) == [("b", "h2"), ("a", "h3")]
    store.forget_architecture(sid, "a")
    assert store.architectures(sid) == {"b": "h2"}

def test_a_purged_session_takes_its_conversation_and_architectures(store):
    # started 31 days before `today`: purge_sessions deletes it, the cascade the rest
    ...  assert store.conversation_session(token) is None and store.architectures(sid) == {}

def test_exchanges_counts_the_stored_questions(store):
    sid = store.new_session("payments")
    store.add_exchange(sid, "q1", "a1", {}); store.add_exchange(sid, "q2", "a2", {})
    assert store.exchanges(sid) == 2
```

Also: a database file created before this step (build one with the old `SCHEMA` text, or a file
without the two tables) opens and gets them.

- [ ] **Step 2:** `uv run pytest tests/test_agent_store.py -q` → the new tests FAIL (no attribute).
- [ ] **Step 3:** Add the tables and the six methods. `note_architecture` is one statement:
  insert, on conflict update the hash and set `seq` to the session's `MAX(seq) + 1`.
- [ ] **Step 4:** `uv run pytest tests/test_agent_store.py -q` → PASS.

---

### Task 3: A session can continue a stored one

**Files:**
- Modify: `src/agent/session.py`
- Test: `tests/test_agent_session.py`

**Interfaces**
- Consumes: Task 2's `Store` methods.
- Produces:

```python
@dataclass(frozen=True)
class Resume:
    session_id: int
    architectures: dict[str, str]  # id -> hash, verified by the caller; the last key was read last

AgentSession(..., resume: Resume | None = None)
```

Behaviour with `resume`: `_start` uses `resume.session_id` and makes no new session; `arch_hashes`
is a copy of `resume.architectures` and `last_arch` its last key; `_request` starts at
`store.exchanges(session_id)`; `questions` is the stored user messages. `new()` after a resumed
start opens a fresh session as before. With or without `resume`, `_architecture_read` also calls
`store.note_architecture`.

- [ ] **Step 1: Write the failing tests** (the file's own helpers build a session with `FakeLLM`)

```python
async def test_a_resumed_session_sees_the_earlier_exchange(tmp_path):
    # session 1 answers "q1"; a second AgentSession(resume=Resume(first.session_id, {}))
    # answers "q2": the messages its FakeLLM received contain "q1" and its answer,
    # second.session_id == first.session_id, and store.exchanges(...) == 2

async def test_a_resumed_session_continues_the_labels(tmp_path):
    # turn 1 searches (labels S1..); the resumed turn's search of another chunk gets the next number

async def test_a_resumed_session_records_without_a_second_read(tmp_path):
    # turn 1: get_architecture + search; turn 2 (resumed with store.architectures(sid)):
    # record_finding only -> the outcome is the proposal/confirmation, not "read the architecture"

async def test_a_resume_without_the_architecture_asks_for_a_read(tmp_path):
    # the same, resumed with Resume(sid, {}) -> "NOT DONE: read the architecture with get_architecture first"

async def test_a_read_architecture_is_stored_with_the_session(tmp_path):
    # after get_architecture: store.architectures(session.session_id) == {"<id>": "<hash>"}
```

- [ ] **Step 2:** Run them → FAIL (`resume` unknown).
- [ ] **Step 3:** Implement `Resume` and the three changes in `_start` and `_architecture_read`.
- [ ] **Step 4:** `uv run pytest tests/test_agent_session.py tests/test_agent_*.py -q` → PASS; the
  existing `test_architecture_reads_do_not_survive_new` still passes unchanged.

---

### Task 4: A masker whose numbers start after the conversation's

**Files:**
- Modify: `src/api/guardrails/pii.py`
- Test: `tests/test_api_pii.py`

**Interfaces — Produces:**
- `Masker(last: dict[str, int] | None = None)` — the highest number already used, per kind
- `last_masks(texts: Iterable[str]) -> dict[str, int]` — the highest `<KIND_n>` per kind in the texts

- [ ] **Step 1: Write the failing tests**

```python
def test_last_masks_reads_the_highest_number_of_each_kind():
    assert last_masks(["mail <EMAIL_2> and <EMAIL_1>", "call <PHONE_1>"]) == {
        "EMAIL": 2,
        "PHONE": 1,
    }
    assert last_masks([]) == {}


def test_a_masker_numbers_after_the_ones_it_was_given():
    m = Masker(last={"EMAIL": 2})
    assert m.mask("write to ann@example.com") == "write to <EMAIL_3>"
    assert m.unmask("<EMAIL_3> and <EMAIL_1>") == "ann@example.com and <EMAIL_1>"
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement (the constructor seeds `_last`; `last_masks`
  uses the module's `MASK` pattern). **Step 4:** `uv run pytest tests/test_api_pii.py
  tests/test_api_masking.py -q` → PASS, the existing tests unchanged.

---

### Task 5: The API starts and continues a conversation

**Files:**
- Create: `src/api/conversations.py`
- Modify: `src/api/schemas.py`, `src/api/settings.py`, `config/api.yaml`, `src/api/deps.py`,
  `src/api/runs.py`
- Test: `tests/test_api_conversations.py` (new), `tests/test_api_settings.py`

**Interfaces**
- Consumes: Tasks 2–4.
- Produces:

```python
# src/api/schemas.py
ConversationId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16}$")]
class AskRequest:  question; new_conversation: bool = False; conversation_id: ConversationId | None = None
                   # a validator: both set -> ValueError (422)
class AskResponse: ...; conversation_id: str | None = None

# src/api/conversations.py
def new_token() -> str                      # secrets.token_urlsafe(12)
@dataclass
class Conversation:
    session_id: int | None                  # None: a first turn, its session does not exist yet
    token: str | None = None                # set when the conversation is bound or resolved
class Taken:                                # conversations with a request in progress (ADR-0018)
    def take(self, session_id: int) -> bool
    def free(self, session_id: int) -> None
async def verified(runtime: TeamRuntime, session_id: int, *, timeout: float) -> dict[str, str]

# src/api/runs.py
Resources.taken: Taken
Admission.conversation: Conversation | None
admit(..., new_conversation: bool = False, conversation_id: str | None = None)
run_agent(..., resume: Resume | None = None)
AgentRun.labels: dict[str, str]; AgentRun.architectures: dict[str, str]
```

`verified` reads `store.architectures(session_id)` and calls `approvals.current_hash` for each id:
a hash that differs, a `None`, or an `ApiError` of the registry (`busy`) deletes the row
(`forget_architecture`) and leaves the id out; the order of the rest is kept.

`admit`, for a follow-up, in the order of the design (§5.4): after `check_rate` resolve the token
in the caller's team store (`await res.teams.get(team)`; 404); if the conversation's stored
messages have masks and this question got masks, mask the typed question again with
`Masker(last=last_masks(...))` and put that text on the admission and on the trace line
(`trace.line["question"]`); the injection check as today; `store.exchanges(...) >=
max_conversation_turns` → 409 `conversation_full`; `res.taken.take` → 409 `conversation_busy`; no
cache lookup; the reservation. `Admission.close()` frees the conversation (it runs on every path
and a second call does nothing).

`handle_ask`: a follow-up runs with `Resume(session_id, await verified(...))`; a first turn that ran
binds `new_token()` to `run.session_id` with `add_conversation`; the response carries the token in
both cases. A follow-up is never written to the cache and has no stored answer for the fallback.

- [ ] **Step 1: Write the failing tests** in `tests/test_api_conversations.py` (use `app_client`,
  `FakeLLM`, `search_turn`, `fake_mcp` of `tests/api_fixtures.py`; a `FakeLLM` that records the
  messages it was called with)

```python
def test_a_request_without_a_conversation_is_unchanged(client):
    body = client.post("/v1/ask", json=QUESTION, headers=KEY).json()
    assert body["conversation_id"] is None

def test_a_first_turn_returns_a_token(client):
    body = ask(client, new_conversation=True)
    assert re.fullmatch(r"[A-Za-z0-9_-]{16}", body["conversation_id"])

def test_a_follow_up_sees_the_first_turn_and_keeps_the_token(client, llm):
    token = ask(client, "How do I back up DynamoDB?", new_conversation=True)["conversation_id"]
    body = ask(client, "And how often?", conversation_id=token)
    assert body["conversation_id"] == token
    assert "How do I back up DynamoDB?" in text_of(llm.calls[-1]["messages"])

def test_both_fields_are_a_422(client): ...
@pytest.mark.parametrize("bad", ["short", "x" * 17, "bad token here!!", 5])
def test_a_token_of_another_form_is_a_422(client, bad): ...
def test_an_unknown_token_is_a_404(client):
    r = client.post("/v1/ask", json={**QUESTION, "conversation_id": "A" * 16}, headers=KEY)
    assert (r.status_code, r.json()["code"]) == (404, "conversation_not_found")

def test_another_teams_token_is_the_same_404(two_team_client): ...          # Review Focus 5
def test_a_token_after_the_database_was_rebuilt_is_a_404(tmp_path): ...     # Review Focus 1
def test_the_turn_cap_is_a_409(client):  # max_conversation_turns=2 through the fixture's env
    ... assert (r.status_code, r.json()["code"]) == (409, "conversation_full")
def test_a_second_request_in_a_running_conversation_is_a_409(app): ...       # Review Focus 2
    # hold the first run inside FakeLLM with an asyncio.Event; the second gets conversation_busy;
    # release; a third request succeeds
def test_a_stream_the_client_left_frees_the_conversation(app): ...          # Review Focus 2
def test_the_refusals_are_statuses_on_the_stream_too(client):
    r = client.post("/v1/ask/stream", json={**QUESTION, "conversation_id": "A" * 16}, headers=KEY)
    assert r.status_code == 404
def test_the_done_event_carries_the_token(client): ...

def test_a_follow_up_numbers_its_masks_after_the_history(client, llm):      # Review Focus 4
    token = ask(client, "Mail ann@example.com about backups", new_conversation=True)["conversation_id"]
    ask(client, "And bob@example.com?", conversation_id=token)
    sent = text_of(llm.calls[-1]["messages"])
    assert "<EMAIL_1>" in sent and "<EMAIL_2>" in sent and "example.com" not in sent

def test_a_follow_up_records_without_a_second_read(client, llm):            # scope B
    # turn 1: get_architecture + search_corpus; turn 2: record_finding only
    body = ask(client, "Record REL09-BP01 as high", conversation_id=token)
    assert [a["best_practice"] for a in body["pending_approvals"]] == ["REL09-BP01"]

def test_a_changed_architecture_must_be_read_again(client, llm, registry):  # Review Focus 3
    # edit the architecture file between the turns: no approval, the tool result says to read it
def test_a_registry_that_does_not_answer_is_not_a_failure(client, llm): ... # Review Focus 3

def test_the_token_is_in_no_trace_and_no_log(client, tmp_path, caplog):
    token = ask(client, new_conversation=True)["conversation_id"]
    ask(client, conversation_id=token)
    assert token not in trace_text(tmp_path) and token not in caplog.text
```

In `tests/test_api_settings.py`: `api.max_conversation_turns == 20`.

- [ ] **Step 2:** `uv run pytest tests/test_api_conversations.py -q` → FAIL.
- [ ] **Step 3:** Implement in this order, running the file after each: schemas and settings;
  `conversations.py`; `admit`; `run_agent` and `handle_ask`; `get_admission` passes the two fields.
- [ ] **Step 4:** `uv run pytest tests/test_api_*.py -q` → PASS (the existing API tests unchanged).

---

### Task 6: The cache and a conversation's first turn

**Files:**
- Modify: `src/api/cache.py` (`CACHE_FORMAT = 2`, the docstring), `src/api/runs.py`
  (`_store`, `_from_cache`, the hit path of `handle_ask`), `src/api/conversations.py`
- Test: `tests/test_api_cache.py`, `tests/test_api_conversations.py`

**Interfaces**
- Consumes: `AgentRun.labels`, `AgentRun.architectures` (Task 5).
- Produces: a cache entry's body with two more keys, `labels` and `architectures`, kept out of
  `AskResponse`; and

```python
# src/api/conversations.py
def seed(store: Store, team: str, *, question: str, answer: str, meta: dict,
         labels: dict[str, str], architectures: dict[str, str]) -> int
    # the session a cache hit leaves: a new session with the exchange, the labels and the
    # architecture rows; returns its id
```

- [ ] **Step 1: Write the failing tests**

```python
def test_a_first_turn_can_be_a_cache_hit_and_still_starts_a_conversation(client, llm):
    ask(client, QUESTION_TEXT)                                   # fills the cache, no conversation
    body = ask(client, QUESTION_TEXT, new_conversation=True)
    assert body["cached"] is True and body["conversation_id"]
    calls = len(llm.calls)
    follow = ask(client, "Which source says so?", conversation_id=body["conversation_id"])
    assert len(llm.calls) > calls and follow["cached"] is False
    assert "Use backups [S1]." in text_of(llm.calls[-1]["messages"])

def test_a_follow_up_after_a_hit_continues_the_cached_labels(client, llm):
    # the follow-up's search of a new chunk is labelled after the highest cached label, and a
    # citation of S1 in its answer resolves to the cached source
def test_two_conversations_from_one_hit_do_not_share_a_session(client): ...
def test_a_follow_up_is_never_a_hit_and_never_stored(client, llm):
    # the same follow-up text in two conversations: two model runs; the same text as a plain
    # question afterwards: a miss
def test_the_same_question_twice_without_a_conversation_is_still_a_hit(client): ...   # the pitch, step 2
def test_a_degraded_first_turn_starts_no_conversation(client): ...     # FAULTS outage + a stored answer
def test_a_follow_up_in_an_outage_is_a_503(client): ...
def test_an_entry_of_the_old_format_is_a_miss(...): ...                # in tests/test_api_cache.py
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement: `_store` writes `run.labels` and
  `run.architectures` with the body; `_from_cache` builds the response from `CACHED_FIELDS` only
  and the admission keeps the other two; on a hit with `new_conversation`, `seed` then
  `add_conversation`. **Step 4:** `uv run pytest tests/test_api_cache.py
  tests/test_api_conversations.py tests/test_api_failover.py -q` → PASS.

---

### Task 7: The page shows the conversation

**Files:**
- Modify: `src/api/static/index.html`
- Test: `tests/test_api_page.py`

Behaviour (design §5.6): "Ask" sends `new_conversation: true` and clears the result; each response
is appended as a turn with its question above it; a follow-up row (`<input id="followup">`,
`<button id="send">`) is shown once a `done` event carried a `conversation_id` and sends
`{question, conversation_id}` to `/v1/ask/stream`; a 404 `conversation_not_found` or a 409
`conversation_full` hides the row and says "this conversation has ended: ask a new question"; a 409
`conversation_busy` says to wait; "Run a review" hides the row. All text through `textContent`.

- [ ] **Step 1: Write the failing tests** (the file's existing style: assertions on the served HTML
  and its policy)

```python
def test_the_page_has_a_follow_up_row_hidden_at_first(
    page,
): ...  # id="followup", id="send", hidden
def test_the_page_sends_the_two_conversation_fields(page):
    assert "new_conversation" in page and "conversation_id" in page


def test_the_page_still_writes_no_html_from_the_service(
    page,
): ...  # no innerHTML / insertAdjacentHTML
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `uv run pytest
  tests/test_api_page.py -q` → PASS (the policy test recomputes the hashes from the file).
- [ ] **Step 5: Look at it.** With the service of Task 8 running, in the browser: a question, a
  follow-up, "the same first question again" from the top box (`cached: yes`), a restart of the
  service then a follow-up (the "ended" message). No console error, no policy violation.

---

### Task 8: The live check and the scenario

**Files:**
- Modify: `scripts/demo_scenario.py`; a new `evals/e2e/results/2026-12-08.json` (written by
  `--save`; the file of 07.12 stays)

Two more steps after the existing ten, each with its check in `checks_of`:

| Step | Request | Check |
|---|---|---|
| 11. a conversation starts | a streamed question about `lakehouse-iceberg` with `new_conversation` | 200, a 16-character `conversation_id` |
| 12. a follow-up | "Which of these is the most urgent, and why?" with that id | 200, the same id, `cached: false`, the trace of the request has the first question in its input |

- [ ] **Step 1:** Add the steps and their checks; `PAID_STEPS` gains both.
- [ ] **Step 2:** Estimate, stated before the run: the scenario was ≈ $0.013 for ten steps; two
  more agent requests ≈ $0.01–0.02; three manual follow-ups on the page (one that records a
  finding) ≈ $0.03. **≈ $0.05 in all.**
- [ ] **Step 3:** Start the service from the worktree (`make serve`, the main checkout's `.env`
  and index copied or pointed to; the service of the main checkout stopped first, it holds port
  8000), run `uv run python scripts/demo_scenario.py --save`. Expected: every check passes; note
  the cost.
- [ ] **Step 4:** On the page: a review-like question about `lakehouse-iceberg` in a conversation,
  then "Record <id> as high" as a follow-up. Note in the outcome record whether the model read the
  architecture again or recorded directly (both are correct; the direct one is what B adds).

---

### Task 9: The documents

**Files:**
- Modify: `GLOSSARY.md`, `README.md`, `REPORT-Course-Project.md`, `docs/hw4-implementation-steps.md`,
  `docs/pitch.md`, `CLAUDE.md` (only if the structure block names a changed file)

- [ ] **Step 1: `GLOSSARY.md`** — a term **Conversation**: "A sequence of Requests of one Team that
  share one Session: its history, its source labels and the Architectures it read. Started with
  `new_conversation`, continued with its token. _Avoid_: chat (the stage-3 CLI), thread, session id
  (the number in the trace)". Check the neighbouring terms **Request**, **Mask** ("within a
  Request" → "within a Request, and numbered on within a Conversation") and **Approval**.
- [ ] **Step 2: `README.md`** — the API block: one `curl` that starts a conversation and one that
  continues it; the three errors; the limits (20 turns, a follow-up is not cached, earlier masks
  stay masks, a review job starts no conversation); the threat model table: a row "the conversation
  token" (a capability inside a team; 96 random bits; not in traces or logs; in demo mode it is the
  only thing between two visitors).
- [ ] **Step 3: `REPORT-Course-Project.md`** — §5.2: replace "One request is not a conversation"
  with what holds now and what does not (the non-goals of the design); §4.1: the two scenario rows
  with their measured numbers from Task 8; the "future work" line loses the conversation.
- [ ] **Step 4: `docs/hw4-implementation-steps.md`** — the row of step 41 (status `🔄` with the
  branch until the PR exists); the "Step 41" section, at most 10 lines of "Done"; the conversation
  row leaves "Improvements after the pitch"; §6: F42 closed by this step (the HW 3 file is a frozen
  record and is not edited), and a new finding for the non-goal "the critic's one set of
  rejections" only if F63 does not already cover it; §5 the spend of Task 8; §8 a line of the plan
  change log ("08.12: Petro reversed D28: a conversation over the API, step 41"); §9 the AI-first
  log (the agent's estimate of B was twice too high before it read the code).
- [ ] **Step 5: `docs/pitch.md`** — one optional line after the cache step: "a follow-up in the box
  under the answer".
- [ ] **Step 6:** `grep -rn "its own conversation\|not a conversation\|conversation_id" README.md
  REPORT-Course-Project.md docs/hw4-implementation-steps.md GLOSSARY.md` → no line still says a
  request cannot be continued.

---

### Task 10: The gates and the review

- [ ] **Step 1:** `make check` → green; the count is above 1613 by the tests of Tasks 2–7.
- [ ] **Step 2:** `git status --short` shows only the files this plan names (plus the two new docs
  under `docs/superpowers/`).
- [ ] **Step 3:** Run the code review of the branch against the design (`docs/GIT_RULES.md` §1:
  after green gates, without asking); report its findings verbatim.
- [ ] **Step 4:** Report "ready to commit" with the evidence line. Commit, push and the PR to `hw4`
  wait for Petro's word.
