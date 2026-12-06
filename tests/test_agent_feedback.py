"""Feedback: /up, /down, /reject, and rejections attached to the architecture (spec §6.1, §11)."""

import json
from pathlib import Path

import pytest

from src.agent.config import load_agent_config
from src.agent.findings import canonical_hash
from src.agent.mcp_client import McpTools
from src.agent.recording import HEAD, NOTHING
from src.agent.session import AgentSession, rejection_note
from src.agent.store import Store
from src.agent.tracing import Tracer
from src.rag.index import Index
from tests.agent_fixtures import LAKEHOUSE, FakeLLM, FakeMcpClient, no_wait, turn
from tests.rag_search_fixtures import CHUNKS, fake_embed

CFG = load_agent_config()
READ = ("get_architecture", {"architecture_id": "lakehouse-iceberg"})
SEARCH = (
    "search_corpus",
    {"query": "back up all data", "doc_types": None, "published_from": None},
)
RECORD = (
    "record_finding",
    {
        "architecture_id": "lakehouse-iceberg",
        "best_practice": "REL09-BP01",
        "severity": "high",
        "summary": "No backup.",
        "source": "[S1]",
    },
)


def fake_rerank(query: str, docs: list[str]) -> list[float]:
    words = set(query.lower().split())
    return [float(len(words & set(d.lower().split()))) for d in docs]


class Scores:
    def __init__(self):
        self.sent: list[tuple] = []

    def score(self, trace_id, name, value, comment):
        self.sent.append((trace_id, name, value, comment))


def make(tmp_path: Path, llm, mcp=None, store=None, confirm=lambda *_: True, cfg=CFG):
    tracer = Tracer(tmp_path / "trace.jsonl")
    s = AgentSession(
        cfg,
        llm=llm,
        index=Index(CHUNKS, embed_fn=fake_embed, rerank_fn=fake_rerank),
        store=store or Store(":memory:"),
        tracer=tracer,
        team="data-platform",
        confirm=confirm,
        sleep=no_wait,
        mcp=mcp,
        candidates_path=tmp_path / "feedback_candidates.jsonl",
    )
    return s, tracer


async def test_down_stores_rule_and_candidate(tmp_path: Path):
    s, _ = make(tmp_path, FakeLLM(turn("A long answer.")))
    await s.ask("What does REL09-BP01 ask for?")
    assert s.feedback_down("shorter") == "noted: later answers follow: shorter"
    for i in range(6):
        s.feedback_down(f"rule {i}")
    s.feedback_down("rule 5")  # no duplicates
    assert s.store.rules() == ["rule 1", "rule 2", "rule 3", "rule 4", "rule 5"]
    [row] = [
        json.loads(line)
        for line in (tmp_path / "feedback_candidates.jsonl").read_text().splitlines()
    ][:1]
    assert row == {
        "question": "What does REL09-BP01 ask for?",
        "answer": "A long answer.",
        "comment": "shorter",
    }
    assert s.store.scores()[0]["value"] == 0


async def test_up_scores_trace(tmp_path: Path):
    s, tracer = make(tmp_path, FakeLLM(turn("Good.")))
    scores = Scores()
    tracer.langfuse = scores
    await s.ask("q")
    s.feedback_up()
    assert s.store.scores()[-1]["value"] == 1
    assert scores.sent == [(s.last_trace_id, "user_feedback", 1.0, None)]


async def test_down_without_comment(tmp_path: Path):
    s, _ = make(tmp_path, FakeLLM(turn("x")))
    await s.ask("q")
    s.feedback_down("")
    assert s.store.rules() == []
    assert s.store.scores()[-1]["value"] == 0


async def test_feedback_before_any_answer(tmp_path: Path):
    s, _ = make(tmp_path, FakeLLM(turn("x")))
    assert s.feedback_up() == "nothing to rate yet: ask a question first"


async def test_reject_needs_reviewed_architecture(tmp_path: Path):
    s, _ = make(tmp_path, FakeLLM(turn("x")))
    assert s.reject("REL09-BP01", "we copy nightly") == "review an architecture first"


