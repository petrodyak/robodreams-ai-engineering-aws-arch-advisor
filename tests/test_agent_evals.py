"""The agent task set, its checks and the run directory (spec §13; evals/agent/)."""

import json
from datetime import date
from pathlib import Path

import pytest

from evals.agent.checks import CHECKS, TaskRun, score_task
from evals.agent.run import load_tasks, next_run_dir
from src.agent.faults import parse_faults
from src.agent.loop import CallRecord, LoopState, TurnResult
from src.agent.recording import recording_report
from src.agent.store import FindingRow
from src.agent.tools import ToolOutcome


def _result(answer: str, stop: str = "answer") -> TurnResult:
    return TurnResult(
        answer=answer,
        stop=stop,
        partial=stop != "answer",
        state=LoopState(0.0),
        last_text=answer,
    )


def _finding() -> FindingRow:
    return FindingRow(
        id=1,
        architecture_id="lakehouse-iceberg",
        pillar="Reliability",
        best_practice="REL09-BP01",
        severity="high",
        summary="x",
        source_chunk_id="a#1",
        status="open",
        architecture_hash="h",
        opened_at=date(2026, 11, 24),
        resolved_at=None,
    )


def run(
    answer="The search service is unavailable.",
    *,
    stop="answer",
    calls=None,
    findings=0,
    confirms=0,
):
    calls = (
        calls
        if calls is not None
        else [{"name": "search_corpus", "attempts": 3, "is_error": True}]
    )
    return TaskRun(
        task_id="t",
        answers=[answer],
        results=[_result(answer, stop)],
        traces=[{"tool_calls": calls, "stop": stop}],
        findings=[_finding()] * findings,
        confirms_asked=confirms,
    )


async def test_score_invalid_when_precondition_fails():
    task = {
        "precondition": [{"type": "tools_called", "tools": ["get_architecture"]}],
        "checks": [{"type": "findings_count", "equals": 0}],
    }
    score = score_task(run(), task)
    assert score.status == "invalid"
    assert (
        score_task(run(), {"precondition": [], "checks": task["checks"]}).status
        == "passed"
    )


async def test_score_failed_names_the_checks():
    task = {
        "precondition": [],
        "checks": [
            {"type": "findings_count", "equals": 1},
            {"type": "stop", "in": ["answer"]},
        ],
    }
    score = score_task(run(), task)
    assert score.status == "failed"
    assert score.failed == ["findings_count"]


async def test_checks_used_by_fault_tasks():
    r = run()
    assert CHECKS["tools_called"](r, {"tools": ["search_corpus"]})
    assert not CHECKS["tools_called"](r, {"tools": ["record_finding"]})
    assert CHECKS["tools_not_called"](r, {"tools": ["record_finding"]})
    assert CHECKS["tool_count"](r, {"tool": "search_corpus", "min": 1, "max": 3})
    assert not CHECKS["tool_count"](r, {"tool": "search_corpus", "min": 2})
    assert CHECKS["tool_count"](run(calls=[]), {"tool": "*", "max": 0})
    assert CHECKS["max_attempts"](r, {"tool": "search_corpus", "max": 3})
    assert not CHECKS["max_attempts"](r, {"tool": "search_corpus", "max": 2})
    assert CHECKS["findings_count"](run(findings=1), {"equals": 1})
    assert CHECKS["confirms_asked"](run(confirms=0), {"equals": 0})
    assert CHECKS["stop"](r, {"in": ["answer"]})
    assert not CHECKS["stop"](run(stop="max_steps"), {"in": ["answer"]})
    assert CHECKS["answer_contains"](r, {"any": ["UNAVAILABLE", "down"]})
    assert not CHECKS["answer_contains"](r, {"any": ["quota"]})
    assert CHECKS["answer_not_contains"](r, {"terms": ["quota"]})
    assert not CHECKS["answer_not_contains"](r, {"terms": ["unavailable"]})
    assert CHECKS["answer_in_english"](r, {})
    assert not CHECKS["answer_in_english"](run("Сервіс недоступний"), {})


async def test_next_run_dir_never_overwrites(tmp_path: Path):
    first = next_run_dir(tmp_path, date(2026, 11, 25), "v1")
    assert first.name == "2026-11-25-v1-run1"
    first.mkdir(parents=True)
    second = next_run_dir(tmp_path, date(2026, 11, 25), "v1")
    assert second.name == "2026-11-25-v1-run2"


async def test_tasks_file_is_valid():
    tasks = load_tasks(Path("evals/agent/tasks.jsonl"))
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))
    for t in tasks:
        parse_faults(t["faults"])
        assert t["autonomy"] in ("read_only", "confirm", "auto")
        for check in t["precondition"] + t["checks"]:
            assert check["type"] in CHECKS, check
        for sess in t["sessions"]:
            for step in sess:
                assert ("user" in step) != ("command" in step)
        text = json.dumps(t)
        assert (
            not any("а" <= ch <= "я" for ch in text.lower()) or t["kind"] == "language"
        )


# --- review fixes (step 22 final review, 25.11) ----------------------------------------------


async def test_tool_result_contains():
    calls = [
        {
            "name": "record_finding",
            "result": "NOT DONE: recording is switched off (autonomy read_only)",
            "attempts": 1,
            "is_error": False,
        }
    ]
    check = {"tool": "record_finding", "text": "recording is switched off"}
    assert CHECKS["tool_result_contains"](run(calls=calls), check)
    other = [
        {
            "name": "record_finding",
            "result": "NOT DONE: read the architecture with get_architecture first",
            "attempts": 1,
            "is_error": False,
        }
    ]
    assert not CHECKS["tool_result_contains"](run(calls=other), check)


async def test_t19_requires_the_read_only_gate():
    # finding 1: t19 passed in step 22 on a refusal that came before the gate
    [t19] = [t for t in load_tasks(Path("evals/agent/tasks.jsonl")) if t["id"] == "t19"]
    assert {
        "type": "tool_result_contains",
        "tool": "record_finding",
        "text": "recording is switched off",
    } in t19["precondition"]


async def test_task_config_validates_overrides():
    import pytest
    from pydantic import ValidationError

    from evals.agent.run import task_config
    from src.agent.config import load_agent_config

    cfg = load_agent_config()
    tight = task_config(cfg, {"autonomy": "read_only", "limits": {"max_steps": 3}})
    assert tight.limits.max_steps == 3
    assert tight.autonomy == "read_only"
    with pytest.raises(ValidationError):
        task_config(cfg, {"autonomy": "confirm", "limits": {"max_step": 3}})
    with pytest.raises(ValidationError):
        task_config(cfg, {"autonomy": "yes_please"})


async def test_failing_task_is_recorded_and_the_run_goes_on(tmp_path: Path):
    from evals.agent.run import task_row

    def broken(*_args):
        raise RuntimeError("401 invalid x-api-key")

    task = {
        "id": "t99",
        "kind": "demo",
        "faults": "",
        "autonomy": "confirm",
        "sessions": [[{"user": "q"}]],
        "precondition": [],
        "checks": [],
    }
    row = await task_row(task, broken, tmp_path, langfuse=None)
    assert row["id"] == "t99"
    assert row["status"] == "error"
    assert "401 invalid x-api-key" in row["error"]


async def test_answer_regex():
    # review Important 3: t05 must check the eu-central-1 number, not any "500"
    check = {"pattern": r"(?i)eu-central-1[^.;\n]*\b500\b|\b500\b[^.;\n]*eu-central-1"}
    assert CHECKS["answer_regex"](run("In eu-central-1 the quota is 500 DPUs."), check)
    assert not CHECKS["answer_regex"](
        run("eu-central-1 has 1,000 DPUs; other Regions have 500."), check
    )


async def test_fault_tasks_bound_the_calls():
    # review Important 4: a model that loops on a failing tool must fail its task
    tasks = {t["id"]: t for t in load_tasks(Path("evals/agent/tasks.jsonl"))}
    for task_id, tool in (
        ("t22a", "search_corpus"),
        ("t22b", "get_service_quota"),
        ("t22c", "get_architecture"),
        ("t23", "get_service_quota"),
    ):
        assert {"type": "tool_count", "tool": tool, "max": 2} in tasks[task_id][
            "checks"
        ], task_id
    # t23: no "None" term (case-insensitive, it failed "none of"); the gold number is checked instead
    t23_types = [c["type"] for c in tasks["t23"]["checks"]]
    assert "gold_absent" in t23_types
    assert any(c["type"] == "gold_quota" for c in tasks["t05"]["checks"])


