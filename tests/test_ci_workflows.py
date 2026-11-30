"""The GitHub workflows (patch 20.8, ADR-0014): `check` on every change, live evals when the RAG
changes, every week and on demand. The evals never replay `evals/cache/`."""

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


def test_check_runs_on_every_pull_request_and_calls_no_model():
    wf = _load("check.yml")
    assert "paths" not in (wf["on"]["pull_request"] or {})
    assert _commands(wf) == ["uv sync --locked", "make check"]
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
