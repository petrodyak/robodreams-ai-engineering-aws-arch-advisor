---
status: accepted
date: 2026-12-05
---

# The service keeps one database per team

ADR-0012 put all agent state into one SQLite database, `var/agent.db`, for a single-user CLI. Of
its tables only `sessions` has a team column: facts, feedback rules, rejections and findings of every
team would sit together (F41: "memory and findings not scoped by team"). The service is called by keys of several
teams, and one team's memory or findings must not reach another team's prompt. This record amends
ADR-0012 for the service (spec D33, 05.12); the CLI is unchanged.

## Decision

- An API key belongs to exactly one team. The key's team selects everything a request may touch.
- Each team has its own files under `var/api/`: `<team>.db`, the HW 3 store with its tables and
  schema version unchanged, and `<team>.approvals.db` (ADR-0016). The service opens one store per
  team and keeps it for the life of the process.
- Each team has its own MCP server process, started with `TEAM=<team>` as in HW 3, so the server's
  own check (another team's architecture is refused) stays the second barrier.
- A team's memory is not written over the API. It comes from a seed file in Git
  (`data/api/memory/<team>.json`), applied when the store is opened (spec D46).
- With demo mode on, the demo key's team is the sandbox team: its two files are rebuilt from the
  seed at every start, and the replaced files are kept once as `.prev` (spec D47).

## Considered options

- **A `team` column in every table** — the usual multi-tenant design, but it changes the HW 3
  schema, needs a migration of `var/agent.db`, and makes isolation depend on every query carrying
  the right `WHERE`: one forgotten filter is a leak.
- **PostgreSQL with row-level security** — the right answer at scale and the stage-4 target ADR-0012
  named; a database server and a migration inside a five-day case, for two teams.

## Consequences

- Isolation is a property of which file is open, not of a filter: a request of one team has no
  handle on another team's data.
- No query spans teams. A report over all findings would have to open every file; nothing in the
  service needs one.
- One process per team and one file per team are fine for a handful of teams and would not be for
  hundreds; moving to one PostgreSQL database then means adding the team column this record avoids.
- The CLI's `var/agent.db` and the service's files are separate worlds: a finding recorded in the
  CLI is not seen by the service.