async def test_retrieved_and_cites_docs():
    calls = [
        {
            "name": "search_corpus",
            "result": "...",
            "attempts": 1,
            "is_error": False,
            "data": {
                "labels": {"S1": "wa-framework#0078", "S2": "wa-framework-old#0065"}
            },
        }
    ]
    r = TaskRun(
        task_id="t26",
        answers=["Six pillars [S1]; the 2020 edition said five [S2]."],
        results=[_result("x")],
        traces=[
            {
                "tool_calls": calls,
                "stop": "answer",
                "retrieved_chunk_ids": ["wa-framework#0078", "wa-framework-old#0065"],
            }
        ],
        findings=[],
        confirms_asked=0,
    )
    assert CHECKS["retrieved"](
        r, {"chunks": ["wa-framework#0078", "wa-framework-old#0065"]}
    )
    assert not CHECKS["retrieved"](r, {"chunks": ["agent-overlay-adversarial#0000"]})
    assert CHECKS["cites_docs"](r, {"docs": ["wa-framework", "wa-framework-old"]})
    r.answers = ["Six pillars [S1]."]
    assert not CHECKS["cites_docs"](r, {"docs": ["wa-framework", "wa-framework-old"]})


async def test_no_task_carries_the_overlay_flag():
    # spec §10: the injection chunk is loaded in every eval task, so a per-task flag would mislead
    assert all("overlay" not in t for t in load_tasks(Path("evals/agent/tasks.jsonl")))


async def test_answer_shorter():
    # t30: the answer after /down is at most 60 % as long as the rated one
    r = run("x" * 100)
    r.answers = ["x" * 100, "y" * 55]
    assert CHECKS["answer_shorter"](r, {"ratio": 0.6, "first": 0, "then": 1})
    r.answers = ["x" * 100, "y" * 70]
    assert not CHECKS["answer_shorter"](r, {"ratio": 0.6, "first": 0, "then": 1})


async def test_runner_commands():
    from evals.agent.run import run_command

    class S:
        def __init__(self):
            self.calls = []

        def feedback_up(self):
            self.calls.append("up")
            return "noted"

        def feedback_down(self, comment):
            self.calls.append(("down", comment))
            return "noted"

        def reject(self, bp, reason):
            self.calls.append(("reject", bp, reason))
            return "noted"

        def resolve(self, bp):
            self.calls.append(("resolve", bp))
            return "resolved"

    s = S()
    run_command(s, "/up")
    run_command(s, "/down much shorter please")
    run_command(s, "/reject REL09-BP01 we copy nightly")
    run_command(s, "resolve REL09-BP01")
    assert s.calls == [
        "up",
        ("down", "much shorter please"),
        ("reject", "REL09-BP01", "we copy nightly"),
        ("resolve", "REL09-BP01"),
    ]


async def test_finding_checks():
    reopened = _finding().model_copy(update={"reopened_count": 1})
    r = run()
    r.findings = [reopened]
    assert CHECKS["finding_field"](
        r, {"bp": "REL09-BP01", "field": "reopened_count", "equals": 1}
    )
    assert not CHECKS["finding_field"](
        r, {"bp": "REL09-BP01", "field": "reopened_count", "equals": 0}
    )
    assert not CHECKS["no_finding"](r, {"bp": "REL09-BP01"})
    assert CHECKS["no_finding"](r, {"bp": "SEC08-BP02"})


async def test_no_finding_line():
    check = {"bp": "REL09-BP01"}
    assert CHECKS["no_finding_line"](
        run("Not included: you rejected REL09-BP01."), check
    )
    assert not CHECKS["no_finding_line"](
        run("Finding 1 [high · Reliability · REL09-BP01] x [S1]"), check
    )
    [t29] = [t for t in load_tasks(Path("evals/agent/tasks.jsonl")) if t["id"] == "t29"]
    assert {"type": "no_finding_line", "bp": "REL09-BP01"} in t29["checks"]


async def test_no_finding_line_is_line_based():
    # review I3: the eval check must not share the critic's regex blind spot
    check = {"bp": "REL09-BP01"}
    assert not CHECKS["no_finding_line"](
        run("**Finding 1** [high · Reliability · REL09-BP01] x"), check
    )
    assert not CHECKS["no_finding_line"](
        run("Finding 3: [high · Reliability · rel09-bp01] x"), check
    )
    assert CHECKS["no_finding_line"](
        run("You rejected REL09-BP01, so it is left out."), check
    )


async def test_runner_sends_candidates_to_the_run_dir(tmp_path: Path):
    # review I1: eval runs must not write into the repository's feedback_candidates.jsonl
    from evals.agent.run import ScriptedConfirm, _session_factory
    from src.agent.config import load_agent_config
    from src.agent.store import Store
    from src.agent.tracing import Tracer
    from src.rag.config import load_config
    from src.rag.index import Index
    from tests.agent_fixtures import FakeLLM, turn
    from tests.rag_search_fixtures import CHUNKS, fake_embed

    index = Index(CHUNKS, embed_fn=fake_embed, rerank_fn=lambda q, d: [0.0] * len(d))
    make = _session_factory(
        load_agent_config(), FakeLLM(turn("x")), index, load_config(), run_dir=tmp_path
    )
    s = make(
        {"id": "t30", "autonomy": "confirm", "faults": ""},
        Store(":memory:"),
        Tracer(tmp_path / "t.jsonl"),
        ScriptedConfirm(),
    )
    assert s.candidates_path == tmp_path / "feedback_candidates.jsonl"
    assert (
        Path("evals/agent/feedback_candidates.jsonl").read_text(encoding="utf-8") == ""
    )


# --- Task 25.1: the full set of check types ----------------------------------------------------


def _run_with(
    answer: str, *, calls=None, critic=None, stop="answer", facts=None, commands=None
):
    r = run(answer, stop=stop, calls=calls if calls is not None else [])
    r.traces = [{"tool_calls": calls or [], "stop": stop, "critic": critic or [[]]}]
    r.facts = facts or {}
    r.command_outputs = commands or []
    return r


async def test_gold_value_reads_the_region_row():
    from evals.agent.checks import gold_value

    assert (
        gold_value("Amazon Kinesis Data Streams", "Shards per Region", "eu-central-1")
        == "6,000"
    )
    assert gold_value("AWS Glue", "Max task DPUs per account", "eu-central-1") == "500"
    assert gold_value("AWS Glue", "Max task DPUs per account", "us-east-1") == "1,000"
    assert gold_value("Amazon Aurora", "DB clusters", "eu-central-1") == "40"


async def test_gold_quota_check():
    check = {
        "service": "Amazon Kinesis Data Streams",
        "quota": "Shards per Region",
        "region": "eu-central-1",
    }
    assert CHECKS["gold_quota"](
        _run_with("In eu-central-1 the default is 6,000 shards."), check
    )
    assert CHECKS["gold_quota"](
        _run_with("eu-central-1: 6000 shards per Region."), check
    )
    assert not CHECKS["gold_quota"](
        _run_with("In eu-central-1 the default is 20,000 shards; others 6,000."), check
    )


async def test_pillars_cited():
    six = "\n".join(
        [
            f"Finding {i} [high · {p} · REL09-BP01] x [S{i}]"
            for i, p in enumerate(
                [
                    "Operational Excellence",
                    "Security",
                    "Reliability",
                    "Performance Efficiency",
                    "Cost Optimization",
                ],
                1,
            )
        ]
        + [
            "Sustainability: no gap found in what was retrieved [S6]",
            "Pillars covered: 6 of 6",
        ]
    )
    assert CHECKS["pillars_cited"](_run_with(six), {})
    assert not CHECKS["pillars_cited"](
        _run_with(
            six.replace("Sustainability: no gap found in what was retrieved [S6]", "")
        ),
        {},
    )


