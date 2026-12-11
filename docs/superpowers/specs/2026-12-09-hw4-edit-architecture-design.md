# Add and edit an architecture from the page — design (patch 40.13)

Status: draft for Petro's approval (09.12). Amends the HW 4 spec
(`2026-12-05-hw4-service-design.md`) §2, §3, §9, §14, §22. Builds on patch 40.12
(`GET /v1/architectures/{id}` and the `View` panel).

## 1. Intent

At the pitch of 10.12 Petro shows the product on an architecture he enters himself: he adds a new
architecture, or changes one setting of an existing one, runs a review, and the product checks it.
Today a review can only be run on the three architectures that ship in Git
(`architectures/<team>/<id>.json`); nothing over the API writes an architecture.

Words of this document: a **shipped architecture** is a file of the Git registry
`architectures/<team>/`; an **added architecture** is one written through the API. Both go into
`GLOSSARY.md`.

## 2. Goals, non-goals, anti-goals

Goals:

- A user of a team adds an architecture and changes an added one over the API and on a page of its
  own, a form.
- A review, the `View` panel, the approvals and a conversation work on an added architecture exactly
  as on a shipped one, with no change to the agent loop.
- The demo: `Edit` on `streaming-ingest` → saved as `streaming-ingest-v2` with
  `reader_replicas: 2` → a review of the copy → the finding about the single writer is gone;
  a finding of the review can be approved.

Non-goals (stated in spec §22):

- Deleting an added architecture. The sandbox team's are removed by a restart; another team's are
  removed by hand from the volume.
- Changing a shipped architecture in place. `Edit` on one saves a copy under a new id.
- Starting a review on save. A paid call stays behind its own click.
- A history of versions of an added architecture.

Anti-goals (the unit has failed if one of these is true, even when the demo works):

- The model can cause a write to the registry.
- A file under `architectures/` in Git is changed or created by the service.
- The HW 3 CLI or the HW 3 / HW 2 evals see an added architecture, or any of their results move.
- A team reads, lists or overwrites another team's added architecture, or learns that an id exists
  in another team.
- A cached answer is served after the architecture it read was changed.

## 3. Constraints

- `main` is frozen; the unit is branch `hw4-patch-40.13-edit-architecture`, cut from `hw4` after
  PR of patch 40.12 is merged (or from the 40.12 branch if Petro says to stack). Commit, push and PR
  only on Petro's word.
- No new dependency. No model call in the tests. The feature itself costs $0; the browser check
  runs one paid review (estimate ≈ $0.01–0.02, under the $1 rule).
- The pages: static files, no framework, no build step, nothing from another origin, every text
  from the service written with `textContent`, none of the sinks `tests/test_api_page.py` forbids.
  The policy has `form-action 'none'`, so the form is sent with `fetch`, never submitted.
- One error shape (spec §3). No text of a failed tool or of an exception reaches a client (F104).
- `src/mcp_server/registry.py` `Architecture` and `architectures/architecture.schema.json` do not
  change (the model sees the same document shape).
- Unit 40.6 (F99, observability of the routes without an admission) is in work in another worktree.
  The new routes behave as `GET /v1/architectures` does today; whichever unit merges second gives
  them the same treatment.

## 4. Approaches considered

Where an added architecture lives:

1. **A second, writable registry folder on the volume (chosen, Petro 09.12).**
   `<var_dir>/architectures/<team>/<id>.json`. The team's MCP server reads the shipped folder and
   this one; reviews, approvals and hashes work unchanged. Git, the HW 3 CLI and the evals are not
   touched, because they start the server without the second folder.
2. Writing into `architectures/<team>/`. Rejected: demo files land in the Git working tree, the HW 3
   evals read the same folder (a third `data-platform` architecture changes t14), and in the
   container a visitor's file cannot be told from a shipped one, so the sandbox cannot be rebuilt.
