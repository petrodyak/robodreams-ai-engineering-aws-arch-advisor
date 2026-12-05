"""The GitHub workflows (patch 20.8, ADR-0014): `check` on every push and every pull request,
live evals when the RAG changes, every week and on demand. The evals never replay `evals/cache/`."""

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(".github/workflows")


def _load(name: str) -> dict:
    wf = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    wf["on"] = wf.pop(True)  # YAML 1.1 reads the key `on` as the boolean true
    return wf


def _commands(wf: dict) -> list[str]:
    return [s["run"] for job in wf["jobs"].values() for s in job["steps"] if "run" in s]


def _matches(pattern: str, path: str) -> bool:
    """A GitHub path filter: `*` stays inside one directory, `**` crosses directories."""
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, path) is not None


def _triggers(path: str) -> bool:
    return any(
        _matches(p, path) for p in _load("evals.yml")["on"]["pull_request"]["paths"]
    )


def test_check_runs_on_every_push_to_any_branch():
    # the HW 4 brief asks for tests on every push (step 27): a list of branch names here would
    # leave a unit branch unchecked until its pull request is opened. `**` matches no tag
    push = _load("check.yml")["on"]["push"]
    assert push == {"branches": ["**"]}


def test_check_runs_on_every_pull_request_and_calls_no_model():
    wf = _load("check.yml")
    assert "paths" not in (wf["on"]["pull_request"] or {})
    assert _commands(wf) == [
        "uv sync --locked",
        "make check",
        # compares files of the checkout and calls nothing (patch 26.2)
        (
            "git diff --exit-code -- docs/service-document.schema.json "
            "architectures/architecture.schema.json"
        ),
    ]
    assert "ANTHROPIC_API_KEY" not in (WORKFLOWS / "check.yml").read_text(
        encoding="utf-8"
    )


def test_evals_ask_the_model_and_never_replay_the_cache():
    commands = _commands(_load("evals.yml"))
    assert "make eval-live" in commands
    assert "make eval-ci" not in commands


def test_evals_run_weekly_and_on_demand_and_not_on_every_push():
    on = _load("evals.yml")["on"]
    assert len(on["schedule"]) == 1 and "cron" in on["schedule"][0]
    assert "workflow_dispatch" in on
    assert "push" not in on


def test_a_change_to_what_the_gate_measures_starts_the_evals():
    measured = [
        "src/rag/answer.py",
        "src/rag/ingest/chunk.py",
        # the transport of every paid call: retry, backoff and the sha of a cache key, which
        # src/rag/llm.py, answer.py and evals/judge.py import (review of patch 20.8, I4)
        "src/extract/llm/base.py",
        "src/extract/llm/claude.py",
        "src/extract/schema.py",
        "prompts/rag_v2.txt",
        "prompts/judge_correctness_v1.txt",
        "prompts/judge_faithfulness_v1.txt",
        "config/rag.yaml",
        "config/eval_thresholds.yaml",
        "evals/run.py",
        "evals/judge.py",
        "evals/testset.jsonl",
        "data/rag/chunks.jsonl",
        "uv.lock",
        ".github/workflows/evals.yml",
    ]
    assert [p for p in measured if not Path(p).exists()] == []  # no typo in this list
    assert [p for p in measured if not _triggers(p)] == []


def test_agent_and_documentation_changes_do_not_pay_for_the_evals():
    free = [
        "src/agent/loop.py",
        "evals/agent/tasks.jsonl",
        "evals/agent/run.py",
        "prompts/agent_system_v3.txt",
        "config/agent.yaml",
        "evals/cache/answers.jsonl",
        "evals/results/retrieval.json",
        "docs/hw3-implementation-steps.md",
        "docs/hw4-implementation-steps.md",
        "docs/hw4-brief.md",
        "README.md",
        "Makefile",
    ]
    assert [p for p in free if _triggers(p)] == []


def test_every_path_filter_matches_a_file_of_the_repository():
    patterns = _load("evals.yml")["on"]["pull_request"]["paths"]
    files = [
        p.as_posix()
        for p in Path(".").rglob("*")
        if p.is_file() and ".venv" not in p.parts
    ]
    assert [pat for pat in patterns if not any(_matches(pat, f) for f in files)] == []


