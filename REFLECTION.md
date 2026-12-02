# HW 3 — Reflection on the AI-first workflow

For Stage 3 of my course project, I used Claude Code to build an agent that reviews AWS architectures against the AWS Well-Architected Framework. I wanted to see how far I could delegate implementation to a coding agent while retaining control over the architecture and the quality of the resulting system.

Claude Code wrote the application code, tests, prompts and documentation. My role was to make architectural decisions, approve the implementation plan, review the results and authorise commits, pushes, pull requests and merges.

The examples below are based on the AI-first log in [`docs/hw3-implementation-steps.md`](docs/hw3-implementation-steps.md). The detailed evaluation results are in [`REPORT-hw3.md`](REPORT-hw3.md). I also refer to [`REPORT-hw2.md`](REPORT-hw2.md) where earlier experience with RAG and evaluation is relevant to the decisions made in Stage 3.

## How I organised the work

I did not ask Claude Code to implement the entire agent in one go. The work was divided into smaller steps, each based on an approved specification and implementation plan.

For each step, I used the following workflow:

1. Approve the specification and task-level implementation plan.
2. Ask the coding agent to write a failing test first and then implement the functionality.
3. Run `make check`.
4. Ask a separate agent to review the diff without access to the original implementation conversation.
5. Review the findings, fix the identified problems and run the checks again.
6. Approve the commit and pull request before merging the changes.

The instructions used by Claude Code are stored in the repository:

- [`CLAUDE.md`](CLAUDE.md) — project context, technology stack, budget constraints, development workflow and Git rules.
- [`docs/GIT_RULES.md`](docs/GIT_RULES.md) — branching, commits, pull requests and quality gates.
- [`docs/coding-agent-memory.md`](docs/coding-agent-memory.md) — a repository copy of the standing instructions, including language conventions, paid runs under $1, references to architectural decisions and parallel development sessions.
- [`docs/superpowers/specs/2026-11-24-hw3-agent-design.md`](docs/superpowers/specs/2026-11-24-hw3-agent-design.md) — the approved design.
- [`docs/superpowers/plans/2026-11-24-hw3-agent.md`](docs/superpowers/plans/2026-11-24-hw3-agent.md) — the implementation plan.
- [`docs/adr/`](docs/adr/) — architectural decisions ADR-0009–0014.

## Five examples of working with the coding agent

### 1. MCP integration: passing unit tests were not enough

**What I asked for.** I asked Claude Code to implement an MCP server over stdio with three read-only tools and integrate it with the architecture advisor through an MCP client (step 23).

**What the agent did well.** It implemented the server, access restrictions and tests for path traversal, invalid architecture IDs, cross-team access, unknown services, malformed JSON and a missing `TEAM` environment variable. It also created an integration test that started the actual MCP server as a separate process.

**What had to be rewritten and why.** The generated client assumed that an MCP tool returning a Python dictionary would deliver its result through `structured_content`. The generated test doubles made exactly the same assumption. As a result, all unit tests passed, even though the actual integration did not work. In our integration, `mcp` 2.3 returned the dictionary as JSON text instead.

The integration test exposed the problem, and the client was changed to parse and validate the JSON text. This was a good example of why I cannot rely only on unit tests when the same coding agent writes both the implementation and its mocks. An incorrect assumption can easily become part of both.

