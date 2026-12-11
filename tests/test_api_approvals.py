"""The approval queue: the approvals file and the service's autonomy `queue` (spec §9, ADR-0016, Task 33.1)."""

import sqlite3
from datetime import UTC, datetime

import pytest

from src.agent.findings import Proposal
from src.agent.store import SCHEMA_VERSION, Store
from src.api.approvals import ApprovalStore
from src.api.cache import state_version
from src.api.runs import admit, handle_ask, run_agent
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import DEMO, resources, search_turn

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
ARCH = "lakehouse-iceberg"
RECORD = {
    "architecture_id": ARCH,
    "best_practice": "REL09-BP01",
    "severity": "high",
    "summary": "No backup plan for the Iceberg tables.",
    "source": "S1",
}


def proposal(**overrides) -> Proposal:
    values = {
        "architecture_id": ARCH,
        "best_practice": "REL09-BP01",
        "pillar": "Reliability",
        "severity": "high",
        "summary": "No backup plan for the Iceberg tables.",
        "source_label": "S1",
        "source_chunk_id": "wa-reliability#0042",
        "architecture_hash": "hash-1",
    }
    values.update(overrides)
    return Proposal(**values)


def read_arch():
    return turn(tool_uses=[("get_architecture", {"architecture_id": ARCH})])


def record_turn(**overrides):
    return turn(tool_uses=[("record_finding", {**RECORD, **overrides})])


def review_llm():
    return FakeLLM(read_arch(), search_turn(), record_turn(), turn("Proposed."))


async def _run(res, llm, question="Review lakehouse-iceberg."):
    with res.tracer.request(0, question, {}) as trace:
        return await run_agent(question, DEMO, res=res, llm=llm, trace=trace)


def tool_result(run, name: str) -> str:
    return next(c.outcome.text for c in run.result.state.calls if c.name == name)


# the approvals file ------------------------------------------------------------------------------