3. No storage: the document travels in the body of `POST /v1/reviews`. Rejected: `record_finding`
   and the approvals check the architecture's hash through the registry, so a finding of such a
   review could not be approved; "edit" has no meaning; the agent loop would change.

Who writes:

1. **The API writes the file, with the registry module's own checks (chosen, Petro 09.12).**
   Recorded as ADR-0020, "The registry is written by the API, never by a tool".
2. An MCP write tool kept out of the model's list by the client's allow-list. Rejected: ADR-0009
   says the server has "no write tool"; the same server plugs into Claude Code or Claude Desktop,
   where a model gets every tool; a model must not be able to change what it reviews (ADR-0010); a
   tool result is text for a model, and a form needs the field of a refusal.
3. The write through the approval queue. Rejected: the queue confirms an action a model started; a
   person's own form needs no second confirmation.

The page:

1. **A form (chosen, Petro 09.12).** It is what the demo shows.
2. A JSON text area. Rejected: a tool for developers, and a stray comma is a live 422.

## 5. The design

### 5.1 Storage and the MCP server

- The added registry root is `<var_dir>/architectures/` (`var/api/architectures/` locally, the
  volume in the container). One folder per team, created on the team's first write.
- The API starts a team's MCP server with one more environment variable, `ADDED_REGISTRY`, the
  absolute path of that root. Without the variable the server behaves exactly as today; the HW 3
  CLI, `make mcp-inspect` and both eval runners do not set it.
- `list_architectures`: the rows of the shipped folder in today's order, then the rows of the added
  folder (no sort over both: with no added folder the answer is byte for byte today's); the shape
  of a row does not change. If the same id is in both (a file placed by hand), the shipped one is
  listed and the other is ignored.
- `get_architecture`: the shipped file of the team, else the added file of the team, else the
  existing 403 / 404 logic. `owner_of` keeps looking at shipped folders only: an id that only exists
  as another team's added architecture is a plain "not found".
- The added folder goes through the same checks as the shipped one (`team_dir`, `resolve_path`,
  `load_architecture`: no link, the path inside the folder, the id equals the file name, the team
  equals the folder).
- The server stays read-only: no tool is added, the tool texts (`prompts/agent_tools_*.json`) and
  `tools_version` do not change.

### 5.2 The write route

`PUT /v1/architectures/{architecture_id}` — the id in the path, by the registry's pattern (else
422). Body:

```json
{"name": "…", "description": "…", "region": "eu-central-1",
 "components": [{"service": "…", "purpose": "…", "settings": {"reader_replicas": 2}}],
 "nfr": {"rpo_minutes": 15, "rto_minutes": 60, "availability": 99.9, "budget_usd_month": 5000}}
```

- `team` comes from the caller's key, `id` from the path, `updated` is the server's date (UTC). A
  body that carries any of the three is a 422 (`extra="forbid"`), so a client cannot believe it set
  them.
- The body model is the API's own (`src/api/schemas.py`), stricter than `Architecture`: the same
  fields and types, plus length limits (below). The stored document is built from it and validated
  once more as `Architecture` before the write.
- **Personal data is masked before the write** (my call, from ADR-0019 as amended by patch 40.3:
  "text stored for the model's later requests … carries masks with no number"). A
  `get_architecture` result reaches the model as it is stored, and until now that was safe only
  because a person reviewed every shipped file. Every text of the body (`name`, `description`,
  `service`, `purpose`, string setting values) is stored through `pii.redact_for_memory`, as the
  reason of a rejection is. So the answer of the `PUT`, the `View` panel, the form of a later `Edit`
  and the architecture's hash all show the stored text, `<EMAIL>` in place of an address. The
  README names the limit it inherits (F117: a value such as `ami-0671234567` reads as a phone and
  is stored as `<PHONE>`; twelve-digit AWS account ids are not masked).
- A 422 is FastAPI's own body, as on every route (HW 4 spec §3): it names the field in `loc` and
  repeats the caller's own input in `input`. No validation handler is added.