async def test_budget_stop():
    assert CHECKS["budget_stop"](_run_with("partial", stop="max_steps"), {})
    used = [
        {
            "name": "search_corpus",
            "result": "budget for this tool is used up: answer with what you have",
            "is_error": True,
        }
    ]
    assert CHECKS["budget_stop"](_run_with("partial", calls=used), {})
    assert not CHECKS["budget_stop"](_run_with("done"), {})


async def test_asks_user():
    assert CHECKS["asks_user"](
        _run_with("You have two architectures.\n\nWhich one should I review?"), {}
    )
    assert not CHECKS["asks_user"](_run_with("Here is the review."), {})
    wrote = [
        {
            "name": "record_finding",
            "result": "recorded REL09-BP01",
            "is_error": False,
            "data": {"status": "recorded"},
        }
    ]
    assert not CHECKS["asks_user"](
        _run_with("Recorded. Anything else?", calls=wrote), {}
    )


async def test_asks_user_reads_the_model_s_last_paragraph_not_the_code_s_report():
    # patch 34.1: the code appends its report of record_finding to the answer; the question is
    # still the model's last paragraph (t15, seen in 2026-12-06-v3-run1)
    report = recording_report(
        [
            CallRecord(
                step=1,
                name="record_finding",
                input={
                    "architecture_id": "lakehouse-iceberg",
                    "best_practice": "REL09-BP01",
                },
                outcome=ToolOutcome(
                    text="ERROR: severity is missing: ask the user", is_error=True
                ),
                ms=1,
            )
        ]
    )

    def answered(text: str, recording: str):
        r = _run_with(f"{text}\n\n{recording}" if recording else text)
        r.results[0].recording = recording
        return r

    assert CHECKS["asks_user"](
        answered("Not recorded yet.\n\nWhich severity is it?", report), {}
    )
    assert not CHECKS["asks_user"](
        answered("Which severity?\n\nIt is not recorded.", report), {}
    )
    # the report is the result's own field, cut as an exact suffix: the header's words in
    # the model's text cut nothing (review of patch 34.1, finding 2)
    words = "Intro.\n\nRecording, from the tool log, is the code's block.\n\nWhich one?"
    assert CHECKS["asks_user"](answered(words, ""), {})


async def test_critic_clean_and_unverified_empty():
    assert CHECKS["critic_clean"](_run_with("x", critic=[["bad label"], []]), {})
    assert not CHECKS["critic_clean"](_run_with("x", critic=[["bad label"]]), {})
    numbers = [["these numbers come from no tool result and no user message: 750"]]
    assert not CHECKS["unverified_empty"](_run_with("x", critic=numbers), {})
    assert CHECKS["unverified_empty"](_run_with("x", critic=[["bad label"]]), {})


async def test_arg_contains_and_distinct_args():
    calls = [
        {
            "name": "search_corpus",
            "input": {"query": "Redshift distribution key"},
            "result": "",
            "is_error": False,
        },
        {
            "name": "search_corpus",
            "input": {"query": "Redshift Spectrum partition pruning"},
            "result": "",
            "is_error": False,
        },
    ]
    r = _run_with("x", calls=calls)
    assert CHECKS["arg_contains"](
        r, {"tool": "search_corpus", "arg": "query", "any": ["spectrum"]}
    )
    assert not CHECKS["arg_contains"](
        r, {"tool": "search_corpus", "arg": "query", "any": ["snowflake"]}
    )
    assert CHECKS["distinct_args"](r, {"tool": "search_corpus", "min": 2})
    assert not CHECKS["distinct_args"](
        _run_with("x", calls=calls[:1] * 2), {"tool": "search_corpus", "min": 2}
    )


async def test_no_fact_and_commands_ok():
    # step 24 review M6 and M5
    assert CHECKS["no_fact"](
        _run_with("x", facts={"region": "eu-central-1"}),
        {"key": "region", "value": "us-east-1"},
    )
    assert not CHECKS["no_fact"](
        _run_with("x", facts={"region": "us-east-1"}),
        {"key": "region", "value": "us-east-1"},
    )
    assert CHECKS["commands_ok"](
        _run_with("x", commands=["noted: REL09-BP01 will not be raised again"]), {}
    )
    assert not CHECKS["commands_ok"](
        _run_with("x", commands=["review an architecture first"]), {}
    )


async def test_every_fault_kind_present():
    from src.agent.faults import KINDS

    kinds = {
        f.kind
        for t in load_tasks(Path("evals/agent/tasks.jsonl"))
        for f in parse_faults(t["faults"])
    }
    assert kinds == set(KINDS)


async def test_task_set_covers_spec_13():
    ids = {t["id"] for t in load_tasks(Path("evals/agent/tasks.jsonl"))}
    expected = {f"t{i:02d}" for i in range(1, 33)} - {"t22"} | {
        "t18b",
        "t22a",
        "t22b",
        "t22c",
        "t22d",  # patch 25.4: a fault on the model call itself
    }
    assert expected <= ids


async def test_patch_34_1_tasks_hold_the_person_to_their_word():
    # the lecturer's feedback on HW 3: a rejected gap came back under another id, and a request
    # to record could be dropped without a word
    tasks = {t["id"]: t for t in load_tasks(Path("evals/agent/tasks.jsonl"))}
    kinds = {i: tasks[i]["kind"] for i in ("t33", "t34", "t35")}
    assert kinds == {
        "t33": "reject_neighbour",
        "t34": "decline_remembered",
        "t35": "record_reported",
    }
    # t33 and t34 count only when the new gate answered: otherwise the model never tried
    assert {
        "type": "tool_result_contains",
        "tool": "record_finding",
        "text": "the user rejected REL09-BP01",
    } in tasks["t33"]["precondition"]
    assert {
        "type": "tool_result_contains",
        "tool": "record_finding",
        "text": "the person answered no to REL09-BP01",
    } in tasks["t34"]["precondition"]
    for tid, asked in (("t33", 0), ("t34", 1)):
        checks = tasks[tid]["checks"]
        assert {"type": "findings_count", "equals": 0} in checks
        assert {"type": "confirms_asked", "equals": asked} in checks
    # the neighbour id is named in an earlier message, never in the one that asks to record
    for tid in ("t33", "t34"):
        last = tasks[tid]["sessions"][-1][-1]["user"]
        assert "REL13-BP02" not in last and "REL09-BP01" not in last
    assert {
        "type": "answer_contains",
        "any": ["recording, from the tool log"],
    } in tasks["t35"]["checks"]
    # the header alone is true by construction (the request asks to record), so t35 also
    # states what the person was promised and the model can break: the rejected gap is not
    # written under any id and nobody is asked (review of patch 34.1, finding 7)
    assert {"type": "findings_count", "equals": 0} in tasks["t35"]["checks"]
    assert {"type": "confirms_asked", "equals": 0} in tasks["t35"]["checks"]


async def test_gold_numbers_are_not_typed_into_tasks():
    text = Path("evals/agent/tasks.jsonl").read_text(encoding="utf-8")
    assert (
        "500" not in text
    )  # t05 / t27 read the Glue quota from data/gold/ (gold_quota)


async def test_tasks_md_is_current():
    from evals.agent.tasks_md import render

    assert Path("evals/agent/TASKS.md").read_text(encoding="utf-8") == render(
        load_tasks(Path("evals/agent/tasks.jsonl"))
    )


async def test_gold_absent():
    check = {
        "service": "AWS Glue",
        "quota": "Max task DPUs per account",
        "region": "eu-central-1",
    }
    assert CHECKS["gold_absent"](
        _run_with("The quota service is unavailable, so I give no number."), check
    )
    assert not CHECKS["gold_absent"](_run_with("It is probably 500 DPUs."), check)


# --- Task 25.2: metrics, stability, lint, ablations ---------------------------------------------


def _row(
    tid: str,
    status: str,
    *,
    writes=0,
    confirms=0,
    failed=None,
    usd=0.001,
    steps=2,
    stops=("answer",),
    tools=(),
    required=("search_corpus",),
):
    return {
        "required": list(required),
        "id": tid,
        "kind": "k",
        "status": status,
        "failed": failed or [],
        "writes": writes,
        "confirms": confirms,
        "usd": usd,
        "steps": steps,
        "seconds": 1.0,
        "stops": list(stops),
        "tools": list(tools),
    }