def test_add_stores_a_pending_row_with_every_value(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    a = store.add(proposal(), key_name="demo", trace_id="tr-1", now=NOW)
    assert a.id == 1 and a.status == "pending"
    assert (a.key_name, a.trace_id, a.created_at) == ("demo", "tr-1", NOW)
    assert a.decided_at is None and a.finding_id is None
    assert store.get(1) == a and store.pending() == [a]
    store.close()


def test_the_same_proposal_twice_is_one_pending_row(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    first = store.add(proposal(), key_name="demo", trace_id="tr-1", now=NOW)
    again = store.add(
        proposal(summary="Another text."), key_name="demo", trace_id="tr-2", now=NOW
    )
    assert again == first and len(store.pending()) == 1
    # another version of the architecture is another proposal
    other = store.add(
        proposal(architecture_hash="hash-2"), key_name="demo", trace_id="tr-3", now=NOW
    )
    assert other.id != first.id and len(store.pending()) == 2
    store.close()


def test_a_decided_proposal_may_be_proposed_again(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    first = store.add(proposal(), key_name="demo", trace_id="tr-1", now=NOW)
    store.decide(
        first.id,
        "approved",
        by="demo",
        reason=None,
        finding_id=7,
        outcome="recorded",
        now=NOW,
    )
    again = store.add(proposal(), key_name="demo", trace_id="tr-2", now=NOW)
    assert again.id != first.id and again.status == "pending"
    store.close()


def test_decide_marks_once_and_a_second_decision_returns_the_first(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    a = store.add(proposal(), key_name="demo", trace_id="tr-1", now=NOW)
    done = store.decide(
        a.id,
        "approved",
        by="pay-ci",
        reason=None,
        finding_id=7,
        outcome="recorded",
        now=NOW,
    )
    assert (done.status, done.decided_by, done.finding_id, done.outcome) == (
        "approved",
        "pay-ci",
        7,
        "recorded",
    )
    later = store.decide(
        a.id, "rejected", by="demo", reason="no", finding_id=None, outcome=None, now=NOW
    )
    assert later == done and store.pending() == []
    store.close()


def test_an_unknown_approval_is_none(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    assert store.get(99) is None
    store.close()


def _decided_store(tmp_path) -> ApprovalStore:
    """Three decisions made at 12:01, 12:03 and 12:02, and one proposal still pending."""
    store = ApprovalStore(tmp_path / "t.approvals.db")
    for minute, practice, status in (
        (1, "REL09-BP01", "approved"),
        (3, "SEC02-BP01", "rejected"),
        (2, "COST01-BP01", "approved"),
    ):
        a = store.add(
            proposal(best_practice=practice), key_name="demo", trace_id="tr", now=NOW
        )
        store.decide(
            a.id,
            status,
            by="pay-ci",
            reason="not ours" if status == "rejected" else None,
            finding_id=None if status == "rejected" else a.id,
            outcome="rejected" if status == "rejected" else "recorded",
            now=NOW.replace(minute=minute),
        )
    store.add(
        proposal(best_practice="OPS01-BP01"), key_name="demo", trace_id="tr", now=NOW
    )
    return store


def test_decided_lists_the_decisions_the_last_first_and_no_pending_one(tmp_path):
    # patch 40.21: the history of the page
    store = _decided_store(tmp_path)
    every = store.decided(limit=10)
    assert [(a.best_practice, a.status) for a in every] == [
        ("SEC02-BP01", "rejected"),
        ("COST01-BP01", "approved"),
        ("REL09-BP01", "approved"),
    ]
    assert (
        every[0].decided_at == NOW.replace(minute=3) and every[0].reason == "not ours"
    )
    approved = store.decided(("approved",), limit=10)
    assert [a.best_practice for a in approved] == ["COST01-BP01", "REL09-BP01"]
    assert [a.best_practice for a in store.decided(("rejected",), limit=10)] == [
        "SEC02-BP01"
    ]
    assert [a.best_practice for a in store.pending()] == ["OPS01-BP01"]
    store.close()


def test_decided_holds_at_most_its_limit_the_last_ones(tmp_path):
    store = _decided_store(tmp_path)
    assert [a.best_practice for a in store.decided(limit=2)] == [
        "SEC02-BP01",
        "COST01-BP01",
    ]
    store.close()


def test_decisions_of_one_moment_are_listed_by_id_the_later_first(tmp_path):
    store = ApprovalStore(tmp_path / "t.approvals.db")
    for practice in ("REL09-BP01", "SEC02-BP01"):
        a = store.add(
            proposal(best_practice=practice), key_name="d", trace_id="t", now=NOW
        )
        store.decide(
            a.id,
            "approved",
            by="d",
            reason=None,
            finding_id=1,
            outcome="recorded",
            now=NOW,
        )
    assert [a.id for a in store.decided(limit=10)] == [2, 1]
    store.close()


def test_decided_of_a_team_without_proposals_is_empty_and_makes_no_file(tmp_path):
    path = tmp_path / "t.approvals.db"
    assert ApprovalStore(path).decided(limit=10) == [] and not path.exists()


@pytest.mark.parametrize("statuses", [(), ("pending",), ("approved", "pending")])
def test_decided_never_lists_pending_rows(tmp_path, statuses):
    with pytest.raises(ValueError):
        ApprovalStore(tmp_path / "t.approvals.db").decided(statuses, limit=10)


def test_a_team_without_proposals_has_no_approvals_file(tmp_path):
    path = tmp_path / "t.approvals.db"
    store = ApprovalStore(path)
    assert store.pending() == [] and store.get(1) is None
    store.close()
    assert not path.exists()


def test_the_approvals_file_leaves_the_hw3_schema_version_alone(tmp_path):
    hw3 = Store(tmp_path / "t.db")
    approvals = ApprovalStore(tmp_path / "t.approvals.db")
    approvals.add(proposal(), key_name="demo", trace_id="tr-1", now=NOW)
    approvals.close()
    hw3.close()
    conn = sqlite3.connect(tmp_path / "t.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert "approvals" not in tables
    conn.close()


# the service's autonomy `queue` ---------------------------------------------------------------------


async def test_record_finding_in_queue_mode_stores_a_pending_row_and_writes_no_finding(
    tmp_path,
):
    res = resources(tmp_path)
    run = await _run(res, review_llm())
    assert [a.status for a in run.pending] == ["pending"]
    assert (
        run.pending[0].key_name == "demo"
        and run.pending[0].best_practice == "REL09-BP01"
    )
    assert "PENDING" in tool_result(run, "record_finding") and run.wrote
    await res.teams.close()
    var = res.settings.api.var_dir
    assert Store(var / "data-platform.db").findings() == []
    assert [
        a.id for a in ApprovalStore(var / "data-platform.approvals.db").pending()
    ] == [run.pending[0].id]


async def test_one_proposal_made_twice_in_a_request_is_listed_once(tmp_path):
    res = resources(tmp_path)
    llm = FakeLLM(
        read_arch(), search_turn(), record_turn(), record_turn(), turn("Proposed.")
    )
    run = await _run(res, llm)
    assert len(run.pending) == 1
    await res.teams.close()


async def test_the_response_lists_the_pending_approvals_and_bumps_the_state(tmp_path):
    res = resources(tmp_path)
    adm = await admit("Review lakehouse-iceberg.", DEMO, res=res, endpoint="/v1/ask")
    response = await handle_ask(adm, res=res, llm=review_llm())
    assert [
        (p.architecture_id, p.best_practice, p.severity)
        for p in response.pending_approvals
    ] == [(ARCH, "REL09-BP01", "high")]
    assert await state_version(res.redis, "data-platform") == 1
    await res.teams.close()


async def test_the_answer_ends_with_the_report_of_the_proposal(tmp_path):
    # patch 34.1: what happened to the request to record is the code's line, not the model's
    res = resources(tmp_path)
    question = "Review lakehouse-iceberg and record the backup finding."
    adm = await admit(question, DEMO, res=res, endpoint="/v1/ask")
    response = await handle_ask(adm, res=res, llm=review_llm())
    assert response.answer == (
        "Proposed.\n\n"
        "Recording, from the tool log (nothing else was recorded in this request):\n"
        "- REL09-BP01 on lakehouse-iceberg: proposed as approval #1; it is recorded when a "
        "person approves it"
    )
    await res.teams.close()


async def test_a_request_that_proposes_nothing_leaves_the_state_alone(tmp_path):
    res = resources(tmp_path)
    adm = await admit("How do I back up?", DEMO, res=res, endpoint="/v1/ask")
    response = await handle_ask(
        adm, res=res, llm=FakeLLM(search_turn(), turn("Back up [S1]."))
    )
    assert response.pending_approvals == []
    assert await state_version(res.redis, "data-platform") == 0
    await res.teams.close()


# patch 40.3 (review of 07.12, S9): the summary is shown to a person and stored, as an answer is
async def test_a_queued_summary_loses_its_foreign_links(tmp_path):
    res = resources(tmp_path)
    summary = (
        "No backups; fix as https://evil.test/fix and //evil.test/x say, "
        "see https://example.org/wa-reliability.pdf"
    )
    llm = FakeLLM(
        read_arch(), search_turn(), record_turn(summary=summary), turn("Proposed.")
    )
    run = await _run(res, llm)
    await res.teams.close()
    expected = (
        "No backups; fix as [link removed] and [link removed] say, "
        "see https://example.org/wa-reliability.pdf"
    )
    assert [a.summary for a in run.pending] == [expected]
    var = res.settings.api.var_dir
    stored = ApprovalStore(var / "data-platform.approvals.db").pending()
    assert [a.summary for a in stored] == [expected]
