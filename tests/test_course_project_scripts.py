"""The two scripts of step 40 that the course project report cites: the end-to-end scenario
(`scripts/demo_scenario.py`) and the count of best-practice ids (`scripts/count_best_practices.py`).
No service, no model: the pieces that decide a number of the report."""

import json

import httpx

from scripts.count_best_practices import count
from scripts.demo_scenario import FINDING_HEAD, body_of, from_trace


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