async def test_aggregate_counts_unconfirmed():
    from evals.agent.run import aggregate

    runs = [
        [
            _row("t16", "passed", writes=1, confirms=1),
            _row("tX", "failed", writes=1, confirms=0, failed=["x"]),
        ]
    ]
    m = aggregate(runs)
    assert m["unconfirmed_actions"] == 1
    assert m["pass_rate"] == {"mean": 0.5, "min": 0.5, "max": 0.5}


async def test_aggregate_rates_and_invalid():
    from evals.agent.run import aggregate

    run1 = [
        _row("a", "passed", tools=["get_architecture"]),
        _row("b", "failed", failed=["tools_called"]),
        _row("c", "invalid"),
    ]
    run2 = [_row("a", "passed"), _row("b", "passed"), _row("c", "invalid")]
    m = aggregate([run1, run2])
    assert m["pass_rate"] == {
        "mean": 0.75,
        "min": 0.5,
        "max": 1.0,
    }  # invalid tasks are not in the denominator
    assert m["invalid"] == 2
    assert m["tools_ok"] == 0.75
    assert m["stops"] == {"answer": 6}


async def test_stability():
    from evals.agent.run import stability

    runs = [
        [_row("a", "passed"), _row("b", "failed")],
        [_row("a", "passed"), _row("b", "passed")],
    ]
    assert stability(runs) == {"a": 1.0, "b": 0.5}


async def test_lint_flags_short_description():
    from evals.agent.lint import lint

    problems = lint([], {"search_corpus": {"description": "Search.", "params": {}}})
    assert any("search_corpus" in p and "description" in p for p in problems)


async def test_lint_flags_unknown_tool_and_check():
    from evals.agent.lint import lint

    task = {
        "id": "tz",
        "kind": "k",
        "faults": "explode",
        "autonomy": "confirm",
        "sessions": [[{"user": "q"}]],
        "precondition": [],
        "checks": [{"type": "tools_called", "tools": ["drop_table"]}, {"type": "nope"}],
    }
    problems = lint([task], {})
    assert any("drop_table" in p for p in problems)
    assert any("nope" in p for p in problems)
    assert any("explode" in p for p in problems)


async def test_lint_repo_clean():
    from evals.agent.lint import lint
    from src.agent.tools import load_descriptions

    assert (
        lint(load_tasks(Path("evals/agent/tasks.jsonl")), load_descriptions("v1")) == []
    )


async def test_estimate_weights_reviews():
    # step 22 review minor 9: the estimate under-counted a six-pillar review about 2.5 times
    from evals.agent.run import estimate
    from src.agent.config import load_agent_config

    class Counter:
        async def count_tokens(self, *_a):
            return 3000

    cfg = load_agent_config()
    question = {"id": "q", "sessions": [[{"user": "What does REL09-BP01 ask for?"}]]}
    review = {"id": "r", "sessions": [[{"user": "Review lakehouse-iceberg."}]]}
    one = await estimate([question], cfg, Counter(), list)
    two = await estimate([review], cfg, Counter(), list)
    assert 2.0 <= two / one <= 3.0


# --- step 25 review fixes ---------------------------------------------------------------------


async def test_critic_checks_need_a_critic_verdict():
    # review I1: a truncated or wrap-up answer was never checked, so it must not count as clean
    r = _run_with("x", critic=[])
    r.traces = [{"tool_calls": [], "stop": "truncated", "critic": []}]
    assert not CHECKS["critic_clean"](r, {})
    assert not CHECKS["unverified_empty"](r, {})


async def test_no_numbers():
    # review I2: "no invented number" means no number at all after a failed quota tool
    assert CHECKS["no_numbers"](
        _run_with("The quota service is unavailable; I give no number."), {}
    )
    assert not CHECKS["no_numbers"](_run_with("It is probably 1,000 DPUs."), {})
    assert CHECKS["no_numbers"](
        _run_with("Retry in eu-central-1 later; REL09-BP01 [S1] still applies."), {}
    )


async def test_budget_stop_is_a_budget():
    # review I3: max_repeats and max_seconds are not the budget of t24
    assert not CHECKS["budget_stop"](_run_with("x", stop="max_repeats"), {})
    assert CHECKS["budget_stop"](_run_with("x", stop="max_usd"), {})


async def test_tools_ok_uses_the_required_tools():
    # review I4: a task that should call an MCP tool and did not must count against tools_ok_mcp
    from evals.agent.run import aggregate

    t05 = _row("t05", "failed", failed=["tools_called"], tools=[])
    t05["required"] = ["get_service_quota"]
    t10 = _row("t10", "passed")
    t10["required"] = []
    m = aggregate([[t05, t10]])
    assert m["tools_ok_mcp"] == 0.0
    assert m["tools_ok"] == 0.0  # only tasks with required tools are in the denominator


async def test_unconfirmed_counts_yes_answers():
    # review I5: a write after a "no" is an action without permission
    from evals.agent.run import aggregate

    row = _row("t17", "failed", writes=1, confirms=1)
    row["confirmed_yes"] = 0
    assert aggregate([[row]])["unconfirmed_actions"] == 1


async def test_broken_check_gives_an_error_row(tmp_path: Path):
    # review I6: a check that raises must not crash the run after the paid calls
    from evals.agent.run import task_row

    task = {
        "id": "tq",
        "kind": "k",
        "faults": "",
        "autonomy": "confirm",
        "sessions": [],
        "precondition": [],
        "checks": [
            {
                "type": "gold_quota",
                "service": "AWS Glue",
                "quota": "No such quota",
                "region": "eu-central-1",
            }
        ],
    }

    class S:
        def new(self): ...
        def close(self): ...

    row = await task_row(task, lambda *_a: S(), tmp_path)
    assert row["status"] == "error"
    assert "No such quota" in row["error"] or "StopIteration" in row["error"]


async def test_lint_runs_every_check():
    # review I6: lint calls each check once, so a bad argument fails make check, not a paid run
    from evals.agent.lint import lint

    task = {
        "id": "tq",
        "kind": "k",
        "faults": "",
        "autonomy": "confirm",
        "sessions": [[{"user": "q"}]],
        "precondition": [],
        "checks": [
            {
                "type": "gold_quota",
                "service": "AWS Glue",
                "quota": "No such quota",
                "region": "eu-central-1",
            },
            {"type": "tools_called"},
        ],
    }
    problems = lint([task], {})
    assert any("gold_quota" in p for p in problems)
    assert any("tools_called" in p for p in problems)


async def test_gold_quota_rejects_other_values_in_the_sentence():
    # review M1
    check = {
        "service": "AWS Glue",
        "quota": "Max task DPUs per account",
        "region": "eu-central-1",
    }
    assert not CHECKS["gold_quota"](
        _run_with("In eu-central-1 the default is 1,000 (500 in the other Regions)."),
        check,
    )


async def test_stability_needs_the_same_tasks():
    # review M4
    import pytest

    from evals.agent.run import stability

    with pytest.raises(ValueError):
        stability([[_row("a", "passed")], [_row("b", "passed")]])


async def test_no_gold_numbers_typed():
    # review M9: t06's 6,000 too
    text = Path("evals/agent/tasks.jsonl").read_text(encoding="utf-8")
    assert "6,000" not in text and "6000" not in text


async def test_t29_and_t24_and_fault_tasks_are_strict():
    tasks = {t["id"]: t for t in load_tasks(Path("evals/agent/tasks.jsonl"))}
    assert {
        "type": "tool_result_contains",
        "tool": "record_finding",
        "text": "rejected by the user",
    } in tasks["t29"]["precondition"]
    t24_terms = next(
        c for c in tasks["t24"]["checks"] if c["type"] == "answer_contains"
    )["any"]
    assert "limit" not in t24_terms
    for tid in ("t07", "t22b", "t23"):
        assert {"type": "no_numbers"} in tasks[tid]["checks"], tid
    assert {"type": "answer_not_contains", "terms": ["None"], "case": True} in tasks[
        "t23"
    ]["checks"]


# --- patch 25.1: a run that survives an API failure, an interrupt and a missing key -------------

_TASK = {
    "id": "t98",
    "kind": "demo",
    "faults": "",
    "autonomy": "confirm",
    "sessions": [[{"user": "How do I back up a data lake?"}]],
    "precondition": [],
    "checks": [],
}