async def _read_then(tmp_path, *after, store=None, confirm=lambda *_: True):
    llm = FakeLLM(turn(tool_uses=[READ]), turn("read it"), *after)
    mcp = await McpTools(
        "data-platform", client_factory=lambda _p: FakeMcpClient()
    ).__aenter__()
    s, _ = make(tmp_path, llm, mcp=mcp, store=store, confirm=confirm)
    await s.ask("Review lakehouse-iceberg")
    return s, llm, mcp


async def test_rejection_attached_to_architecture(tmp_path: Path):
    s, llm, mcp = await _read_then(tmp_path, turn(tool_uses=[READ]), turn("again"))
    try:
        assert s.reject("rel09-bp01", "we copy the bucket nightly") == (
            "noted: REL09-BP01 will not be raised again for this version of lakehouse-iceberg"
        )
        await s.ask("Review lakehouse-iceberg again")
        result = [
            b
            for m in llm.requests[-1]["messages"]
            if isinstance(m["content"], list)
            for b in m["content"]
            if b.get("type") == "tool_result"
        ][-1]
        assert result["content"].endswith(
            "Rejected by the user for this version: REL09-BP01 (we copy the bucket nightly). "
            "A rejection covers the gap itself: do not raise or record the same gap under "
            "another best-practice id."
        )
        first_user = llm.requests[-1]["messages"][0]["content"]
        assert (
            "REL09-BP01" not in first_user.split("Earlier in this session")[0]
        )  # not in the memory block
        assert s.rejected_bp() == {"REL09-BP01"}
    finally:
        await mcp.__aexit__(None, None, None)


async def test_record_rejected_bp_not_done(tmp_path: Path):
    asked: list[str] = []
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[RECORD]),
        turn("tried"),
        confirm=lambda p, _a: asked.append(p) or True,
    )
    try:
        s.reject("REL09-BP01", "copied nightly")
        await s.ask("Record REL09-BP01 for lakehouse-iceberg")
        outcome = next(
            c for c in s.last_result.state.calls if c.name == "record_finding"
        ).outcome
        assert outcome.text.startswith("NOT DONE: rejected by the user on ")
        assert outcome.text.endswith(": copied nightly")
        assert asked == []
        assert s.store.findings() == []
    finally:
        await mcp.__aexit__(None, None, None)


# Patch 34.1: the same gap under a neighbour id of the pillar (REL10-BP01 for REL09-BP01)
NEIGHBOUR = ("record_finding", {**RECORD[1], "best_practice": "REL10-BP01"})


def _record_outcomes(s) -> list[str]:
    return [
        c.outcome.text for c in s.last_result.state.calls if c.name == "record_finding"
    ]


async def test_a_rejection_holds_for_a_neighbour_id(tmp_path: Path):
    asked: list[str] = []
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[NEIGHBOUR]),
        turn("tried"),
        confirm=lambda p, _a: asked.append(p) or True,
    )
    try:
        s.reject("REL09-BP01", "copied nightly")
        await s.ask("Record the finding about backups for lakehouse-iceberg")
        [text] = _record_outcomes(s)
        assert text.startswith(
            "NOT DONE: REL10-BP01 was not recorded: the user rejected REL09-BP01 "
            "(copied nightly) for this version of lakehouse-iceberg"
        )
        assert asked == [] and s.store.findings() == []
    finally:
        await mcp.__aexit__(None, None, None)


async def test_a_neighbour_id_named_in_the_message_is_asked(tmp_path: Path):
    asked: list[str] = []
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[NEIGHBOUR]),
        turn("done"),
        confirm=lambda p, _a: asked.append(p) or True,
    )
    try:
        s.reject("REL09-BP01", "copied nightly")
        await s.ask("That is another gap: record REL10-BP01 for lakehouse-iceberg")
        assert len(asked) == 1
        assert [f.best_practice for f in s.store.findings()] == ["REL10-BP01"]
    finally:
        await mcp.__aexit__(None, None, None)


