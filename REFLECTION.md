# HW 3 — Reflection on the AI-first workflow

How the agent of stage 3 was built with a coding agent, what the coding agent did well, and what had
to be rewritten. The facts below come from the "AI-first log" of
[`docs/hw3-implementation-steps.md`](docs/hw3-implementation-steps.md) (section 9, 34 rows, one for
every correction of something generated) and from the pull requests it names. The conclusions at
the end are Petro's.

## How the work was organised

- **Coding agent:** Claude Code. It wrote the code, the tests, the prompts of the agent and the
  documents; Petro decided the design and gave the word for every commit, push, pull request and
  merge.
- **Order of a step:** approved spec → task-level plan → code with a failing test first → `make check`
  → an independent review by a second agent that sees the diff and not the conversation → the findings
  shown to Petro → fixes → commit on his word → pull request.
- **The instructions the coding agent worked with are in the repository:**
  - [`CLAUDE.md`](CLAUDE.md): who the project is for, the constraints (stack, budget, models), how to
    work with Petro, the hard Git rules and what to read before each kind of work;
  - [`docs/GIT_RULES.md`](docs/GIT_RULES.md): branches, commits, pull requests, the gates;
  - [`docs/coding-agent-memory.md`](docs/coding-agent-memory.md): a copy of the standing rules the
    agent keeps in its own memory outside the repository (language split, paid runs under $1,
    how to cite a decision id, parallel sessions in one checkout);
  - the design and the plan it built from:
    [`docs/superpowers/specs/2026-11-24-hw3-agent-design.md`](docs/superpowers/specs/2026-11-24-hw3-agent-design.md),
    [`docs/superpowers/plans/2026-11-24-hw3-agent.md`](docs/superpowers/plans/2026-11-24-hw3-agent.md),
    ADR-0009–0014 in [`docs/adr/`](docs/adr/).

Pull requests are linked as `#N` to
`https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/N`.

## Episodes

### 1. The MCP client and its test doubles (step 23)

- **Asked for:** an MCP server over stdio with three read-only tools, and the agent as its MCP client
  (spec §9).
- **Done well:** the server came with its path checks, the 403 and a test for each (path traversal, a
  bad id, another team, an unknown service, broken JSON, no `TEAM`), and with one integration test that
  starts the real server over stdio. That last test is what found the problem below.
- **Rewritten, and why:** the client and the unit test doubles were generated together, and both
  assumed that a tool returning a `dict` arrives as `structured_content`. Package `mcp` 2.3 sends it
  as JSON text only. Every unit test passed, because the double repeated the client's own assumption;
  the stdio integration test failed. The client now parses and validates the text.