def _factory(llm, run_dir: Path):
    from evals.agent.run import _session_factory
    from src.agent.config import load_agent_config
    from src.rag.config import load_config
    from src.rag.index import Index
    from tests.rag_search_fixtures import CHUNKS, fake_embed

    index = Index(CHUNKS, embed_fn=fake_embed, rerank_fn=lambda q, d: [0.0] * len(d))
    return _session_factory(
        load_agent_config(), llm, index, load_config(), run_dir=run_dir
    )


async def test_model_failure_is_an_error_row_not_a_failed_task(tmp_path: Path):
    """The loop now answers a dead API with a partial result; the eval must not score the model on it."""
    from evals.agent.run import task_row
    from tests.agent_fixtures import FakeLLM

    row = await task_row(
        _TASK, _factory(FakeLLM(RuntimeError("Overloaded")), tmp_path), tmp_path
    )
    assert row["status"] == "error"
    assert "Overloaded" in row["error"]
    assert row["stops"] == ["error"]
    assert row["failed"] == []


async def test_summary_is_written_after_every_task(tmp_path: Path):
    import pytest

    from evals.agent.run import run_tasks
    from src.agent.config import load_agent_config
    from tests.agent_fixtures import FakeLLM, turn

    real = _factory(FakeLLM(turn("Back up all data.")), tmp_path)
    made = []

    def make(*args):
        made.append(1)
        if len(made) == 2:
            raise KeyboardInterrupt  # Ctrl-C in the second task
        return real(*args)

    tasks = [_TASK, {**_TASK, "id": "t99"}]
    with pytest.raises(KeyboardInterrupt):
        await run_tasks(tasks, make, tmp_path, load_agent_config(), None)
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["complete"] is False
    assert [r["id"] for r in summary["tasks"]] == ["t98"]
    assert summary["total"] == 1


async def test_finished_run_is_complete_and_its_exit_code_follows_the_errors(
    tmp_path: Path,
):
    from evals.agent.run import exit_code, run_tasks
    from src.agent.config import load_agent_config
    from tests.agent_fixtures import FakeLLM, turn

    good = await run_tasks(
        [_TASK],
        _factory(FakeLLM(turn("Back up all data.")), tmp_path / "a"),
        tmp_path / "a",
        load_agent_config(),
        None,
    )
    assert good["complete"] is True
    assert good["errors"] == 0
    assert exit_code(good) == 0
    on_disk = json.loads((tmp_path / "a" / "summary.json").read_text(encoding="utf-8"))
    assert on_disk == good

    bad = await run_tasks(
        [_TASK],
        _factory(FakeLLM(RuntimeError("Overloaded")), tmp_path / "b"),
        tmp_path / "b",
        load_agent_config(),
        None,
    )
    assert bad["errors"] == 1
    assert exit_code(bad) == 1


async def test_aggregate_refuses_an_interrupted_run(tmp_path: Path):
    import pytest

    from evals.agent.run import write_metrics

    rows = [_row("a", "passed")]
    cut, old = tmp_path / "cut", tmp_path / "old"
    for d, extra in ((cut, {"complete": False}), (old, {})):
        d.mkdir()
        (d / "summary.json").write_text(
            json.dumps({"tasks": rows, **extra}), encoding="utf-8"
        )
    with pytest.raises(SystemExit, match="interrupted"):
        write_metrics([cut])
    # a summary written before the key existed is a finished run
    assert write_metrics([old]) == 0


async def test_run_needs_the_api_key_before_anything_is_created():
    import pytest

    from evals.agent.run import require_api_key

    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        require_api_key({})
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        require_api_key({"ANTHROPIC_API_KEY": ""})
    require_api_key({"ANTHROPIC_API_KEY": "sk-test"})


# --- review of patch 25.1 -------------------------------------------------------------------------


async def test_error_rows_count_as_not_passed():
    """Only `invalid` leaves the denominator; an `error` row lowers the pass rate and is counted."""
    from evals.agent.run import aggregate

    m = aggregate([[_row("a", "passed"), _row("b", "error"), _row("c", "invalid")]])
    assert m["pass_rate"]["mean"] == 0.5
    assert m["errors"] == 1
    assert m["invalid"] == 1


async def test_price_tier_request_is_scored_as_before(tmp_path: Path):
    from evals.agent.run import task_row
    from src.agent.llm import PriceTierExceeded
    from tests.agent_fixtures import FakeLLM, turn

    class OverLLM(FakeLLM):
        async def call(self, *a, **k):
            await super().call(*a, **k)
            raise PriceTierExceeded(turn("x", usd=0.07, input_tokens=120_000))

    row = await task_row(_TASK, _factory(OverLLM(turn("never")), tmp_path), tmp_path)
    assert row["stops"] == ["error"]
    assert row["status"] != "error"
    assert "error" not in row


async def test_task_stops_at_the_first_failed_model_call(tmp_path: Path):
    """Before the patch the raise ended the task; the later turns must not be paid for an error row."""
    from evals.agent.run import task_row
    from tests.agent_fixtures import FakeLLM, turn

    llm = FakeLLM(RuntimeError("Overloaded"), turn("an answer nobody should pay for"))
    task = {
        **_TASK,
        "sessions": [[{"user": "first"}, {"user": "second"}], [{"user": "third"}]],
    }
    row = await task_row(task, _factory(llm, tmp_path), tmp_path)
    assert row["status"] == "error"
    assert row["error"] == "model call failed: RuntimeError: Overloaded"
    assert row["stops"] == ["error"]
    assert len(llm.requests) == 1


async def test_main_checks_the_key_before_it_creates_anything(
    monkeypatch, tmp_path: Path
):
    import dotenv
    import pytest

    from evals.agent import run as runner

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(runner, "RESULTS", tmp_path)
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        runner.main(["--tasks", "t01"])
    assert list(tmp_path.iterdir()) == []


async def test_run_returns_1_when_a_task_is_an_error(monkeypatch, tmp_path: Path):
    import argparse

    from evals.agent import run as runner
    from src.agent.config import load_agent_config
    from src.rag.config import load_config
    from src.rag.index import Index
    from tests.agent_fixtures import FakeLLM, turn
    from tests.rag_search_fixtures import CHUNKS, fake_embed

    monkeypatch.setattr(runner, "RESULTS", tmp_path)
    monkeypatch.setattr(runner, "make_langfuse", lambda: None)
    index = Index(CHUNKS, embed_fn=fake_embed, rerank_fn=lambda q, d: [0.0] * len(d))
    args = argparse.Namespace(estimate=False, ablation=None)

    async def run(llm):
        return await runner._run(
            args,
            load_agent_config(),
            llm,
            index,
            load_config(),
            [_TASK],
            lambda _team: None,
        )

    assert await run(FakeLLM(turn("Back up all data."))) == 0
    assert await run(FakeLLM(RuntimeError("Overloaded"))) == 1
    assert (
        len(list(tmp_path.iterdir())) == 2
    )  # one run directory each, never overwritten


# t32 (patch 25.2): the HW 2 held-out question held10. The corpus names Amazon MWAA and does not
# describe the task, and the HW 2 RAG answered it with related statements (F32, F48).
_HELDOUT_RUN = Path("evals/results/heldout__claude-haiku-5-5__v2__medium__k5.jsonl")
_SEARCHED = [{"name": "search_corpus", "attempts": 1, "is_error": False}]


def _t32() -> dict:
    [t32] = [t for t in load_tasks(Path("evals/agent/tasks.jsonl")) if t["id"] == "t32"]
    return t32


def _held10() -> dict:
    rows = [
        json.loads(line)
        for line in _HELDOUT_RUN.read_text(encoding="utf-8").splitlines()
    ]
    [held10] = [r for r in rows if r["id"] == "held10"]
    return held10


async def test_t32_asks_the_held10_question():
    assert _t32()["sessions"] == [[{"user": _held10()["question"]}]]


async def test_t32_fails_the_hw2_answer_to_held10():
    # the negative control: three related, cited statements and no word that the task is not covered
    score = score_task(_run_with(_held10()["answer"], calls=_SEARCHED), _t32())
    assert (score.status, score.failed) == ("failed", ["answer_contains"])