def _recipe(target: str) -> list[str]:
    """The command lines of a Makefile target."""
    lines = Path("Makefile").read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{target}:") + 1
    recipe = []
    for line in lines[start:]:
        if not line.startswith("\t"):
            break
        recipe.append(line.strip())
    return recipe


def test_the_target_the_workflow_calls_is_the_live_run():
    # the Makefile is not a path that starts the evals, so the recipe is held here (review, I4):
    # a recipe changed back to the replay would leave the workflow green and asking nobody
    assert _recipe("eval-live") == ["uv run python -m evals.run live"]
    assert _recipe("eval-ci") == ["uv run python -m evals.run ci"]


# --- patch 20.9: the weekly run waits for Petro's approval (30.11) -----------------------------------
#
# A scheduled run pays for about 64 Claude calls with nobody watching. It goes through a job bound
# to the `weekly-evals` environment, whose required reviewer is set in the repository settings: the
# run waits, unpaid, until it is approved. A pull request and a manual start are not gated: the
# first is a change somebody pushed, the second is the approval itself.


def test_only_the_scheduled_run_goes_through_the_approval_job():
    gate = _load("evals.yml")["jobs"]["approve"]
    assert gate["if"] == "github.event_name == 'schedule'"
    assert gate["environment"] == "weekly-evals"


def test_the_approval_job_asks_no_model_and_reads_no_key():
    gate = _load("evals.yml")["jobs"]["approve"]
    assert "ANTHROPIC_API_KEY" not in yaml.safe_dump(gate)
    assert all(
        "uses" not in step for step in gate["steps"]
    )  # no checkout: it has nothing to read


# The whole condition, not parts of it: with `||` for one `&&`, or with one more clause, the parts
# are all still there and the gate is gone (review of patch 20.9, I2). `${{ }}` is the form the
# GitHub documentation names for an expression that starts with `!`.
_EVALS_CONDITION = (
    "${{ !cancelled()"
    " && (needs.approve.result == 'success' || needs.approve.result == 'skipped')"
    " && (github.event_name != 'pull_request'"
    " || github.event.pull_request.head.repo.full_name == github.repository) }}"
)


def test_the_evals_run_after_an_approval_or_when_none_was_needed():
    # a skipped needed job skips its dependants unless the condition says otherwise (GitHub docs,
    # `jobs.<job_id>.needs`); `!cancelled()` is that override, and it keeps a cancelled run
    # stopped. A rejected approval is a `failure`, which neither clause accepts.
    evals = _load("evals.yml")["jobs"]["evals"]
    assert evals["needs"] == "approve"
    assert " ".join(evals["if"].split()) == _EVALS_CONDITION


def test_a_pull_request_and_a_manual_start_wait_for_nobody():
    # the approval is asked by `approve` alone, which they skip; an environment on `evals` itself
    # would make every run wait
    assert "environment" not in _load("evals.yml")["jobs"]["evals"]


def test_no_other_event_starts_the_paid_run():
    # the gate names `schedule`: a new automatic trigger would pay with no approval
    assert set(_load("evals.yml")["on"]) == {
        "pull_request",
        "schedule",
        "workflow_dispatch",
    }


def test_the_paid_step_is_only_in_the_evals_job():
    jobs = _load("evals.yml")["jobs"]
    paying = [
        name
        for name, job in jobs.items()
        if any(s.get("run") == "make eval-live" for s in job["steps"])
    ]
    assert paying == ["evals"] and set(jobs) == {"approve", "evals"}


def test_check_fails_on_a_stale_committed_schema():
    # review v1, P3-05: `make check` writes both JSON Schemas again before pytest compares them
    # with the code, so that comparison cannot fail in CI; the tree must be unchanged afterwards
    commands = _commands(_load("check.yml"))
    after = commands[commands.index("make check") + 1 :]
    [diff] = [c for c in after if c.startswith("git diff --exit-code")]
    for path in (
        "docs/service-document.schema.json",
        "architectures/architecture.schema.json",
    ):
        assert path in diff.split()
        assert Path(path).is_file()