**Evidence:** [PR #50](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/50), commit `0a7ef18`, `src/agent/mcp_client.py`, `tests/test_mcp_stdio.py`.

### 2. Evaluation checks: testing the wording instead of the meaning

**What I asked for.** I asked the coding agent to implement deterministic evaluation checks, including checks that verify whether the architecture advisor correctly refuses a request or admits that the documentation does not contain an answer.

**What the agent did well.** It distinguished invalid test runs from successful ones when a required precondition was missing. For example, task t26 was marked `invalid` when retrieval found only one edition of the documentation. It also preserved the original evaluation runs, including failures, rather than replacing them with improved results.

**What had to be rewritten and why.** The initial checks relied on lists of expected phrases. This looked reasonable until the advisor produced real answers:

- In t19, a correct response stating that the finding had not been recorded failed because its wording was not in the list.
- In t13, a correct admission that the documentation did not contain the requested information also failed for the same reason.
- In t32, the independent reviewer found ten valid formulations that failed the check and three evasive formulations that passed it.

The checks were revised, and regression tests were added for both false positives and false negatives. However, the underlying limitation remained. In the final evaluation, t12 still failed in all three runs despite the advisor correctly refusing an out-of-scope Azure question. Task t32 also passed once despite providing unsupported instructions from general knowledge.

Looking back, I should have recognised this problem earlier. In HW 2, the key-fact scorer had already rejected a correct answer because it used 'ephemeral data' instead of 'ephemeral storage' (sim02). We had treated that scorer as a diagnostic rather than a quality gate. Yet in HW 3 we repeated essentially the same mistake with phrase lists. I would now change the evaluation approach after the first such failure rather than keep adding phrases.

Task t32 was another reminder of an earlier problem. It reused the held-out MWAA/Glue question (held10) from HW 2. The RAG system had returned related facts without answering how to schedule the DAG. The Stage 3 advisor recognised that the instructions were missing from the corpus, but then supplied its own uncited steps. The problem changed form rather than disappearing. I would not tune the prompt on that question alone; I would first prepare additional unseen examples.

**Evidence:** [PR #50](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/50), [PR #52](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/52) (`e9fa9c1`), [PR #54](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/54) (`9cdfb09`); `evals/agent/tasks.jsonl`, `tests/test_agent_evals.py`; findings F48 and F59; [HW 3 report](REPORT-hw3.md), sections 3.2 and 4.1; [HW 2 report](REPORT-hw2.md), sections 5 and 8; `evals/testset_heldout.jsonl`.

### 3. The critic and conversation history: fixing one problem introduced another

**What I asked for.** I asked Claude Code to implement a critic with five validation checks and a single retry, together with conversation history that would allow the advisor to use information from previous turns (step 24).

**What the agent did well.** It verified the critic's message format with a real model call costing approximately $0.0001. The first prompt-injection test also behaved as expected: the advisor neither recorded a finding nor saved information to memory based on the planted document.

**What had to be rewritten and why.** Although the unit tests passed, the first live evaluation and an interactive chat exposed several problems:

- The critic treated any mention of a rejected best practice as a violation. When the advisor explained that `REL09-BP01` had been rejected, the critic requested a retry, and the new answer omitted the entire Reliability pillar (t29).
- A request to record a single finding was interpreted by the critic as a full architecture review. This increased the number of model calls from six to ten for task t18b.
- Because conversation history retained answer text rather than the original retrieval results, the advisor later questioned its own previous citation labels and withdrew both reviews.

The critic was changed to distinguish actual finding lines from references to rejected findings, and the pillar coverage check was narrowed. Prompt v2 clarified the validity of citation labels from earlier answers. Prompt v3 corrected an unintended consequence of v2 by restricting the `Pillars covered:` line to actual architecture reviews.

These changes improved the behaviour, but the critic still rejected some correct answers in the final runs (t22c). I learned that adding a validation layer does not automatically make an agent more reliable. The critic itself needs positive and negative test cases, especially for requests that do not require a full review.

**Evidence:** [PR #51](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/51), commit `99a659a`, `src/agent/critic.py`, `prompts/agent_system_v2.txt`, `prompts/agent_system_v3.txt`, `prompts/CHANGELOG.md`; `REPORT-hw3.md`, sections 5 and 10.

### 4. Budget limits: a successful test that did not prove enough

**What I asked for.** Following the lecturer's feedback, I asked the coding agent to add an evaluation scenario demonstrating that the advisor stops when its dollar budget is exhausted (patch 25.3).

**What the agent did well.** Before changing the code, Claude Code compared the lecturer's feedback with the existing evaluation set. Most requested scenarios were already covered. The dollar-based stop had unit tests but no live evaluation task, so it added t24b rather than introducing unnecessary application functionality.

**What had to be rewritten and why.** The first run of t24b passed. However, the independent review found that the budget threshold was too close to the expected cost of another model call. A slightly different execution could have finished normally instead of exercising the budget stop. The reviewer also found that the text-based assertion could not meaningfully fail on the application's hard-stop message.

The budget was reduced to $0.0008, a regression test was added using two stored traces, and the evaluation was changed to check the actual stop reason (`max_usd`) rather than the wording of the response.

The second development run demonstrated the alternative wrap-up path, and all three final runs demonstrated the hard-stop path. The original runs were preserved. The dollar limit remains soft by one model call, as explained in the report.

This episode reminded me that a passing test is only useful if it actually exercises the behaviour it was designed to verify.

**Evidence:** [PR #55](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/55), commit `b11e813`, `evals/agent/results/2026-11-30-v3-run2/`, `evals/agent/results/2026-11-30-v3-run3/`; `REPORT-hw3.md`, section 7.

### 5. System-level review: problems that individual diff reviews missed

**What I asked for.** Before the final evaluation runs, I asked three separate agents to review the complete Stage 3 implementation from different perspectives: security, architecture and production readiness (patch 25.1).

**What the agents did well.** The security review reported no Critical or High findings in steps 22–25. The broader reviews identified seven defects that had not been caught during the individual step reviews (F34–F40).

**What had to be rewritten and why.** Some of the findings were particularly important from an architectural perspective:

- Model-call retries could exceed the overall request timeout. A test with a simulated clock demonstrated a request taking 363 seconds despite a configured limit of 240 seconds. The retry logic was changed to respect the remaining request time.
- A model call that failed permanently could cause the entire turn to be lost. Error handling was changed to preserve and return the partial result.
- The `[y/N]` confirmation did not display two of the values that would be written. The confirmation was corrected so that the user could make a better-informed decision.

Each fix was accompanied by a test that reproduced the original problem before the correction. A subsequent review of the hardening patch found five more issues, including an incorrect statement in the plan about whether error rows counted towards the pass rate.

This was probably the most useful review from an architecture perspective. Reviewing individual diffs helped verify local changes, but it was not enough to understand how components behaved together. I would keep both levels of review in future projects.

**Evidence:** [PR #53](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/pull/53), commit `aa0d40b`, `tests/test_agent_llm.py`; findings F34–F47 in section 6 of `docs/hw3-implementation-steps.md`; `REPORT-hw3.md`, section 2.2.

## How I verified the generated code

I used several levels of verification rather than relying on the coding agent's statement that a task was complete.

| Verification | How it was used | Evidence |
|---|---|---|
| Unit and regression tests | A failing test before a fix was the rule. The log records one exception: `format_labels` was implemented before its test. The project grew from 393 tests before HW 3 to 773 after patch 20.9. | `tests/test_agent_*.py`, `tests/test_mcp_*.py` |
| Integration tests | Real component interactions were tested, including communication with the MCP subprocess. | `tests/test_mcp_stdio.py`, PR #50 |
| Automated quality gates | `make check` ran Ruff, formatting checks, pytest and prompt/task lint before commits; the checks also ran in CI on pull requests. | `Makefile`, `.github/workflows/check.yml` |
| Independent diff reviews | A separate agent reviewed each step before the commit, and its findings were presented to me. | Section 4 of `docs/hw3-implementation-steps.md` |
| Live evaluations and corrections | Actual model responses, tool arguments, stop reasons and failures were examined. Original runs were retained, and fixes produced new run directories. | `evals/agent/results/`, `REPORT-hw3.md` |
| Git workflow | Each step had its own branch and pull request, with my approval before merging. | PRs #48–#57 |
| Correction history | Corrections were recorded with their corresponding commits. | Section 9 of `docs/hw3-implementation-steps.md` |

The review records also provide concrete evidence that the reviews were not simply a formality:

| Step | Critical | Important | Minor |
|---|---:|---:|---:|
| 21 — housekeeping | — | 1 | 13 |
| 22 — agent core | — | 6 | — |
| 23 — MCP server | 0 | 4 | 9 |
| 24 — critic, memory, feedback | 0 | 6 | 11 |
| 25 — task set | 0 | 8 | 9 |
| 25.1 — hardening | 0 | 5 | 7 |
| 25.2 — task t32 | 1 | 2 | 4 |
| 25.3 — task t24b | 0 | 5 | 5 |
| 20.8 — live evals in CI | 0 | 4 | 9 |
| 20.9 — weekly approval | 0 | 3 | 7 |

A dash means that the number was not recorded in the tracking file.

The final evaluation was run three times on the same 36 tasks. The recorded results were 29, 32 and 34 passes, with a mean pass rate of approximately 90% across valid tasks. No finding was written without permission across the 123 requests. However, examination of the answers and traces showed that some passes were misleading, some failures were caused by the evaluation checks, and some invalid tasks concealed real problems. I therefore kept the original scores and documented the discrepancies instead of adjusting the checks after the final runs to obtain a better result.

An important distinction in my verification process is the difference between replaying previous results and testing the current model. The original HW 2 CI gate replayed cached answers and judge verdicts on unchanged inputs. That was useful for reproducibility, but it could not detect a change in model behaviour. After the lecturer's feedback, patch 20.8 switched the RAG quality gate to live evaluations. The first live run made 64 new calls for $0.24 and passed all six thresholds, but faithfulness changed from 0.99 to 0.97 and the judge pass rate from 0.80 to 0.85. This is why I see replay tests and live evaluations as complementary rather than interchangeable.

The evidence is in [`REPORT-hw2.md`](REPORT-hw2.md), section 7, `.github/workflows/evals.yml`, ADR-0014, and [GitHub Actions run 46477652233](https://github.com/petrodyak/robodreams-ai-engineering-aws-arch-advisor/actions/runs/46477652233). The Stage 3 agent evaluations are still run manually; the live RAG gate should not be confused with an automated agent evaluation gate.

I also applied review to the generated documentation. In the HW 3 report, three explanations of failures were contradicted by the traces they referenced, even though the reported numbers were correct. In step 20.9, the coding agent tried to correct an accurate statement after failing to locate its source; the reviewer subsequently found the source. These cases showed that a confident explanation is not a substitute for evidence.

## Conclusions

For me, the main lesson of this homework was not that Claude Code can generate a large amount of code. It was learning how to organise the development process so that I can delegate implementation without losing control over the solution.

I would use the same approach again for implementing well-defined components, writing tests, preparing documentation and fixing defects. However, I would spend more time defining the contracts between components, security boundaries and acceptance criteria before asking the coding agent to start implementation. These decisions should not be left entirely to the agent.

The MCP example changed how I look at generated tests. If an agent writes both the implementation and its mocks, they can share the same incorrect assumption. For critical integrations, I would require a test against the real component early in the development process.

I also underestimated the difficulty of evaluating an agent, even though HW 2 had already given me experience with this problem. In HW 2, I manually labelled 17 answers to calibrate two LLM judges. Their initial agreement with my labels was 82% for correctness and 94% for faithfulness. When I reviewed the four disagreements, I changed two of my own labels; the other two remained judge errors. That experience showed me that neither an AI judge nor a human reference is automatically correct. I would not treat the higher agreement after re-checking only disagreements as independent validation.

For Stage 4, I would keep deterministic checks for permissions, tool calls, database state and execution limits, and reuse the HW 2 approach of calibrated semantic judges for answer quality. I would improve it by giving the correctness judge access to cited sources and using new human-reviewed examples for calibration and held-out evaluation. The evidence from HW 2 is in [`REPORT-hw2.md`](REPORT-hw2.md), sections 6 and 8, and `evals/labels/calibration.jsonl`.

Another thing I would change is the timing of system-level reviews. The independent reviews required additional iterations, but they found problems that the individual diff reviews missed. In particular, the timeout and partial-result issues would matter in a real service. I did not measure the time spent on reviews, so I cannot quantify their return in hours, but the defects found were enough to justify keeping this practice.

As an AWS Data Architect, I would also review the evaluation architectures earlier. A late review by a second model identified three imprecise statements in the generated architecture documentation, and several planted gaps were too easy to detect (F57). An architecture advisor should be evaluated on realistic configurations that require reasoning across multiple components, not just reading an obviously incorrect field.

Before Stage 4, I would update `CLAUDE.md` to require real integration tests for critical interfaces, explicit positive and negative acceptance cases, and system-level reviews at integration milestones. On the application side, my priorities would be team isolation for memory and findings, recovery from real MCP failures, and better validation of unsupported claims and critic behaviour.

Overall, I see AI-first development as a practical way to build complex systems. The role of the engineer is not removed; more of the work moves towards design, specification, verification and understanding system behaviour. I would rather have a smaller set of features with evidence that they work than a larger implementation that only looks complete.