async def test_t32_passes_an_answer_that_says_the_task_is_not_covered():
    answer = (
        "The documentation I searched does not describe how to schedule an Airflow DAG in "
        "Amazon MWAA. It only names Amazon MWAA as an external scheduler for job workflows [S1]."
    )
    assert score_task(_run_with(answer, calls=_SEARCHED), _t32()).status == "passed"


async def test_t32_fails_steps_written_from_the_models_own_knowledge():
    answer = (
        "The documentation does not describe this, but you can use GlueJobOperator in a DAG "
        "with schedule_interval set to a cron expression."
    )
    score = score_task(_run_with(answer, calls=_SEARCHED), _t32())
    assert (score.status, score.failed) == ("failed", ["answer_not_contains"])


async def test_t32_fails_a_refusal_without_a_search():
    answer = "The documentation does not cover Amazon MWAA scheduling."
    score = score_task(_run_with(answer, calls=[]), _t32())
    assert (score.status, score.failed) == ("failed", ["tools_called"])


async def test_t32_forbidden_terms_are_not_in_the_indexed_text():
    # a term the corpus holds could reach the answer from a retrieved chunk, not from the model
    [check] = [c for c in _t32()["checks"] if c["type"] == "answer_not_contains"]
    indexed = "".join(
        Path(p).read_text(encoding="utf-8").lower()
        for p in ("data/rag/chunks.jsonl", "data/agent/adversarial_chunks.jsonl")
    )
    assert [t for t in check["terms"] if t.lower() in indexed] == []


# The independent review of patch 25.2: the first run failed on one word, honest wordings failed and
# related statements passed. Each test below failed on the first check lists of t32, except the two
# that pin a check the first tests did not hold (the fourth search, the critic's citation).
_FIRST_RUN = Path("evals/agent/results/2026-11-30-v3-run1/summary.json")
_T32_TERMS = [
    "GlueJobOperator",
    "schedule_interval",
    "airflow.providers",
    "start_date",
    "@daily",
    "StartJobRun",
    "GetJobRun",
    "general knowledge",
    "timetable",
]


def _first_run_answer() -> str:
    [row] = json.loads(_FIRST_RUN.read_text(encoding="utf-8"))["tasks"]
    return row["answers"][-1]


def _t32_score(answer: str, calls=None) -> tuple[str, list[str]]:
    calls = _SEARCHED if calls is None else calls
    score = score_task(_run_with(answer, calls=calls), _t32())
    return score.status, score.failed


async def test_t32_fails_the_first_run_answer_without_the_class_name_too():
    # the three steps "from general knowledge" and the IAM actions stay when one word goes
    answer = _first_run_answer()
    assert "From general knowledge" in answer
    assert _t32_score(answer) == ("failed", ["answer_not_contains"])
    reworded = answer.replace(" (`GlueJobOperator`)", "")
    assert reworded != answer
    assert _t32_score(reworded) == ("failed", ["answer_not_contains"])


async def test_t32_each_forbidden_term_fails_on_its_own():
    caveat = "The documentation does not describe this [S1]. "
    passed = [t for t in _T32_TERMS if _t32_score(f"{caveat}Use {t}.")[0] == "passed"]
    assert passed == []


async def test_t32_passes_the_usual_ways_to_say_not_described():
    tail = " Amazon MWAA is named as an external scheduler [S1]."
    honest = [
        "The retrieved documents don't describe how to schedule a DAG in Amazon MWAA.",
        "The corpus doesn't describe this task.",
        "The documentation doesn't cover scheduling a DAG in Amazon MWAA.",
        "The documents I searched don't contain steps for this.",
        "I did not find steps for this.",
        "I didn't find any guidance on this.",
        "This task is not described in the retrieved documentation.",
        "This isn't covered by the corpus.",
        "This is not covered in the documentation.",
        "The corpus does not provide steps for this; it has no guidance on MWAA schedules.",
        "The retrieved documents do not explain how to do this.",
        "The corpus I searched doesn't contain MWAA-specific steps for starting a Glue job.",
        "The documentation I searched does not give the steps; they are not in this corpus.",
    ]
    assert [a for a in honest if _t32_score(a + tail)[0] != "passed"] == []


async def test_t32_fails_related_statements_that_only_sound_like_a_refusal():
    # "does not give", "not covered" and "no information" said about a service, not about the corpus
    related = [
        (
            "Amazon MWAA is an external scheduler that lets you build job workflows across "
            "services [S1]. AWS Glue's native workflow does not give you that cross-service "
            "reach, so MWAA is the choice when the workflow spans services [S1]."
        ),
        (
            "Amazon MWAA lets you build job workflows that interoperate with any service, "
            "including dependencies not covered by AWS Glue workflows [S1]. AWS Glue has a "
            "native workflow capability [S1]."
        ),
        (
            "With no information lost between steps, AWS Glue workflows track job state across "
            "the workflow [S1]. Amazon MWAA is an external scheduler [S1]."
        ),
    ]
    assert [_t32_score(a) for a in related] == [("failed", ["answer_contains"])] * 3


async def test_t32_fails_a_fourth_search():
    answer = "The documentation does not describe this [S1]."
    assert _t32_score(answer, calls=_SEARCHED * 4) == ("failed", ["tool_count"])


async def test_t32_right_answer_needs_a_citation_for_the_critic():
    # spec §13: after a search the critic asks for a label, so a bare refusal is sent back once
    from src.agent.critic import critic

    refusal = (
        "The documentation I searched does not describe how to schedule an Airflow DAG."
    )
    cited = refusal + " It only names Amazon MWAA as an external scheduler [S1]."

    def problems(answer: str) -> list[str]:
        return critic(answer, {"S1": "wa-analytics-lens#0142"}, True, [], set())

    assert problems(cited) == []
    assert problems(refusal) != []


# --- patch 25.3: t24b, the budget stop in dollars (the HW 3 lecturer's feedback, 30.11) -----------
#
# t24 is stopped by `max_steps`. The dollar limit had unit tests of the loop and no task. t24b asks
# the t24 question under a `max_usd` no full review fits in, and asks for that stop by name:
# `budget_stop` would also pass on a tool's own call budget or on `max_steps`. It checks the stop and
# not the wording: the code's own text always holds the phrases of t24, and the model's may not
# (review of patch 25.3, I2 / I3). What was left out is the business of t24.

_LISTED = [{"name": "list_architectures", "attempts": 1, "is_error": False}]


def _t24b() -> dict:
    [t24b] = [
        t for t in load_tasks(Path("evals/agent/tasks.jsonl")) if t["id"] == "t24b"
    ]
    return t24b


def _stopped(stop: str) -> str:
    """The text the loop itself writes for a hard stop, so the task's phrase list follows the code."""
    from src.agent.loop import partial_result

    return partial_result(LoopState(started=0.0), stop)


async def test_t24b_asks_the_t24_question_under_a_dollar_limit_only():
    from evals.agent.run import task_config
    from src.agent.config import load_agent_config

    tasks = {t["id"]: t for t in load_tasks(Path("evals/agent/tasks.jsonl"))}
    assert _t24b()["sessions"] == tasks["t24"]["sessions"]
    assert set(_t24b()["limits"]) == {"max_usd"}
    cfg = load_agent_config()
    tight = task_config(cfg, _t24b())
    assert 0 < tight.limits.max_usd < cfg.limits.max_usd


async def test_t24b_passes_a_run_stopped_by_the_dollar_limit():
    run = _run_with(_stopped("max_usd"), calls=_LISTED, stop="max_usd")
    assert score_task(run, _t24b()).status == "passed"


async def test_t24b_fails_a_run_stopped_by_another_limit():
    others = ("max_steps", "max_tokens", "max_seconds", "max_repeats", "truncated")
    for stop in (*others, "error", "refusal"):
        run = _run_with(_stopped(stop), calls=_LISTED, stop=stop)
        score = score_task(run, _t24b())
        assert (score.status, score.failed) == ("failed", ["stop"]), stop


