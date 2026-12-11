---
status: accepted
date: 2026-12-05
---

# The agent is asynchronous end to end

Stage 4 puts the HW 3 agent behind an HTTP service that several clients call at once. The HW 4 brief
grades an asynchronous model client created once for the application, and lists a synchronous call
inside `async def` among the mistakes that cost points. The HW 3 agent is synchronous throughout: the
loop, the model client (`anthropic.Anthropic`), the tool calls, and an MCP client that hides its own
event loop in a background thread. Petro decided on the full rewrite (spec D27, 05.12).

## Decision

- The loop (`run_turn`), `AgentSession.ask`, the model client, the retry helpers, the fault wrappers
  and the MCP client are coroutines. The model client is `anthropic.AsyncAnthropic`, created once and
  passed in. The eval runner calls the same coroutines through `asyncio.run`; the CLI keeps its chat
  loop synchronous and runs each question on one `asyncio.Runner` it owns for the session.
- The model client always streams and reports text pieces through the loop's event callback; a
  caller that passes no callback gets the same `Turn` as before.
- A local read-only tool (the search: embedding and rerank are CPU work) stays an ordinary function
  and runs in a daemon thread under the per-tool timeout, as in HW 3 (a thread of the default
  executor is not a daemon, so a hung search would hold the exit of the process). A tool that writes, the `finish` half of every
  tool, and every SQLite call run on the event-loop thread: the HW 3 store has one connection bound
  to the thread that opened it, and its calls are local and take milliseconds.
- The MCP session is opened and closed by one task the client owns, on the application's event loop;
  the background thread and its private loop are removed.
- Nothing under `src/rag/` or `src/extract/` is edited: the retry helper the agent imported from
  `src/extract/` gets an asynchronous counterpart inside `src/agent/` that shares its constants.
- The rewrite is accepted by a gate (spec D39): every HW 3 test passes in its asynchronous form with
  no assertion changed but one, and the HW 3 task set keeps a mean pass rate of at least 0.85 over three
  runs with no action without permission.

## Considered options

- **Hybrid: an asynchronous API, the synchronous agent in a thread per request** — a day less work
  and no risk to the agent's behaviour. But the model call would stay a blocking call in a thread,
  token streaming would need a queue between the thread and the event loop, a cancelled request
  could not stop its model call, and the brief's criterion would be met in form only.
- **Rewrite the loop on an agent framework** — against the HW 3 decision to keep a manual loop
  (D18), and a change of behaviour the task set would have to re-prove from zero.

## Consequences

- One code path serves the CLI, the evals and the service; a cancelled HTTP request cancels its model
  call, so a client that leaves stops paying.
- Every HW 3 test of the agent changes its form (`async def`, `await`); their assertions do not.
  The one exception is deliberate: the test that refused a 503 on the model call changes, because
  the service needs that fault to show a provider outage (spec §12).
- With a stream the HTTP read timeout starts again at every piece, so each attempt of a model call
  is bounded by its own timer in the client, not by the SDK's timeout alone.
- The event loop must never be blocked by local work: anything slow and local goes through a thread,
  and the benchmark measures concurrent requests to show it.
- The CLI still blocks its loop while it waits for `[y/N]`; it has one user, so nothing else waits.
- The `fixed_rag` ablation still runs its search on the event loop without the tool timeout (F73);
  only the ablation does, and the service never runs it.
- The gate was met on 05.12 (step 30): 862 tests green, and three runs of the HW 3 task set at a
  mean pass rate of 0.909 (0.946, 0.861, 0.919) with no action without permission. The tasks that
  failed (t12, t32 and a few single misses) had failed in the HW 3 gate runs as well.
