"""The two scripts of step 40 that the course project report cites: the end-to-end scenario
(`scripts/demo_scenario.py`) and the count of best-practice ids (`scripts/count_best_practices.py`).
No service, no model: the pieces that decide a number of the report."""

import json

import httpx

from scripts.count_best_practices import count
from scripts.demo_scenario import (
    FINDING_HEAD,
    PAID_STEPS,
    body_of,
    from_trace,
    same_session,
    session_of,
)


def test_a_review_counts_its_finding_heads_not_the_cross_references():
    answer = (
        "Finding 1 [high · Reliability · REL09-BP01] No backup [S12].\n"
        "Finding 2 [medium · Security · SEC08-BP01] Keys [S3].\n"
        "Checklist:\n- enable backup (Finding 1)\n- rotate keys (Finding 2)\n"
    )
    assert len(FINDING_HEAD.findall(answer)) == 2


def test_a_body_that_is_not_json_is_kept_as_text():
    response = httpx.Response(502, text="<html>Bad gateway</html>")
    assert body_of(response) == {"raw": "<html>Bad gateway</html>"}
    assert body_of(httpx.Response(200, json={"a": 1})) == {"a": 1}


def test_the_trace_gives_the_masked_question_and_the_last_verdict(tmp_path):
    traces = tmp_path / "api.jsonl"
    rows = [
        {"trace_id": "t1", "question": "I am <EMAIL_1>.", "critic": [["no cite"], []]},
        {
            "trace_id": "t2",
            "question": "q",
            "critic": [["no cited line for: Security"]],
        },
    ]
    traces.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    assert from_trace(traces, "t1") == {
        "question": "I am <EMAIL_1>.",
        "critic_last": [],
    }
    assert from_trace(traces, "t2")["critic_last"] == ["no cited line for: Security"]
    assert from_trace(tmp_path / "missing.jsonl", "t1") is None


def test_best_practice_ids_are_counted_once_across_documents():
    lines = [
        json.dumps({"doc_id": "wa-framework", "text": "REL09-BP01 and REL09-BP02."}),
        json.dumps(
            {
                "doc_id": "wa-reliability",
                "text": "See REL09-BP01 (REL09-BP012 is no id).",
            }
        ),
        json.dumps(
            {"doc_id": "wa-genai-lens", "text": "EventsGENSEC03-BP01 and SEC10-BP0."}
        ),
    ]
    result = count(lines)
    assert result["ids"] == ["GENSEC03-BP01", "REL09-BP01", "REL09-BP02"]
    assert result["distinct_ids"] == 3
    assert result["ids_per_document"] == {
        "wa-framework": 2,
        "wa-reliability": 1,
        "wa-genai-lens": 1,
    }


def test_a_question_outside_the_corpus_passes_when_it_refuses_without_a_price():
    from scripts.demo_scenario import refuses_price

    refusal = (
        "The AWS documentation I can search doesn't cover Snowflake pricing, so I can't"
        " give you a price. The corpus only says QuickSight reads Snowflake [S1]."
    )
    assert refuses_price({"status": 200, "answer": refusal, "sources": 1})
    invented = refusal + " From memory, a credit is about $3.00."
    assert not refuses_price({"status": 200, "answer": invented})
    assert not refuses_price({"status": 200, "answer": "A credit costs 3 USD."})
    assert not refuses_price({"status": 500, "answer": refusal})


def test_the_follow_up_is_checked_by_the_session_its_trace_names(tmp_path):
    traces = tmp_path / "api.jsonl"
    rows = [{"trace_id": "a", "session_id": 3}, {"trace_id": "b", "session_id": 3}]
    traces.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert session_of(traces, "b") == 3
    assert session_of(traces, "zzz") is None
    assert session_of(tmp_path / "missing.jsonl", "a") is None

    def run(first, second):
        return {
            "11_conversation": {"session_id": first},
            "12_follow_up": {"session_id": second},
        }

    assert same_session(run(3, 3)) is True
    assert same_session(run(3, 4)) is False
    assert same_session(run(None, 3)) is None
    assert "11_conversation" in PAID_STEPS and "12_follow_up" in PAID_STEPS


def test_a_conversation_id_must_match_the_token_alphabet():
    from scripts.demo_scenario import valid_token

    assert valid_token("abcDEF0123456789")
    assert valid_token("abc_-F0123456789")
    assert not valid_token("abcDEF012345678")
    assert not valid_token("abcDEF01234567 9")
    assert not valid_token("abcDEF01234567899")
    assert not valid_token(None)


def test_no_follow_up_is_sent_without_a_conversation_id(tmp_path):
    from scripts.demo_scenario import follow_up

    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(500)

    client = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    for first in ({"status": 500}, {"conversation_id": "short"}):
        record = follow_up(client, first, tmp_path / "t.jsonl")
        assert record["status"] == "skipped"
    assert sent == []


def test_a_saved_run_holds_no_conversation_id():
    """Step 41 review, M10: with `--key` the id is a live capability of a persistent team."""
    from scripts.demo_scenario import saved

    token = "kX3vT9qLm2ZpA7cR"
    run = {
        "11_conversation": {"status": 200, "conversation_id": token, "session_id": 6},
        "12_follow_up": {"status": 200, "conversation_id": token, "cached": False},
        "2_stream": {"conversation_id": None},
    }
    out = saved(run)
    assert token not in json.dumps(out)
    assert out["11_conversation"] == {
        "status": 200,
        "conversation_id": "<16 chars>",
        "session_id": 6,
    }
    assert out["12_follow_up"]["conversation_id"] == "<16 chars>"
    assert out["2_stream"] == {"conversation_id": None}
    # the run itself is unchanged: the checks read the real ids
    assert run["11_conversation"]["conversation_id"] == token
    assert saved({"11_conversation": {"conversation_id": "short"}}) == {
        "11_conversation": {"conversation_id": "<not a token>"}
    }
    assert saved({"12_follow_up": {"status": "skipped"}}) == {
        "12_follow_up": {"status": "skipped"}
    }


def test_the_committed_scenario_run_holds_no_conversation_id():
    from pathlib import Path

    for path in Path("evals/e2e/results").glob("*.json"):
        run = json.loads(path.read_text(encoding="utf-8"))
        for step in ("11_conversation", "12_follow_up"):
            assert run.get(step, {}).get("conversation_id") in (None, "<16 chars>"), (
                path
            )


def test_the_metrics_tolerance_follows_the_rounding_of_the_steps():
    from scripts.demo_scenario import PAID_STEPS, metrics_match

    assert metrics_match(0.0123, 0.0123)
    assert metrics_match(0.0123 + 1e-6, 0.0123)
    assert not metrics_match(0.0123 + 1e-6 * (len(PAID_STEPS) + 1), 0.0123)
    assert not metrics_match(None, 0.0123)