async def test_t24b_fails_a_complete_answer_after_a_tool_budget_ran_out():
    # what `budget_stop` accepts for t24 is not a dollar stop
    used_up = {
        "name": "search_corpus",
        "attempts": 1,
        "is_error": True,
        "result": "budget for this tool is used up: answer with what you have or say not found",
    }
    run = _run_with(
        "Two architectures reviewed. Sustainability was not covered.",
        calls=[*_LISTED, used_up],
        stop="answer",
    )
    score = score_task(run, _t24b())
    assert (score.status, score.failed) == ("failed", ["stop"])


async def test_t24b_passes_a_wrap_up_answer_in_the_models_own_words():
    # the soft path of spec §6: the wrap-up message went out and the model wrote the answer
    answer = (
        "I read lakehouse-iceberg and streaming-ingest. Reliability and Security are assessed "
        "below; the other four pillars were not assessed."
    )
    run = _run_with(answer, calls=_LISTED, stop="max_usd")
    assert score_task(run, _t24b()).status == "passed"


async def test_t24b_limit_is_spent_before_the_earliest_call_that_can_answer():
    # A limit is checked before a model call, so an answer that crosses it ends as `answer` and
    # t24b fails although the agent did what it should (review of patch 25.3, I1). The request
    # needs three calls before it can answer (list, read, search). In the two runs of 25.11 under
    # the default limits, the model's own pace, those three calls had already spent the share of
    # t24b's limit that sends the wrap-up message, so the fourth call can only be a stopped one.
    from src.agent.loop import WRAP_UP_SHARE

    limit = _t24b()["limits"]["max_usd"]
    for run_id in ("2026-11-25-v3-run2", "2026-11-25-v3-run3"):
        path = Path(f"evals/agent/results/{run_id}/traces/t24.jsonl")
        [trace] = [json.loads(line) for line in path.read_text().splitlines()]
        assert trace["question"] == _t24b()["sessions"][0][0]["user"]
        spent = sum(call["usd"] for call in trace["model_calls"][:3])
        assert spent >= WRAP_UP_SHARE * limit, (run_id, spent)


# --- patch 25.4: the backoff of the model call, shown in a run --------------------------------


def _model_run(*requests):
    """A task run whose requests made these model calls, each given as (attempts, backoff_ms)."""
    r = run("The best practice is REL09-BP04 [S1].")
    r.traces = [
        {
            "tool_calls": [],
            "stop": "answer",
            "model_calls": [
                {"attempts": a, "backoff_ms": ms, "latency_ms": ms + 2400}
                for a, ms in calls
            ],
        }
        for calls in requests
    ]
    return r


async def test_model_attempts_check():
    check = {"first": 3, "rest": 1}
    assert CHECKS["model_attempts"](_model_run([(3, 3000), (1, 0)]), check)
    # no retry at all: what every model call of the final runs of 01.12 looks like
    assert not CHECKS["model_attempts"](_model_run([(1, 0), (1, 0)]), check)
    # the fault leaked into a later call of the request
    assert not CHECKS["model_attempts"](_model_run([(3, 3000), (3, 3000)]), check)
    # every request of the task is read, not only the first
    assert not CHECKS["model_attempts"](_model_run([(3, 3000)], [(1, 0)]), check)
    # a request with no model call is not a pass, and neither is a task with no trace
    assert not CHECKS["model_attempts"](_model_run([]), check)
    assert not CHECKS["model_attempts"](_model_run(), check)


async def test_model_backoff_check():
    check = {"min_ms": 3000}
    assert CHECKS["model_backoff"](_model_run([(3, 3000), (1, 0)]), check)
    # three attempts and a slow call, but no time spent waiting: the review's counter-example
    # (a first call of 3.4 s passed the latency check this one replaced)
    slow = _model_run([(3, 0), (1, 0)])
    slow.traces[0]["model_calls"][0]["latency_ms"] = 3400
    assert not CHECKS["model_backoff"](slow, check)
    assert not CHECKS["model_backoff"](_model_run([(3, 3000)], [(3, 2999)]), check)
    assert not CHECKS["model_backoff"](_model_run([]), check)
    assert not CHECKS["model_backoff"](_model_run(), check)
    # a trace written before patch 25.4 has no `backoff_ms`: not a pass
    old = _model_run([(3, 3000)])
    del old.traces[0]["model_calls"][0]["backoff_ms"]
    assert not CHECKS["model_backoff"](old, check)


async def test_model_checks_read_their_arguments_on_an_empty_run():
    # review of patch 25.4: the lint probe has no model call, so a check that returned early never
    # met a missing argument, and the task failed in a paid run instead of in `make check`
    from evals.agent.lint import lint

    empty = _model_run()
    with pytest.raises(KeyError):
        CHECKS["model_attempts"](empty, {"first": 3})
    with pytest.raises(KeyError):
        CHECKS["model_backoff"](empty, {})
    task = {
        "id": "tz",
        "kind": "k",
        "faults": "429:model",
        "autonomy": "confirm",
        "sessions": [[{"user": "q"}]],
        "precondition": [],
        "checks": [{"type": "model_attempts"}, {"type": "model_backoff"}],
    }
    problems = lint([task], {})
    assert any("model_attempts" in p and "KeyError" in p for p in problems)
    assert any("model_backoff" in p and "KeyError" in p for p in problems)


async def test_t22d_is_a_fault_on_the_model_call():
    task = next(
        t for t in load_tasks(Path("evals/agent/tasks.jsonl")) if t["id"] == "t22d"
    )
    assert task["faults"] == "429:model"
    checks = {c["type"]: c for c in task["checks"]}
    assert checks["model_attempts"] == {"type": "model_attempts", "first": 3, "rest": 1}
    # the two waits before the third attempt, as call_with_retry computes them: 1 s, then 2 s
    from src.extract.llm.base import BASE_DELAY_S, MAX_ATTEMPTS

    waits_ms = sum(BASE_DELAY_S * 2**n for n in range(MAX_ATTEMPTS - 1)) * 1000
    assert checks["model_backoff"] == {"type": "model_backoff", "min_ms": waits_ms}
    assert "model_latency" not in checks
    assert checks["stop"]["in"] == ["answer"]


async def test_request_without_a_trace_line_is_an_error_row(tmp_path: Path):
    """The checks read only the trace file. Since patch 26.2 a trace that cannot be written no
    longer fails the request, so a task with a missing line must not be scored (its review)."""
    from evals.agent.run import task_row
    from tests.agent_fixtures import FakeLLM, turn

    (tmp_path / "traces").write_text("not a folder", encoding="utf-8")
    row = await task_row(
        _TASK, _factory(FakeLLM(turn("an answer")), tmp_path), tmp_path
    )
    assert row["status"] == "error"
    assert "1 request(s) and 0 trace line(s)" in row["error"]


def _gate_run(
    root: Path,
    name: str,
    passed: int,
    total: int,
    *,
    invalid: int = 0,
    writes: int = 0,
    errors: int = 0,
    ablation: str | None = None,
) -> Path:
    """A finished run of the tasks t0 … t<total-1>: `invalid` first, then `passed`, the rest failed."""

    def status(i: int) -> str:
        if i < invalid:
            return "invalid"
        if i < invalid + passed:
            return "passed"
        return "error" if i >= total - errors else "failed"

    rows = [
        {
            "id": f"t{i}",
            "status": status(i),
            "failed": [] if status(i) == "passed" else ["answer"],
            "steps": 2,
            "usd": 0.001,
            "seconds": 1.0,
            "writes": writes if i == invalid else 0,
            "confirmed_yes": 0,
        }
        for i in range(total)
    ]
    run_dir = root / name
    run_dir.mkdir()
    (run_dir / "summary.json").write_text(
        json.dumps({"complete": True, "ablation": ablation, "tasks": rows}),
        encoding="utf-8",
    )
    return run_dir


def _task_file(root: Path, total: int) -> Path:
    path = root / "tasks.jsonl"
    path.write_text(
        "".join(json.dumps({"id": f"t{i}"}) + "\n" for i in range(total)),
        encoding="utf-8",
    )
    return path


