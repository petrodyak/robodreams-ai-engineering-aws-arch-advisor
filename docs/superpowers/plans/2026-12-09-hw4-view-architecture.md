# View an Architecture on the Page — Implementation Plan (patch 40.12)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `View` button on the page shows the text of the selected architecture (components,
settings, NFR), which today can only be picked from a list.

**Architecture:** A new read-only route `GET /v1/architectures/{architecture_id}` returns one
architecture of the caller's team. It reads through the team's MCP server (`get_architecture`),
the way the agent and the approval check do, so team isolation and the file's validation stay in
one place (ADR-0009). The page calls the route and writes the document into a panel under the
architecture row with `textContent`. No model call: the feature costs $0.

**Tech Stack:** FastAPI, the existing `McpTools` / `execute`, the one static file
`src/api/static/index.html` (no framework, no build step), pytest with the fakes of
`tests/api_fixtures.py`.

**Spec:** `docs/superpowers/specs/2026-12-05-hw4-service-design.md` §3 (routes),
§14 (the page); both sections are amended by this unit. The design below was agreed in chat on
09.12 (Petro: option 1, "так давай роби план реалізації").

## Design (agreed 09.12)

Approaches considered:

1. **A new route over MCP `get_architecture` (chosen).** Isolation and validation are the MCP
   server's, as everywhere else; the user sees the document the model sees.
2. The full documents inside `GET /v1/architectures`. Rejected: N MCP calls on every page load and
   a changed shape of an existing answer.
3. The route reads the JSON file itself. Rejected: it goes around the registry's checks (team
   folder, links, schema), against ADR-0009.

The page (my calls, Petro can change them): a readable text view, not raw JSON; a panel under the
row, not a dialog, so the findings of a review can be read next to the architecture.

```
Architecture: [streaming-ingest — Clickstream ingestion ▾]  [View]  [Run a review]
┌──────────────────────────────────────────────────────────────────┐
│ Clickstream ingestion · eu-central-1 · updated 2026-11-18        │
│ Web and mobile clickstream events arrive in Kinesis …            │
│ Amazon Kinesis Data Streams — Event stream from the web and …    │
│   capacity_mode: provisioned · shards: 4 · retention_hours: 24 … │
│ NFR — rpo_minutes: 15 · rto_minutes: 60 · availability: 99.9 …   │
└──────────────────────────────────────────────────────────────────┘
```

## Global Constraints