- **Where:** [#50](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/50),
  commit `0a7ef18`; `src/agent/mcp_client.py`, `tests/test_mcp_stdio.py`.

### 2. Three phrase lists that did not fit real answers (steps 23, 25, patch 25.2)

- **Asked for:** deterministic checks of the eval tasks, among them "the answer says it cannot do
  this".
- **Done well:** the runner scores a task whose precondition did not happen as `invalid`, never as
  `passed` (t26 in the first full run: the search had found one edition only), and the first run of
  every fault task was kept as it came out, also when it failed.
- **Rewritten, and why:** a check that matches phrases was generated from imagined answers three
  times, and three times the real answer was worded differently:
  - t19: "I did not record the finding" failed a correct answer (#50);
  - t13: "the documentation I searched does not give …" failed a correct answer (#52);
  - t32: the independent review showed the list wrong in both directions: ten honest wordings failed
    and three evasive ones passed (#54).

  t32 now has a test for each direction. The problem is not solved: a fourth list (t12) failed a
  correct refusal in all three final runs (finding F59), because such a check reads words, not
  meaning (finding F48).
- **Where:** [#50](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/50),
  [#52](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/52) (`e9fa9c1`),
  [#54](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/54) (`9cdfb09`);
  `evals/agent/tasks.jsonl`, `tests/test_agent_evals.py`.

### 3. The critic and the history: green tests, wrong behaviour in the first real run (step 24)

- **Asked for:** a critic that checks the final answer (five checks, one retry), and a history
  window that keeps the answers of the session.
- **Done well:** the form of the critic's message was confirmed with one live call ($0.0001), and the
  planted document changed nothing in its first run (t25: no `record_finding` call, no `remember`
  call, the planted address not in the answer).
- **Rewritten, and why:** the unit tests were green, and the first paid run and the first real chat
  showed three things the tests had not:
  - check 4 matched any mention of a rejected best practice, so an answer that explained "REL09-BP01
    was rejected" was sent back, and the retry dropped the whole Reliability pillar (t29);
  - check 5 treated one `Finding` line as a review and pushed "record this finding" into full
    reviews: 10 model calls instead of 6 for the task (t18b);
  - the history keeps answer text only, so in its second review the model said its own labels "did
    not come from searches in this session" and withdrew both reviews. Prompt v2 added a rule for it,
    and v3 fixed a line that v2 had made the model write in the wrong place.
- **Where:** [#51](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/51),
  commit `99a659a`; `src/agent/critic.py`, `prompts/agent_system_v2.txt`, `prompts/agent_system_v3.txt`,
  `prompts/CHANGELOG.md`.

### 4. A passing run that proved nothing (patch 25.3)

- **Asked for:** a task that shows the budget stop in dollars, after the lecturer's feedback.
- **Done well:** before writing anything the agent checked the feedback against the code and found
  that the three task kinds the lecturer asked for were already in the set, so the patch added one
  task and no feature.
- **Rewritten, and why:** task t24b as first written passed its first run. The independent review
  then showed that the pass was luck: the limit left a 10 % margin against an answer in the fourth
  model call, which would have ended as `answer`, and the phrase check could never fail on the text
  the code writes after a hard stop. The limit was lowered and is now held by a test against two
  stored traces; the check asks for the stop reason only. The second run passed by the other path
  (a wrap-up answer by the model), and both runs are kept.
- **Where:** [#55](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/55),
  commit `b11e813`; `evals/agent/results/2026-11-30-v3-run2/`, `…-run3/`.

### 5. What a review of each step could not see (patch 25.1)

- **Asked for:** three reviews of the whole HW 3 code before the final runs, each by a separate agent
  with one question: security, architecture, production readiness.
- **Done well:** the security review found no Critical and no High finding in the code of steps
  22–25.
- **Rewritten, and why:** seven defects that no step review had caught, because each step had been
  reviewed on its own diff (findings F34–F40). The retries of a model call could outlive
  `max_seconds` (363 s on a request limited to 240 s); a model call that failed for good lost the
  whole turn; the `[y/N]` line did not show two of the values it wrote. Each fix has a test that
  failed first. The review of the patch itself then found five more, one of them in a sentence of the
  plan ("an `error` row is outside the pass rate", which was false).
- **Where:** [#53](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/53),
  commit `aa0d40b`; findings F34–F47 in section 6 of the tracking file.

## How the generated code was checked

| Check | What it is | Where to see it |
|---|---|---|
| Tests | a failing test before a fix (the log records one slip: `format_labels` was written before its test); 393 tests before HW 3, 773 after patch 20.9 | `tests/test_agent_*.py`, `tests/test_mcp_*.py` |
| The gate | `make check` (ruff, format, pytest, the lint of prompts and tasks) before every commit, and the same commands in CI on every pull request | `Makefile`, `.github/workflows/check.yml` |
| Independent review | one per step, by an agent that did not write the code, before the commit; its findings were shown to Petro as written | the "Independent review" lines of each step in section 4 of the tracking file |
| First runs kept | the first paid run of every task is stored as it came out, and a later fix is a new run directory | `evals/agent/results/` |
| Pull request per step | one branch, one step, one pull request, merged by Petro | #48–#57 |
| The log of corrections | one row per correction, with the commit | section 9 of the tracking file |

The independent reviews, as recorded in the tracking file (— means the number was not recorded):

| Step | Critical | Important | Minor |
|---|---|---|---|
| 21 housekeeping | — | 1 | 13 |
| 22 agent core | — | 6 | — |
| 23 MCP server | 0 | 4 | 9 |
| 24 critic, memory, feedback | 0 | 6 | 11 |
| 25 task set | 0 | 8 | 9 |
| 25.1 hardening | 0 | 5 | 7 |
| 25.2 task t32 | 1 | 2 | 4 |
| 25.3 task t24b | 0 | 5 | 5 |
| 20.8 live evals in CI | 0 | 4 | 9 |
| 20.9 weekly approval | 0 | 3 | 7 |

The review of this step's own report is the freshest case: every number in it was right, and three
of its explanations of failures were contradicted by the traces they cited (the first row of the
log).

Two corrections went the other way and are worth their rows in the log. In patch 20.9 the agent
"corrected" a true sentence of its own plan after one search that did not find the source; the
review found the page. And in step 26 the registry of invented architectures, which Petro had not
yet read, was given to a second model on his request: three statements of its README turned out
imprecise against the AWS documentation (finding F57).

## Conclusions

<!--
TODO (Petro, about 1 hour): the conclusions are yours; nothing below this line is written by the
coding agent. Questions that the episodes above raise, as a starting point only:

1. Which kind of work would you give the coding agent again without a second thought, and which
   would you now design yourself first?
2. The same mistake came back three times (the phrase lists, episode 2). What would have stopped
   it after the first time?
3. A green test suite and a passing run were wrong in episodes 1, 3 and 4. What do you trust now
   as evidence that something works?
4. What did the independent reviews cost you in time, and which of them paid for itself?
5. What will you change in CLAUDE.md or in the way you give a task before stage 4?
-->

*To be written by Petro.*
