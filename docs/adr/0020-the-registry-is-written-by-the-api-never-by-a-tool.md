---
status: accepted
date: 2026-12-09
---

# The registry is written by the API, never by a tool

Until patch 40.13 the architecture registry was read-only: files in Git under
`architectures/<team>/`, read by the team's MCP server (ADR-0009), each one written and read by a
person before it shipped. For the pitch of 10.12 Petro wants to enter an architecture himself and
have the product review it (09.12: "хочу мати можливість додавати або редагувати свою архітектуру
на ревью"). Something now has to write the registry, and a model reads what it writes. Petro chose
where an added architecture lives and who writes it (spec D49, 09.12; the design is
`docs/superpowers/specs/2026-12-09-hw4-edit-architecture-design.md`).

## Decision

- **A second root.** An added architecture is a file in `<var_dir>/architectures/<team>/`, on the
  service's volume, never in Git. The team's MCP server reads the shipped folder and then this one
  when the API starts it with `ADDED_REGISTRY`; a shipped id hides an added file of the same id.
  The HW 3 CLI, `make mcp-inspect` and the eval runners do not set the variable and see the shipped
  registry alone.
- **The API writes; no tool does.** `PUT /v1/architectures/{id}` builds the path with the registry
  module's own `team_dir` / `resolve_path` and the document as its `Architecture`, then writes a
  temporary file and renames it. The MCP server keeps its three read-only tools; the model is given
  no tool that writes the registry. Every read after a write (the list, `View`, a review, an
  approval's hash check) goes through the MCP server, as before.
- **Text a model reads, unreviewed.** A shipped file was read by a person; an added one was not. So
  every text of the body is checked for an instruction to the model, as typed and as stored, alone
  and read with the rest of the document (400 `blocked_by_guardrail`, naming the field), and stored with personal data masked
  (`redact_for_memory`, ADR-0019 as amended by patch 40.3: "text stored for the model's later
  requests … carries masks with no number").
- **Bounded.** The team comes from the key, the id from the path, `updated` from the server's clock.
  A shipped id is never overwritten (409 `shipped_architecture`); a team holds at most
  `max_added_architectures` added ones (409 `architecture_limit`); a client that asks for a new one
  (`If-None-Match: *`) never replaces an added one (409 `architecture_exists`). Numbers are finite
  and bounded, so every stored file is JSON. The demo key's team is a sandbox
  (D47): its added folder is renamed to `<team>.prev` at every start.

## Considered options

- **An MCP write tool kept out of the model's list by the client's allow-list.** One protocol for
  every access, but ADR-0009 says the server has "no write tool"; the same server plugs into Claude
  Code or Claude Desktop, where a model is given every tool; a model must not be able to change the
  architecture it reviews (ADR-0010); and a tool result is text for a model, where a form needs the
  field a refusal names.
- **The write through the approval queue (ADR-0016).** The queue confirms an action a model started.
  Here a person starts it with their own form; a second confirmation adds nothing.
- **Writing into `architectures/<team>/`.** No change to the server, but demo files land in the Git
  working tree, the HW 3 evals read the same folder (a third `data-platform` architecture changes
  t14), and in the container a visitor's file could not be told from a shipped one.
- **No storage: the document in the body of `POST /v1/reviews`.** No write at all, but the approvals
  check an architecture's hash through the registry, so a finding of such a review could never be
  approved, and the agent loop would change.

## Consequences

- The access rule still lives in one module (`src/mcp_server/registry.py`); the API imports it
  rather than repeating it. The registry has a second writer, so a change to that module's checks
  is a change to both.
- A change of an added architecture changes its hash: a pending approval of the old version answers
  409 `stale_approval`, and the cache key of the team moves (`team_files_hash` reads both roots).
- With demo mode on, anyone who reaches the page can add up to ten architectures to the sandbox team
  and replace them; a restart moves them away. A deployment for real teams turns demo mode off.
- The masks have the limits the README names (F117: a value such as `ami-0671234567` reads as a
  phone and is stored as `<PHONE>`).