- Answers: 201 with the stored document when the id is new, 200 when an added architecture was
  replaced. The document has the shape of `GET /v1/architectures/{id}`.
- 409 `shipped_architecture` when the id is a shipped architecture of the caller's team: "this
  architecture ships with the service; save it under another id".
- 409 `architecture_limit` when the team already has `max_added_architectures` (config/api.yaml,
  10) and the id is new. A replace is never refused by the limit.
- 400 `blocked_by_guardrail` when a text of the body reads as an instruction to the model; the
  message names the field (`components.2.purpose`), never the text. Checked: `name`, `description`,
  every `service`, `purpose`, setting key and string setting value, each as typed and as the mask of
  personal data leaves it (the way a rejection's reason is checked, `routes/approvals.py`).
- The key and the bucket of every route (patch 40.4) apply; no admission, no budget, no model call.
  The body limit (413) already applies.
- The write is atomic: a temporary file in the team's folder, then a rename. Two writes of one team
  do not interleave (the service is one process: the count, the check and the rename run without an
  `await` between them, or under a lock per team).
- The API uses `team_dir` / `resolve_path` of `src/mcp_server/registry.py` for the path and
  `Architecture` for the document: no second copy of the access rule.
- After a write nothing else is told to anyone: the next `list_architectures` /
  `get_architecture` of the MCP server reads the new file.

Length limits of the body (my call; none exists today because shipped files are reviewed by a
person): `name` 1–100, `description` 1–2,000, `service` 1–100, `purpose` 1–300, 1–12 components,
at most 20 settings a component, a setting key `^[a-z][a-z0-9_]{0,39}$`, a string setting value at
most 100 characters. The largest shipped architecture has 5 components, 8 settings a component, a
36-character key and a 27-character value. A body at every limit is about 45 KB of ASCII, under
`max_body_bytes` (64 KB), so the refusal of a too-large form names its field; a body of escaped
non-ASCII text can still be a 413, which the form shows as "the architecture is too large".

### 5.3 The list marks added architectures

`GET /v1/architectures` (the API route, not the MCP tool) adds `"added": true | false` to every
row: true when `<added root>/<team>/<id>.json` is a file and no shipped file has the id. The page
uses it to choose between "replace" and "save a copy". The MCP tool's answer, which the model
reads, is unchanged.

### 5.4 What follows a change

- **The answer cache.** `team_files_hash` covers the shipped and the added files of the team, so a
  write changes every cache key of the team.
- **Approvals.** A pending approval of the replaced version answers 409 `stale_approval`, as today.
- **Conversations.** A follow-up whose architecture changed is handled by the existing hash check
  of step 41.
- **A running review** reads the architecture once, by `get_architecture`; a write during the run
  changes nothing in it, and its findings carry the hash of what it read.
- **The sandbox (D47).** At every start the added folder of the demo key's team is renamed to
  `<folder>.prev` (the earlier `.prev` is replaced: one generation is kept), like the team's two
  database files. The README says that a demo architecture is prepared after the last restart.

### 5.5 The page

A second static file, `src/api/static/architecture.html`, served at `GET /architecture` under the
same conditions and headers as `/` (`UI_ENABLED`, the content security policy with the hash of its
own inline script and style).

```
AWS Architecture Advisor · architecture        team: data-platform   [← Back]
Id:          [streaming-ingest-v2 ]     Region: [eu-central-1]
Name:        [Clickstream ingestion v2                       ]
Description: [Web and mobile clickstream events arrive in …  ]
NFR:   RPO min [15]  RTO min [60]  Availability % [99.9]  Budget $/mo [5000]
Components
 ┌ Service [Amazon Aurora          ]  Purpose [Sessions database    ] [Remove]
 │ Settings, one "key: value" per line
 │ [ reader_replicas: 2
 │   backup_retention_days: 7      ]
 └
 [+ Add component]
[Save]      components.1.settings: line 2 has no ":"            (the error line)
```

- The main page gets `New` and `Edit` beside `View`. `New` opens `/architecture`; `Edit` opens
  `/architecture?id=<selected id>`.
- With `?id=`: the page reads `GET /v1/architectures/{id}` and the list. An added architecture is
  loaded with its id locked; `Save` replaces it. A shipped one is loaded as a copy: the id field is
  empty and must be filled, and a line says "a shipped architecture is saved as a copy".
- Settings are a text area, one `key: value` per line, split at the first `:`. `true` / `false`
  become booleans, a whole number an integer, a decimal number a float, anything else a string. A
  line without `:`, an empty key or a key twice is an error named with its line, before any request.
  Known limit: a string setting that reads as a number or as `true` / `false` cannot be entered.
- `Save` sends the `PUT`. A 422 / 400 / 409 is shown in the error line with the field the service
  named; for a 422 the form prints `loc` and `msg` of the first entry itself (the main page's
  helper prints `msg` only). On success the browser goes to `/?architecture=<id>`; the main page selects that id in its
  list (an unknown id in the query is ignored). The review is started there, by its own click.
- The "Start from" list of the first sketch is dropped: `Edit` on the main page already is "start
  from a copy" (my call).

### 5.6 Documents

- HW 4 spec: a decision row D49 in §2 ("An architecture is added and changed over the API; it
  lives in a second registry folder on the volume, written by the API and read through the MCP
  server; the sandbox team's are removed by a restart"), §3 (the route, the two new 409 codes, the
  `added` field), §9 (storage, the sandbox), §14 (the second page), §22 (delete, versions).
- ADR-0020 "The registry is written by the API, never by a tool"; ADR-0009 gets a line that points
  to it (its "no write tool" holds).
- `GLOSSARY.md` (shipped / added architecture), `README.md` (the route, the page, the demo-mode
  limit: anyone who reaches the page can add up to 10 architectures to the sandbox team and replace
  added ones), `architectures/README.md` (one paragraph: where added ones live), `CLAUDE.md`
  (structure: `architecture.html`, `var/api/architectures/`, ADR-0020), `.env.example` only if a
  variable is added (none is planned), `docs/hw4-implementation-steps.md` (row 40.13 and its log).

## 6. Checks the plan must hold

1. Without `ADDED_REGISTRY` the MCP server's three tools answer byte for byte as before (the HW 3
   tests pass unchanged; one new test says so).
