---
status: accepted
date: 2026-11-30
---

# CI asks the model: live evals when the RAG changes, every week and on demand

ADR-0008 made CI replay answers and judge verdicts from `evals/cache/`, so that a run on unchanged
inputs costs nothing. The HW 2 lecturer's feedback (30.11) names what that replay cannot do: on
unchanged inputs it asks nobody, so it checks the scoring code against stored answers and stays green
when the model behind the same id gets worse (F49). The replay on pull request #55 (30.11) made 0
new calls for 24 items. This ADR supersedes ADR-0008 for what CI runs; the cache itself stays.

The HW 2 brief asks for evals "on every push or pull request". After this decision the evals run on
the pull requests that change what they measure, not on all of them; `make check` runs on every one.
That is a departure from the brief's wording, taken on the lecturer's remark.

## Decision

- **`make eval-live`** is the gate CI runs: the retrieval eval, then every answer and every judge
  verdict asked anew, scored against `config/eval_thresholds.yaml`. It reads no answer and no verdict
  from a cache, of Git or of an earlier live run, and writes a new directory per run
  (`evals/results/live/<date>-run<N>/`). The embedding cache (`.cache/`) is still read: it holds
  vectors that code computes, not what a model said.
- **When it runs** (`.github/workflows/evals.yml`): on a pull request that changes what the gate
  measures (the RAG code and the HW 1 transport it imports from `src/extract/`, the RAG and judge
  prompts, `config/rag.yaml`, the thresholds, the eval code,
  the testset, the chunks, `uv.lock`, the workflow itself), every Monday on `main`, and on demand.
  *(Amended 30.11, patch 20.9)* The Monday run is the only one that nobody started, so it waits for
  Petro's approval before anything is paid: job `approve` is bound to the `weekly-evals` environment,
  whose required reviewer he is. A run that is rejected, or never approved, calls no model. A pull
  request and a manual start are not gated.
  The weekly run is there because the model can change under the same id with no change in this
  repository.
- **Every other change pays nothing.** `.github/workflows/check.yml` runs `make check` on every pull
  request and on `main`, with no model call and no key.
- **Cost guard:** a live run stops before call 81. One run is 64 calls on the 24 items (24 answers,
  20 correctness verdicts, 20 faithfulness verdicts), 68 at most. The guard counts calls, not HTTP
  attempts (a call is retried up to 3 times) and not dollars.
- **No key, no run.** `eval-live` refuses to start without `ANTHROPIC_API_KEY`, before any directory
  is created. A pull request from a fork has no key: its `evals` job is skipped and `check` still runs.
- `make eval-ci` stays as the replay of ADR-0008, for a free local check of the scoring code. CI no
  longer runs it. CI never commits; the files of a live run are uploaded as a workflow artifact, and
  the run a report cites is committed by hand under `evals/results/live/`.

## Considered options

- **Keep the replay (ADR-0008)** — free, and blind to the one thing the lecturer asked CI to see.
- **Live on every push and pull request** — about $0.23 for every commit, including the ones that
  change only documentation or the agent, which the gate does not measure.
- **Live on a schedule only** — a pull request that breaks a prompt would merge green and turn red
  days later, on `main`.

## Consequences

- One live run costs about $0.24 (the first one: $0.016 for the answers, $0.228 for the verdicts).
  The weekly run is about $1 a month from the same key if every run is approved; since patch 20.9
  none is paid without an approval. GitHub
  reads the path filter against the whole diff of a pull request, so once it touches a measured path
  every later push pays for a run, a documentation commit included; a run cancelled by the next push
  has paid for the calls it made. The worst case of one run is far above $0.24: 80 calls with long
  judge outputs.
- *(Added 30.11, patch 20.9)* The approval is a rule in the repository settings, not a line in Git.
  When a workflow names an environment that does not exist, GitHub creates it with no protection
  rule, and the job goes through: if `weekly-evals` loses its required reviewer, or the repository is
  created anew, the weekly run pays unattended again and no test can see it. The same happens if the
  repository is made private on a free plan: required reviewers are free for public repositories
  only, and a rule that is set is then ignored. So the environment and its rule are created before
  the workflow that names them is merged, and checked after any change of the repository's settings.
  "Prevent self-review" stays off: Petro is the only reviewer and approves his own runs.
- *(Added 30.11, patch 20.9)* A run that is not approved fails after 30 days by GitHub's limit; here
  the next Monday's run cancels it first (one concurrency group per branch), so the window to approve
  is a week. For the same reason a Monday start cancels a manual run that is in progress on `main`:
  its calls are paid and the run that replaces it only waits.
- The schedule starts only after this is merged into `main`. GitHub switches a scheduled workflow
  off after 60 days without activity in a public repository, with no red run to show it.
- A live run is not repeatable. On its first run (30.11) faithfulness was 0.97 and the judge pass
  rate 0.85, against 0.99 and 0.80 in the replay. The thresholds were set for a replay: one item of
  margin on the 20 answerable questions and none on the 4 no-answer ones, where a single answered
  question turns the run red. Two live runs are the only evidence of how stable the gate is (the second:
  faithfulness 0.95, judge pass rate 0.80), and there
  is no "red twice" rule: a red run can be the model, the judge or one unlucky item, so read the
  verdicts of the run before blaming a change.
- Nothing in CI checks any more that `evals/cache/` belongs to the committed prompts and chunks: the
  replay did, on every pull request. A stale cache now shows only when `make rag` asks for paid
  calls on a clean clone (F51).
- A pull request from a fork is merged without a live run. This repository has one author; with
  outside contributors a maintainer would start the run on demand.
- `evals/cache/` and the Eval Cache stay in Git: `make rag`, `make eval` and `make eval-ci` use them.
  A PR that changes a prompt should still carry its refreshed cache; that is now a convention.
- Stage 4: the same command is the base of the quality monitoring of the service, where the schedule
  and the thresholds become an alert and not a red check.