- Branch `hw4-patch-40.12-view-architecture`, cut from `hw4` at bfe16b9 (the merge of PR #86); the
  PR's base is `hw4`. `main` is frozen.
- **No commit steps in the tasks.** Commit, push and PR happen only on Petro's explicit word
  (`docs/GIT_RULES.md` §0); the unit is one `feat:` commit plus the `docs:` commit that names the PR.
- `make check` is green before the commit; no expected value is edited to make a test pass.
- No new dependency. No model call, no paid run in the tests.
- Every repository artefact is in English.
- The page: one file, nothing from another origin, every text from the service written with
  `textContent`; none of the sinks `tests/test_api_page.py` forbids (`innerHTML`, `.setAttribute(` …).
- A refusal has the one error shape of spec §3; no text of a failed tool reaches a client (F104).
- Unit 40.6 (F99: the routes without an admission write no trace line, log line or metric) is in
  work in another worktree. The new route behaves as `GET /v1/architectures` does today; whichever
  of the two units merges second gives the new route the same treatment.

## Review Focus

1. **The selection changes while a view is loading** → the panel shows the architecture that is
   selected now, never the late answer of the previous one. (Task 2, browser check 3.2.)
2. **The file changed or is gone between the list and the click** (or the id is another team's)
   → 404 `not_found` in the error line, the panel closes; the message never says that the id
   exists elsewhere. (Task 1 tests; the real-registry test.)
3. **The registry does not answer** → 503 `busy` with `Retry-After`, never a 500 and never the
   tool's error text. (Task 1 tests.)
4. **The description or a setting holds markup** (`<img onerror=…>`) → shown as text. (Task 2: the
   existing sink test; browser check 3.2 calls the renderer with such a document.)
5. **A setting that is `false` or `0`** → printed as `false` / `0`, not dropped. (Browser check 3.2:
   `enhanced_fan_out: false` of `streaming-ingest`.)

---

### Task 1: The route `GET /v1/architectures/{architecture_id}`

**Files:**
- Modify: `src/api/routes/reviews.py` (the new route after `architectures`; the module docstring's
  first line names it)
- Test: `tests/test_api_jobs.py`, `tests/test_api_limits.py`
- Docs: the spec §3 route list and one paragraph; `README.md` (the curl list near line 636, the
  sentence near line 764)

**Interfaces:**
- Consumes: `execute("get_architecture", {"architecture_id": id}, entries, timeout=…)` →
  `ToolOutcome(text, is_error)`; with `on_architecture=None` a success's `text` is the JSON of the
  `Architecture`. `registry_busy()` and `NO_ANSWER` of `src/api/approvals.py`; `ARCH_ID` and
  `Architecture` of `src/mcp_server/registry.py`.
- Produces: `GET /v1/architectures/{architecture_id}` → 200 with the `Architecture` document
  (`id`, `team`, `name`, `description`, `region`, `updated`, `components[{service, purpose,
  settings}]`, `nfr`). 404 `{"error": {"code": "not_found", "message": "no architecture <id> for
  your team"}}`. 503 `busy` with `Retry-After: 5`. 422 for an id outside `ARCH_ID`.

- [ ] **Step 1: Write the failing tests** in `tests/test_api_jobs.py` (the fake MCP answers
  `get_architecture` with `LAKEHOUSE` for every id but `payments-core`, which is its 403):

```python
def test_one_architecture_is_the_registrys_document(tmp_path):
    with app_client(tmp_path, llm=None) as (c, _a):  # no model key is needed
        r = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert r.status_code == 200 and r.json() == LAKEHOUSE


@pytest.mark.parametrize("arch_id", ["payments-core", "streaming-ingest"])
def test_an_architecture_the_team_cannot_read_is_404(tmp_path, arch_id):
    # payments-core: the server's 403; streaming-ingest: the fake answers with another document
    with app_client(tmp_path) as (c, _a):
        r = c.get(f"/v1/architectures/{arch_id}", headers=KEY)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    assert r.json()["error"]["message"] == f"no architecture {arch_id} for your team"


@pytest.mark.parametrize("arch_id", ["A", "ab", "Lakehouse", "a" * 41, "a_b_c"])
def test_a_bad_architecture_id_in_the_path_is_422(tmp_path, arch_id):
    with app_client(tmp_path) as (c, _a):
        assert c.get(f"/v1/architectures/{arch_id}", headers=KEY).status_code == 422


@pytest.mark.parametrize("client", [{"die_after": 0}, {"fail_start": True}])
def test_one_architecture_with_a_dead_registry_is_503(tmp_path, client):
    dead = Teams(
        settings(tmp_path),
        mcp_factory=lambda t: fake_mcp(t, FakeMcpClient(**client)),
    )
    with app_client(tmp_path, teams=dead) as (c, _a):
        r = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "busy"
    assert r.headers["Retry-After"] == "5"
    assert "MCP" not in r.text  # the tool's own text stays inside
    assert (
        "approval" not in r.json()["error"]["message"]
    )  # no approval is part of this call


def test_one_architecture_through_the_real_registry_keeps_the_teams_apart(tmp_path):
    # the real MCP server of each team (a process per team), over the repository's registry
    with app_client(tmp_path, teams=Teams(settings(tmp_path))) as (c, _a):
        own = c.get("/v1/architectures/lakehouse-iceberg", headers=DEMO_KEY)
        foreign = c.get("/v1/architectures/payments-core", headers=DEMO_KEY)
        missing = c.get("/v1/architectures/no-such-arch", headers=DEMO_KEY)
        other_team = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert own.status_code == 200 and own.json() == LAKEHOUSE
    assert foreign.status_code == missing.status_code == other_team.status_code == 404
    assert "data-platform" not in other_team.text and "403" not in foreign.text
```

  `LAKEHOUSE` is imported from `tests.agent_fixtures`. In `tests/test_api_limits.py`, next to
  `test_the_job_poll_is_limited`:

```python
def test_the_view_of_an_architecture_is_limited(tmp_path):
    server = FakeServer()
    _fill(server, "key:pay-ci", 120)
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, _app):
        r = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_api_jobs.py tests/test_api_limits.py -k "architecture" -q`
Expected: the new tests FAIL with 404 `not_found` of an unknown route (the 422 and 503 ones too).

- [ ] **Step 3: Implement** in `src/api/routes/reviews.py`:

```python
@router.get("/architectures/{architecture_id}")
async def architecture(
    architecture_id: Annotated[str, Path(pattern=ARCH_ID)],
    caller: CallerDep,
    res: ResourcesDep,
) -> Architecture:
```

  `registry_busy()` of `src/api/approvals.py` says "the approval stays pending", which is not true
  of a read. It gets one optional parameter, `registry_busy(then: str = "the approval stays
  pending, try again")`, and the two routes of this file pass `then="try again"` (my call: the
  list route's message is corrected with it; its code, status and `Retry-After` do not change).

  The body follows `architectures` above it: `team.mcp is None` → `registry_busy(...)`; `execute`
  of `get_architecture` with `arch_hashes={}`; an error whose text starts with `NO_ANSWER` →
  `registry_busy(...)`; any other error (not found, another team's, a file that is no valid
  architecture, another document than the one asked for) → `ApiError(404, "not_found", f"no
  architecture {architecture_id} for your team")`, as `current_hash` reads the same outcomes; a
  success → `json.loads(outcome.text)`.

- [ ] **Step 4: Run the tests and see them pass**

Run: `uv run pytest tests/test_api_jobs.py tests/test_api_limits.py tests/test_api_page.py -q`
Expected: PASS, nothing else red.

- [ ] **Step 5: Documents.** Spec §3: the line
  `GET  /v1/architectures/{id} → 200 JSON  one architecture of the caller's team` (and the list
  route's own line, which the block lacks), plus a paragraph after the `POST /v1/reviews` one: the
  answer is the registry's document, read through the team's MCP server; 404 for an id that is not
  the team's, whatever the reason; no model call. README: a curl line
  `curl localhost:8000/v1/architectures/lakehouse-iceberg   # one architecture, as the model reads it`
  and half a sentence after "`GET /v1/architectures` lists the team's architectures".

### Task 2: The `View` button and the panel

**Files:**
- Modify: `src/api/static/index.html`
- Test: `tests/test_api_page.py`
- Docs: the spec §14 sketch and one sentence

**Interfaces:**
- Consumes: Task 1's route and its document; the page's own `call`, `el`, `showError`, `$`.
- Produces: `<button id="view">` between the select and `Run a review`; `<div id="arch" hidden>`
  right under that row; `viewArchitecture(toggle)`, `renderArchitecture(a)`, `hideArchitecture()`.

- [ ] **Step 1: Write the failing tests** in `tests/test_api_page.py`; add
  `"/v1/architectures/"` to `ROUTES`:

```python
def test_the_page_has_a_view_button_and_a_panel_hidden_at_first():
    html = PAGE.read_text(encoding="utf-8")
    assert '<button id="view">View</button>' in html
    panel = re.search(r'<div[^>]*id="arch"[^>]*>', html)
    assert panel and "hidden" in panel.group(0)
    assert (
        "`/v1/architectures/${encodeURIComponent(" in html
    )  # the id never raw in a path


def test_the_view_stays_usable_while_a_run_is_going():
    # reading the architecture next to a running review is the point: `busy` leaves it alone
    html = PAGE.read_text(encoding="utf-8")
    busy = html[html.index("function busy(on)") :]
    busy = busy[: busy.index("\n}\n")]
    assert '"view"' not in busy
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_api_page.py -q` — Expected: the two new tests FAIL.

- [ ] **Step 3: Implement** in `src/api/static/index.html`:
  - Markup and two style rules (`#arch`: the border of an approval item; `.settings`: muted, 13 px,
    indented).
  - `let shown = null;` — the id in the panel, `null` when it is closed.
  - `hideArchitecture()`: empties and hides the panel, `shown = null`, the button reads `View`.
  - `renderArchitecture(a)`: only `el(...)` nodes. A head line
    `${a.name} · ${a.region} · updated ${a.updated}`; the description; per component a line
    `${service} — ${purpose}` and a `.settings` line of `key: value` pairs joined with ` · `
    (`Object.entries`, so no key is named in the page and `false` / `0` are printed); a last line
    `NFR — …` built the same way.
  - `async viewArchitecture(toggle)`: reads the select's id; no id, or `toggle` with `shown === id`
    → `hideArchitecture()`. Else `call(...)`; **when the answer arrives and the select no longer
    holds that id, it is dropped** (Review Focus 1); else render, `shown = id`, the button reads
    `Hide`. A refusal → `hideArchitecture()` and `showError(error)`.
  - Listeners: a click on `View` → `viewArchitecture(true)`; `change` of the select, when a panel
    is open → `viewArchitecture(false)` (the panel follows the selection).
  - `busy()` and `clearResult()` are not touched: the panel outlives a run.
  - The comment at the top of the file names the architecture among the texts from the service.

- [ ] **Step 4: Run the tests and see them pass**

Run: `uv run pytest tests/test_api_page.py -q` — Expected: PASS (the CSP hash test included: the
hashes are computed from the file).

- [ ] **Step 5: Documents.** Spec §14: `[View]` in the sketch and one sentence: the button shows
  the selected architecture from `GET /v1/architectures/{id}` in a panel that stays open during a
  run.

### Task 3: Checkpoint — the browser, the gates, the record

- [ ] **Step 3.1: Start the service** — Redis from `compose.yaml`, then `make serve` with the page
  and demo mode on (`UI_ENABLED`, `DEMO_KEY_NAME` of `.env`). `View` asks no model: $0.
- [ ] **Step 3.2: Check in the browser** and note each result:
  1. `View` on `lakehouse-iceberg` opens the panel; the text equals
     `architectures/data-platform/lakehouse-iceberg.json` (name, every component, every setting, NFR).
  2. A second click hides it; the button reads `View` again.
  3. With the panel open, the select moved to `streaming-ingest` → the panel follows;
     `enhanced_fan_out: false` is printed.
  4. `renderArchitecture` called from the console with a description of `<img src=x onerror=…>`
     prints it as text; no element is created.
  5. Width 375 px: the lines wrap, no horizontal scroll.
  6. Light and dark scheme: the panel is readable in both.
  7. One review run with the panel open (paid, the agent's usual review: estimate under $0.10 of
     the HW 4 budget): the panel stays, `View` / `Hide` works during the run, the findings appear
     under it.
  8. `curl` of the route with the other team's id → 404 with the one error shape.
- [ ] **Step 3.3: `make check`** — green, counts noted for the commit's evidence line.
- [ ] **Step 3.4: The record** in `docs/hw4-implementation-steps.md`: row `40.12` in the status
  table and a section `### Patch 40.12 — view an architecture on the page` (branch, this plan,
  what each task changed, the calls made, the browser check's results, the note for unit 40.6).
  `CLAUDE.md` needs no change.
- [ ] **Step 3.5: Report "ready to commit"** to Petro with the diff summary and the evidence; then
  the code review (`docs/GIT_RULES.md` §1), its findings reported verbatim. Commit, push and PR on
  his word.