2. Two teams over the real MCP server: team A's added architecture is not listed for B, and B's
   read of its id is the same "not found" as an unknown id.
3. A `PUT` to a shipped id, a `PUT` over the limit, a body with `team` / `id` / `updated`, a bad
   setting type, a text with an instruction: the refusals of §5.2. The 400 and the 409 name the
   field or the id and never repeat a text of the body; the 422 is FastAPI's own.
   A body with an e-mail address and an access key id in its texts is stored, returned and read
   back by the MCP server with masks only.
4. A path that leaves the folder cannot be built: the id pattern, `resolve_path`, a team folder
   that is a link.
5. After a replace: the cache key of the team differs; a pending approval of the old version is
   409 `stale_approval`.
6. A restart in demo mode: the sandbox team's added folder is `.prev`, the list shows the shipped
   ones only; another team's added folder is untouched.
7. Both pages pass every static test of `tests/test_api_page.py` (sinks, no other origin, only
   service routes, no key).
8. The browser check: the demo of §2 end to end, markup in a field shown as text, 375 px, the
   dark scheme.

## 7. Left to the builder

The names of functions and tests; the exact messages; whether the two-root logic lives in
`registry.py` functions or in the server's tools; the lock or no-`await` section of the write; the
HTML and CSS of the form within the sketch; how the main page reads `?architecture=`; the order of
the plan's tasks.