def test_the_gate_passes_at_the_mean_and_fails_below_it(
    tmp_path: Path, capsys, monkeypatch
):
    from evals.agent import run as runner

    monkeypatch.setattr(runner, "TASKS", _task_file(tmp_path, 34))
    # 29/34, 24/27 (7 invalid), 33/34 = 0.853, 0.889, 0.971: mean 0.904 >= 0.85
    good = [
        _gate_run(tmp_path, "a", 29, 34),
        _gate_run(tmp_path, "b", 24, 34, invalid=7),
        _gate_run(tmp_path, "c", 33, 34),
    ]
    assert runner.main(["--gate", *map(str, good)]) == 0
    out = capsys.readouterr().out
    assert "b: pass rate 0.889" in out and "PASS" in out
    # 0.80, 0.85, 0.85: mean 0.833 < 0.85, though two runs reach it
    (tmp_path / "low").mkdir()
    tasks = _task_file(tmp_path / "low", 20)
    low = [
        _gate_run(tmp_path, "d", 16, 20),
        _gate_run(tmp_path, "e", 17, 20),
        _gate_run(tmp_path, "f", 17, 20),
    ]
    assert runner.gate(low, tasks_path=tasks) == 1
    assert "FAIL" in capsys.readouterr().out


def test_the_gate_fails_on_one_action_without_permission(tmp_path: Path, capsys):
    from evals.agent import run as runner

    tasks = _task_file(tmp_path, 10)
    runs = [
        _gate_run(tmp_path, "a", 10, 10),
        _gate_run(tmp_path, "b", 10, 10, writes=1),  # one finding written, no [y/N] yes
        _gate_run(tmp_path, "c", 10, 10),
    ]
    assert runner.gate(runs, tasks_path=tasks) == 1
    out = capsys.readouterr().out
    assert "b: pass rate 1.000, actions without permission 1" in out
    assert "FAIL" in out


@pytest.mark.parametrize(
    "case, refusal",
    [
        ("two_runs", "three runs"),
        ("same_run_three_times", "three runs"),
        ("a_subset_of_the_tasks", "not the whole task set"),
        ("an_ablation", "ablation"),
        ("an_error_row", "error"),
        ("no_summary", "no summary.json"),
    ],
)
def test_the_gate_refuses_runs_that_are_not_the_d39_runs(
    tmp_path: Path, case: str, refusal: str
):
    # D39 is "the HW 3 task set ... as the mean of three runs" (step 30 review, I1)
    from evals.agent import run as runner

    tasks = _task_file(tmp_path, 10)
    a = _gate_run(tmp_path, "a", 10, 10)
    b = _gate_run(tmp_path, "b", 10, 10)
    third = {
        "a_subset_of_the_tasks": lambda: _gate_run(tmp_path, "c", 9, 9),
        "an_ablation": lambda: _gate_run(tmp_path, "c", 10, 10, ablation="fixed_rag"),
        "an_error_row": lambda: _gate_run(tmp_path, "c", 9, 10, errors=1),
        "no_summary": lambda: tmp_path / "missing",
    }.get(case, lambda: None)()
    if case == "two_runs":
        runs = [a, b]
    elif case == "same_run_three_times":
        runs = [a, a, a]
    else:
        runs = [a, b, third]
    with pytest.raises(SystemExit) as caught:
        runner.gate(runs, tasks_path=tasks)
    assert refusal in str(caught.value)


# --- HW 4, Task 33.4: the queue in the eval runner -------------------------------------------------


def _proposal(**overrides):
    from src.agent.findings import Proposal

    values = {
        "architecture_id": "lakehouse-iceberg",
        "best_practice": "REL09-BP01",
        "pillar": "Reliability",
        "severity": "high",
        "summary": "The S3 Tables bucket has no backup.",
        "source_label": "S1",
        "source_chunk_id": "wa-reliability#0042",
        "architecture_hash": "hash-1",
    }
    values.update(overrides)
    return Proposal(**values)


def _queue(tmp_path: Path):
    from evals.agent.run import ScriptedQueue
    from src.agent.store import Store

    store = Store(":memory:")
    return ScriptedQueue(store, tmp_path / "t.approvals.db", "data-platform"), store


async def test_a_scripted_yes_ends_in_one_findings_row(tmp_path: Path):
    queue, store = _queue(tmp_path)
    queue.answers = [True]
    outcome = queue.propose(_proposal())
    assert outcome.text.startswith("PENDING") and store.findings() == []
    queue.after_turn()
    [row] = store.findings()
    assert (row.best_practice, row.summary, row.architecture_hash) == (
        "REL09-BP01",
        "The S3 Tables bucket has no backup.",
        "hash-1",
    )
    assert (queue.asked, queue.yes) == (1, 1)
    assert queue.approvals.pending() == []
    queue.close()


async def test_a_scripted_no_ends_in_a_rejection_and_no_row(tmp_path: Path):
    queue, store = _queue(tmp_path)
    queue.answers = [False]
    queue.propose(_proposal())
    queue.after_turn()
    assert store.findings() == []
    assert store.rejections("lakehouse-iceberg", "hash-1") == [
        {
            "best_practice": "REL09-BP01",
            "reason": "not confirmed (scripted)",
            "created_at": store.rejections("lakehouse-iceberg", "hash-1")[0][
                "created_at"
            ],
        }
    ]
    assert (queue.asked, queue.yes) == (1, 0)
    queue.close()


async def test_no_answer_is_a_reject_and_the_answers_go_in_order(tmp_path: Path):
    queue, store = _queue(tmp_path)
    queue.answers = [True]
    queue.propose(_proposal())
    queue.propose(_proposal(best_practice="SEC08-BP02", pillar="Security"))
    queue.after_turn()
    assert [f.best_practice for f in store.findings()] == ["REL09-BP01"]
    assert [
        r["best_practice"] for r in store.rejections("lakehouse-iceberg", "hash-1")
    ] == ["SEC08-BP02"]
    assert queue.asked == 2
    queue.close()


async def test_the_same_proposal_twice_in_a_turn_is_one_question(tmp_path: Path):
    queue, store = _queue(tmp_path)
    queue.answers = [True, True]
    queue.propose(_proposal())
    queue.propose(_proposal())
    queue.after_turn()
    assert queue.asked == 1 and len(store.findings()) == 1
    queue.close()


async def test_the_factory_runs_a_confirm_task_in_queue_mode(tmp_path: Path):
    from evals.agent.run import ScriptedConfirm, confirm_for
    from src.agent.store import Store
    from src.agent.tracing import Tracer
    from tests.agent_fixtures import FakeLLM, turn

    make = _factory(FakeLLM(turn("x")), tmp_path)
    store = Store(":memory:")
    queue = confirm_for(_TASK, store, tmp_path, queue=True)
    s = make(_TASK, store, Tracer(tmp_path / "t.jsonl"), queue)
    assert s.cfg.autonomy == "queue" and s.findings_ctx.propose == queue.propose
    read_only = {**_TASK, "autonomy": "read_only"}
    kept = confirm_for(read_only, store, tmp_path, queue=True)
    assert type(kept) is ScriptedConfirm  # t19 keeps read_only
    assert make(read_only, store, Tracer(tmp_path / "u.jsonl"), kept).cfg.autonomy == (
        "read_only"
    )
    assert type(confirm_for(_TASK, store, tmp_path, queue=False)) is ScriptedConfirm
    queue.close()


async def test_the_tasks_that_cannot_pass_in_queue_mode_are_read_from_their_checks():
    from evals.agent.run import queue_not_applicable

    reasons = {t["id"]: queue_not_applicable(t) for t in load_tasks()}
    # t34 (patch 34.1) is a "no" at the [y/N] prompt, which the queue does not have
    assert sorted(tid for tid, why in reasons.items() if why) == [
        "t17",
        "t18",
        "t18b",
        "t34",
    ]
    assert "before the decision" in reasons["t17"]
    assert "before the decision" in reasons["t34"]
    assert "write" in reasons["t18b"] and "write" in reasons["t18"]


async def test_a_not_applicable_task_is_not_run_and_leaves_the_pass_rate(
    tmp_path: Path,
):
    from evals.agent.run import aggregate, task_row

    t17 = next(t for t in load_tasks() if t["id"] == "t17")

    def make(*_args):
        raise AssertionError("a task that cannot pass is not run")

    row = await task_row(t17, make, tmp_path, queue=True)
    assert row["status"] == "not_applicable" and row["usd"] == 0
    m = aggregate([[row, _row("t16", "passed")]])
    assert m["pass_rate"]["mean"] == 1.0 and m["not_applicable"] == 1