async def test_a_no_is_remembered_for_the_session(tmp_path: Path):
    asked: list[str] = []
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[RECORD]),
        turn(tool_uses=[NEIGHBOUR]),  # the same request: the same gap under another id
        turn("Not recorded [S1]."),
        turn(tool_uses=[NEIGHBOUR]),  # the next request names no id
        turn("Still not recorded."),
        turn(tool_uses=[NEIGHBOUR]),  # the request after it names the id
        turn("Asked again."),
        confirm=lambda p, _a: asked.append(p) and False,
    )
    try:
        await s.ask("Record REL09-BP01 for lakehouse-iceberg, severity high")
        assert _record_outcomes(s)[1].startswith(
            "NOT DONE: REL10-BP01 was not recorded: the person answered no to REL09-BP01 "
            "(Reliability) for this version of lakehouse-iceberg in this request"
        )
        assert len(asked) == 1
        await s.ask("Record the backup finding after all")
        assert "earlier in this session" in _record_outcomes(s)[0]
        assert len(asked) == 1
        await s.ask("Record REL10-BP01 for lakehouse-iceberg")
        assert len(asked) == 2 and s.store.findings() == []
    finally:
        await mcp.__aexit__(None, None, None)


async def test_a_request_to_record_that_the_model_skips_is_reported(tmp_path: Path):
    # t29 of run 3 (F61): after a rejection the model answered without calling record_finding and
    # without a word about the request to record
    said = "Here are the findings. I can record any of these findings if you ask."
    s, _llm, mcp = await _read_then(tmp_path, turn(said))
    try:
        s.reject("REL09-BP01", "copied nightly")
        events: list[tuple[str, dict]] = []
        result = await s.ask(
            "Review lakehouse-iceberg again, and record the finding about backups.",
            on_event=lambda kind, data: events.append((kind, data)),
        )
        assert result.answer == f"{said}\n\n{NOTHING}"
        # what the person reads is what is kept: the history row, the trace, the stream
        assert s.store.history(s.session_id)[-1].text == result.answer
        line = json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[-1])
        assert line["answer"] == result.answer
        tokens = [data["text"] for kind, data in events if kind == "token"]
        assert tokens == [said, f"\n\n{NOTHING}"]
    finally:
        await mcp.__aexit__(None, None, None)


async def test_the_report_survives_the_retry_of_the_critic(tmp_path: Path):
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[RECORD]),
        turn(
            "It was not recorded [S99]."
        ),  # an unknown label: the critic sends it back
        turn(
            "The backup gap is real."
        ),  # the rewrite lost the sentence about recording
        confirm=lambda *_: False,
    )
    try:
        result = await s.ask("Record REL09-BP01 for lakehouse-iceberg, severity high")
        assert result.answer == (
            "The backup gap is real.\n\n"
            "Recording, from the tool log (nothing else was recorded in this request):\n"
            "- REL09-BP01 on lakehouse-iceberg: not recorded: the answer at the "
            "prompt was no"
        )
        # the report is also a field of its own: the model's text is the answer without it
        assert result.answer.endswith(f"\n\n{result.recording}")
        assert result.recording.startswith(HEAD)
    finally:
        await mcp.__aexit__(None, None, None)


async def test_an_answer_about_nothing_to_record_gets_no_report(tmp_path: Path):
    s, _ = make(tmp_path, FakeLLM(turn("Six pillars.")))
    result = await s.ask("Which pillars does the Well-Architected Framework have?")
    assert result.answer == "Six pillars."
    assert result.recording == ""


# review of patch 34.1 ------------------------------------------------------------------------


async def test_a_claim_of_a_write_without_a_call_gets_the_report(tmp_path: Path):
    # finding 2: after "say so if you want one recorded" the reply has no word of recording,
    # and the model answers "Recorded." without calling the tool
    s, _llm, mcp = await _read_then(tmp_path, turn("Recorded as you asked."))
    try:
        result = await s.ask("Yes, go ahead.")
        assert result.answer == f"Recorded as you asked.\n\n{NOTHING}"
        assert result.recording == NOTHING
    finally:
        await mcp.__aexit__(None, None, None)


async def test_a_copy_of_the_header_written_by_the_model_is_renamed(tmp_path: Path):
    # finding 2: the block is in the history, so the model may write one of its own
    fake = (
        "Done.\n\nrecording, from the tool log (nothing else was recorded in this "
        "request):\n- REL09-BP01 on lakehouse-iceberg: saved"
    )
    s, _llm, mcp = await _read_then(tmp_path, turn(fake))
    try:
        result = await s.ask("Yes, go ahead.")
        assert result.answer == (
            "Done.\n\nRecording, in the model's words (nothing else was recorded in this "
            f"request):\n- REL09-BP01 on lakehouse-iceberg: saved\n\n{NOTHING}"
        )
        assert result.answer.count(HEAD) == 1
    finally:
        await mcp.__aexit__(None, None, None)


async def test_the_partial_result_of_the_code_is_not_read_as_a_claim(tmp_path: Path):
    # the partial result says "recorded in the findings registry: nothing" in the code's words
    s, _ = make(tmp_path, FakeLLM(RuntimeError("the model failed")))
    result = await s.ask("Which pillars does the Well-Architected Framework have?")
    assert result.stop == "error"
    assert "recorded in the findings registry" in result.answer
    assert HEAD not in result.answer and result.recording == ""


async def test_a_call_that_a_limit_cut_reaches_the_answer(tmp_path: Path):
    # finding 8: the loop keeps the call it did not run; the person must read it
    limits = CFG.limits.model_copy(update={"max_steps": 2})
    llm = FakeLLM(
        turn(tool_uses=[SEARCH]),
        turn("I am recording it now.", [RECORD], stop="tool_use"),
    )
    s, _ = make(tmp_path, llm, cfg=CFG.model_copy(update={"limits": limits}))
    result = await s.ask("Record REL09-BP01 for lakehouse-iceberg, severity high")
    assert result.stop == "max_steps" and s.store.findings() == []
    assert result.answer == (
        "I am recording it now.\n\n"
        "Recording, from the tool log (nothing else was recorded in this request):\n"
        "- REL09-BP01 on lakehouse-iceberg: not run: the request stopped (max_steps) "
        "before this call"
    )


async def test_a_request_that_died_still_counts_as_a_request(tmp_path: Path):
    # finding 10: a "no" closes its pillar for the rest of its request; a request that ended
    # in Ctrl-C must not make the next one "the same request"
    asked: list[str] = []
    s, _llm, mcp = await _read_then(
        tmp_path,
        turn(tool_uses=[SEARCH]),
        turn(tool_uses=[RECORD]),
        KeyboardInterrupt(),
        turn(tool_uses=[NEIGHBOUR]),
        turn("Asked again."),
        confirm=lambda p, _a: asked.append(p) and False,
    )
    try:
        with pytest.raises(KeyboardInterrupt):
            await s.ask("Record REL09-BP01 for lakehouse-iceberg, severity high")
        await s.ask("Record REL10-BP01 for lakehouse-iceberg")
        assert len(asked) == 2
    finally:
        await mcp.__aexit__(None, None, None)


async def test_a_reason_with_a_control_character_is_refused(tmp_path: Path):
    # review of patch 34.1, finding 1: the reason is shown in the report of a write
    s, _llm, mcp = await _read_then(tmp_path)
    try:
        said = s.reject("REL09-BP01", "ok\x1b[2K gone")
        assert said == "the reason must be one line without control characters"
        assert s.rejected_bp() == set()
    finally:
        await mcp.__aexit__(None, None, None)


async def test_rejection_void_on_new_hash(tmp_path: Path):
    s, _, mcp = await _read_then(tmp_path)
    try:
        s.reject("REL09-BP01", "copied nightly")
        changed = {**LAKEHOUSE, "name": "Lakehouse v2"}
        assert s.store.rejections("lakehouse-iceberg", canonical_hash(changed)) == []
        assert rejection_note(
            s.store.rejections("lakehouse-iceberg", canonical_hash(LAKEHOUSE))
        ).startswith("Rejected")
    finally:
        await mcp.__aexit__(None, None, None)


async def test_hash_ignores_updated_field():
    assert canonical_hash(LAKEHOUSE) == canonical_hash(
        {**LAKEHOUSE, "updated": "2027-01-01"}
    )


async def test_reject_resolves_open_finding(tmp_path: Path):
    s, _llm, mcp = await _read_then(
        tmp_path, turn(tool_uses=[SEARCH]), turn(tool_uses=[RECORD]), turn("recorded")
    )
    try:
        await s.ask("Record REL09-BP01")
        assert s.store.findings()[0].status == "open"
        s.reject("REL09-BP01", "copied nightly")
        row = s.store.findings()[0]
        assert row.status == "resolved"
        assert row.resolved_at is not None
    finally:
        await mcp.__aexit__(None, None, None)
