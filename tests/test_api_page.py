"""The page (spec §14, Task 38.1): one static file, served only with the UI on, no key in it."""

import base64
import hashlib
import json
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import create_app
from tests.api_fixtures import KEYS, resources, settings

STATIC = Path(__file__).resolve().parent.parent / "src" / "api" / "static"
PAGE = STATIC / "index.html"
ARCHITECTURE_PAGE = STATIC / "architecture.html"  # patch 40.13: the form
# every static check holds for both pages: the path each is served at, and its file
PAGES = [("/", PAGE), ("/architecture", ARCHITECTURE_PAGE)]
both = pytest.mark.parametrize(("path", "page"), PAGES, ids=["main", "form"])
ROUTES = {  # the /v1 calls the page may make (spec §3)
    "/v1/ask/stream",
    "/v1/architectures",
    "/v1/architectures/",
    "/v1/reviews",
    "/v1/jobs/",
    "/v1/approvals",
    "/v1/approvals/",
    "/v1/stats",  # patch 40.18: the panel "Service since start"
}


@contextmanager
def client(tmp_path: Path, *, ui: bool, demo: bool = True, loading: bool = False):
    s = settings(tmp_path, demo=demo, UI_ENABLED="1" if ui else "")

    async def build(_settings):
        if loading:  # the index task has not finished: every /v1 call is 503 not_ready
            return resources(tmp_path, s, llm=object(), index=None)
        return resources(tmp_path, s, llm=object())

    with TestClient(create_app(s, build=build), raise_server_exceptions=False) as c:
        yield c


@both
def test_the_page_is_served_when_the_ui_is_on_and_404_when_off(tmp_path, path, page):
    with client(tmp_path, ui=True) as c:
        r = c.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "AWS Architecture Advisor" in r.text
    assert r.text == page.read_text(encoding="utf-8")
    with client(tmp_path, ui=False) as c:
        r = c.get(path)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


@both
def test_the_page_carries_a_content_security_policy(tmp_path, path, page):
    with client(tmp_path, ui=True) as c:
        headers = c.get(path).headers
    csp = headers["content-security-policy"]
    for directive in (
        "default-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ):
        assert directive in csp
    assert headers["x-content-type-options"] == "nosniff"


def _inline(tag: str, page: Path = PAGE) -> list[str]:
    return re.findall(
        rf"<{tag}>(.*?)</{tag}>", page.read_text(encoding="utf-8"), re.DOTALL
    )


def _sha256(text: str) -> str:
    return (
        "'sha256-"
        + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        + "'"
    )


@both
def test_the_policy_allows_exactly_the_inline_script_and_style_of_the_file(
    tmp_path, path, page
):
    # no 'unsafe-inline': a script or a style that is not the file's own would not run
    with client(tmp_path, ui=True) as c:
        csp = c.get(path).headers["content-security-policy"]
    assert "unsafe-inline" not in csp
    directives = {d.split()[0]: d for d in csp.split("; ")}
    for tag, directive in (("script", "script-src"), ("style", "style-src")):
        blocks = _inline(tag, page)
        assert len(blocks) == 1, f"one inline {tag} in the page"
        assert _sha256(blocks[0]) in directives[directive].split()


@both
def test_head_of_the_page_answers_like_get(tmp_path, path, page):
    with client(tmp_path, ui=True) as c:
        r = c.head(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")


@both
def test_the_page_needs_no_key_to_be_read(tmp_path, path, page):
    # a static file: it is served before any /v1 check, and with the index still loading
    with client(tmp_path, ui=True, demo=False, loading=True) as c:
        assert (
            c.get("/v1/architectures").status_code == 503
        )  # the index is still loading
        assert c.get(path).status_code == 200


@both
def test_the_page_holds_no_key_and_asks_for_none(path, page):
    html = page.read_text(encoding="utf-8")
    assert "X-API-Key" not in html and "k-demo" not in html
    for entry in KEYS.split(","):
        assert entry.split(":")[1] not in html


@both
def test_model_output_is_never_written_as_html(path, page):
    html = page.read_text(encoding="utf-8")
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "srcdoc",
        "createContextualFragment",
        "setHTMLUnsafe",
        "DOMParser",
        "new Function",
        ".setAttribute(",
    ):
        assert sink not in html


@both
def test_the_page_loads_nothing_from_another_origin(path, page):
    html = page.read_text(encoding="utf-8")
    assert not re.search(r"""(src|href)\s*=\s*["']?\s*(https?:)?//""", html)
    assert "@import" not in html and "url(" not in html


@both
def test_the_page_calls_only_the_service_routes(path, page):
    html = page.read_text(encoding="utf-8")
    called = set(re.findall(r"""["'`](/v1/[a-z/]*)""", html))
    assert called and called <= ROUTES


def test_the_page_has_a_follow_up_row_hidden_at_first():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="followup"' in html and 'id="send"' in html
    row = re.search(r'<div[^>]*id="followup-row"[^>]*>', html)
    assert row and "hidden" in row.group(0)  # shown only once a conversation exists


def test_the_page_sends_the_two_conversation_fields():
    html = PAGE.read_text(encoding="utf-8")
    assert "new_conversation" in html and "conversation_id" in html


@both
def test_the_page_still_writes_no_html_from_the_service(path, page):
    html = page.read_text(encoding="utf-8")
    assert "innerHTML" not in html and "insertAdjacentHTML" not in html
    assert " onclick=" not in html and "<script src" not in html


def test_a_review_click_sends_a_new_idempotency_key():
    # patch 40.4 (task 40.4.6): a fresh key per click, from random bytes (crypto.randomUUID needs
    # a secure context, and a host of ALLOWED_HOSTS may be served over plain http)
    html = PAGE.read_text(encoding="utf-8")
    review = html[html.index("async function review()") :]
    review = review[: review.index("\n}\n")]
    assert '"Idempotency-Key": idempotencyKey()' in review
    assert "crypto.getRandomValues(new Uint8Array(16))" in html
    assert "randomUUID(" not in html  # no call of it; the comment names it


def test_the_page_has_a_view_button_and_a_panel_hidden_at_first():
    # patch 40.12: the text of the selected architecture, from GET /v1/architectures/{id}
    html = PAGE.read_text(encoding="utf-8")
    assert '<button id="view">View</button>' in html
    panel = re.search(r'<div[^>]*id="arch"[^>]*>', html)
    assert panel and "hidden" in panel.group(0)
    assert (
        "`/v1/architectures/${encodeURIComponent(" in html
    )  # the id never raw in a path


def test_a_failed_view_has_its_own_error_line():
    # the shared #error line belongs to a run: `stream` reads it to tell whether an answer came,
    # and it sits under the results, far from the button (review of patch 40.12)
    html = PAGE.read_text(encoding="utf-8")
    assert re.search(r'<div[^>]*id="arch-error"[^>]*>', html)
    view = html[html.index("async function viewArchitecture(") :]
    view = view[: view.index("\n}\n")]
    assert 'showError(error, "arch-error")' in view
    assert "showError(error)" not in view
    assert (
        '$("arch-error").textContent = ""' in view
    )  # a new click takes the old error away


def test_an_answer_to_an_earlier_view_is_dropped_by_its_number():
    # by the request's number, not by the id: View A, select B, select A again is two requests
    # for A, and the first one's late failure must not close the panel of the second
    html = PAGE.read_text(encoding="utf-8")
    view = html[html.index("async function viewArchitecture(") :]
    view = view[: view.index("\n}\n")]
    assert "const mine = ++viewSeq;" in view
    assert (
        view.count("if (mine !== viewSeq) return;") == 2
    )  # the answer and the refusal
    hide = html[html.index("function hideArchitecture()") :]
    assert (
        "viewSeq += 1;" in hide[: hide.index("\n}\n")]
    )  # a Hide drops the answer on its way


def test_the_view_stays_usable_while_a_run_is_going():
    # reading the architecture next to a running review is the point: `busy` leaves it alone
    html = PAGE.read_text(encoding="utf-8")
    busy = html[html.index("function busy(on)") :]
    busy = busy[: busy.index("\n}\n")]
    assert '"view"' not in busy and '"review"' in busy


# the form of patch 40.13: add an architecture, or save a changed one ----------------------------


def _form() -> str:
    return ARCHITECTURE_PAGE.read_text(encoding="utf-8")


def _function(html: str, head: str) -> str:
    body = html[html.index(head) :]
    return body[: body.index("\n}\n")]


def test_a_turn_has_its_own_tools_line_as_its_last_line():
    # patch 40.14: the tools of a question stay under it. The shared #steps line was cleared by
    # the next follow-up, so a conversation showed the tools of its last turn only
    html = PAGE.read_text(encoding="utf-8")
    new_turn = _function(html, "function newTurn(")
    assert 'tools: el("div", "", "tools")' in new_turn
    assert "turn.meta, turn.tools);" in new_turn


def test_a_tool_call_is_written_to_its_turn_not_to_the_shared_line():
    html = PAGE.read_text(encoding="utf-8")
    handle = _function(html, "function handleEvent(")
    assert 'if (name === "step") usedTool(data.tool);' in handle
    used = _function(html, "function usedTool(")
    assert "turn.tools.textContent" in used and '$("steps")' not in used
    assert "step(" not in used  # nor through the helper that writes the shared line


def test_a_tool_called_again_is_counted_not_listed_again():
    # a review calls search_corpus six times: one entry with its count, in the order of the first call
    html = PAGE.read_text(encoding="utf-8")
    new_turn = _function(html, "function newTurn(")
    assert "used: new Map()" in new_turn
    used = _function(html, "function usedTool(")
    assert "turn.used.set(name, (turn.used.get(name) || 0) + 1);" in used
    assert "count > 1 ? `${tool} ×${count}` : tool" in used


def test_a_streamed_answer_without_a_tool_says_so_and_a_job_says_nothing():
    # a stream sends every tool call, so no `step` event means no tool (a cached answer, a
    # follow-up answered from the conversation); a job sends none, so its line stays empty
    html = PAGE.read_text(encoding="utf-8")
    handle = _function(html, "function handleEvent(")
    assert "if (!turn.used.size) turn.tools.textContent = data.cached" in handle
    # a cached answer called no tool now; the run that made it did, and the line says which case
    assert '? "tools: none (cached answer)" : "tools: none";' in handle
    assert "tools: none" not in _function(html, "function render(")
    assert "tools: none" not in _function(html, "async function review(")
    # nor the reader of the stream: after its loop a failed run would be told "none" as well
    assert "tools: none" not in _function(html, "async function stream(")


def test_a_run_that_failed_after_a_tool_call_says_so_on_its_tools_line():
    # review of patch 40.14: the next follow-up clears the error line, and the turn then read as
    # a question that used tools and got no answer, with nothing that says the run failed
    html = PAGE.read_text(encoding="utf-8")
    failed = _function(html, "function failedRun(")
    assert (
        "if (!turn.used.size || turn.failed) return;" in failed
    )  # once, and only with tools
    assert 'turn.tools.textContent += " (the run failed)";' in failed
    error = _function(html, "function handleEvent(")
    error = error[error.index('name === "error"') :]
    assert "failedRun();" in error  # the service's `error` event
    stream = _function(html, "async function stream(")
    broken = stream[stream.index("if (!finished) {") : stream.index("return finished")]
    assert "failedRun();" in broken  # the stream broke off without a `done`
    # a refusal before the stream has no turn of its own: `turn` is still the one before it
    assert "if (started && !finished) failedRun();" in stream[stream.index("catch (") :]
    assert stream.index("newTurn(question);") < stream.index("started = true;")


def test_tools_of_a_failed_run_under_a_cached_answer_are_named_as_such():
    # in an outage a run may call tools and fail, and the service then serves the stored answer
    # (`cached`): the tools on the line are not the ones that made the answer above them
    handle = _function(PAGE.read_text(encoding="utf-8"), "function handleEvent(")
    assert (
        'else if (data.cached) turn.tools.textContent += " (failed run; cached answer shown)";'
        in handle
    )


def test_the_count_under_an_answer_is_named_for_what_it_counts():
    # `usage.steps` counts the model calls of the run; next to a list of tools "2 steps" read
    # as two tools
    render = _function(PAGE.read_text(encoding="utf-8"), "function render(")
    assert "const calls = u.steps ?? 0;" in render
    assert '`${calls} model call${calls === 1 ? "" : "s"}`' in render  # "1 model call"
    assert "steps`" not in render


def test_the_form_page_sends_a_put_and_never_submits():
    html = _form()
    assert 'method: "PUT"' in html
    assert (
        "`/v1/architectures/${encodeURIComponent(" in html
    )  # the id never raw in a path
    assert "<form" not in html  # form-action 'none': the body goes by fetch


def test_the_form_page_has_the_fields_of_the_body():
    html = _form()
    for field in (
        "arch-id",
        "region",
        "name",
        "description",
        "rpo",
        "rto",
        "availability",
        "budget",
        "components",
        "add-component",
        "save",
        "note",
        "form-error",
        "back",
    ):
        assert f'id="{field}"' in html, field


def test_the_form_page_returns_to_the_main_page_with_the_id():
    save = _function(_form(), "async function save()")
    assert 'location.assign("/?architecture=" + encodeURIComponent(' in save
    assert 'showError(error, "form-error")' in save


def test_the_form_page_starts_no_review():
    assert "/v1/reviews" not in _form()  # a paid run stays behind its own click


def test_the_form_page_reads_settings_in_its_own_function():
    html = _form()
    parse = _function(html, "function parseSettings(text)")
    for rule in (
        '"true"',
        '"false"',
        "/^-?\\d+$/",
        "/^-?\\d+\\.\\d+$/",
        'indexOf(":")',
    ):
        assert rule in parse, rule
    assert "function formatSettings(settings)" in html


def test_a_422_names_its_field_on_the_form():
    # FastAPI's body: detail[].loc ["body", "components", 0, ...]; the form prints it without "body"
    html = _form()
    assert '.filter((part) => part !== "body").join(".")' in html


def test_the_main_page_links_to_the_form():
    html = PAGE.read_text(encoding="utf-8")
    assert '<a id="new" href="/architecture">New</a>' in html
    assert '<button id="edit">Edit</button>' in html
    assert '"/architecture?id=" + encodeURIComponent(' in html


def test_the_main_page_selects_only_an_id_of_its_list():  # Review Focus 5
    html = PAGE.read_text(encoding="utf-8")
    load = _function(html, "async function loadArchitectures()")
    assert 'new URLSearchParams(location.search).get("architecture")' in load
    assert "select.value = " in load and ".some(" in load  # only an id an option has


def test_edit_and_new_stay_usable_while_a_run_is_going():
    html = PAGE.read_text(encoding="utf-8")
    busy = _function(html, "function busy(on)")
    assert '"edit"' not in busy and '"new"' not in busy


@pytest.mark.skipif(
    shutil.which("node") is None, reason="node runs the form's own function"
)
@pytest.mark.parametrize(
    "line, value",
    [
        ("shards: 4", 4),
        ("ratio: 2.5", 2.5),
        ("on: true", True),
        ("account: 012345678901", "012345678901"),  # a leading zero is no number
        ("big: 12345678901234567890", "12345678901234567890"),  # past a safe integer
        ("version: 1.10", "1.10"),  # a number would print 1.1
        ("zero: 0", 0),
        ("minus: -3", -3),
    ],
)
def test_the_form_changes_no_typed_value(line, value):
    # final review, 09.12: Number("012345678901") silently dropped the zero of an account id
    parse = _function(_form(), "function parseSettings(text)") + "\n}\n"
    script = (
        parse
        + "process.stdout.write(JSON.stringify(parseSettings(process.argv[1]).settings));"
    )
    out = subprocess.run(
        ["node", "-e", script, line], capture_output=True, text=True, check=True
    )
    assert list(json.loads(out.stdout).values()) == [value]


def test_new_and_a_copy_ask_the_service_for_a_new_id():
    # final review, 09.12: New over an existing added id replaced it without a word
    save = _function(_form(), "async function save()")
    assert '"If-None-Match": "*"' in save
    assert "readOnly" in save  # only an unlocked id asks for a new one


# --- patch 40.15: a result survives a reload of the tab, and can be saved as a file --------------

node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node runs the page's own function"
)
URL = "https://docs.aws.amazon.com/reliability.pdf"
KEPT_TURN = {
    "question": "How to back up a data lake?",
    "result": {
        "answer": "Turn on **versioning** [S1].",
        "sources": [
            {
                "label": "S1",
                "title": "Reliability Pillar",
                "section": "Back up data",
                "url": URL,
            },
            {
                "label": "S2",
                "title": "No section",
                "section": "",
                "url": "javascript:alert(1)",
            },
        ],
    },
    "meta": "cost $0.0021 · 2 model calls · trace 2d6f7ae9…",
    "tools": "tools: search_corpus ×2",
}


def _run(heads: str | tuple[str, ...], call: str, *arguments: str) -> str:
    """Run functions of the main page under node; `call` reads its input from process.argv."""
    html = PAGE.read_text(encoding="utf-8")
    heads = (heads,) if isinstance(heads, str) else heads
    script = "".join(_function(html, head) + "\n}\n" for head in heads) + call
    out = subprocess.run(
        ["node", "-e", script, *arguments], capture_output=True, text=True, check=True
    )
    return out.stdout


@node
def test_the_file_of_a_result_holds_what_the_page_shows_under_it():
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([KEPT_TURN]),
    )
    lines = text.splitlines()
    assert lines[0] == "# AWS Architecture Advisor"
    assert "## How to back up a data lake?" in lines
    assert "Turn on **versioning** [S1]." in lines
    assert "- S1 Reliability Pillar › Back up data — " + URL in lines
    assert KEPT_TURN["meta"] in lines and KEPT_TURN["tools"] in lines
    # a label of their own: without it Markdown joins the sources to a list the answer ends with
    assert (
        lines.index("Sources:")
        == lines.index("- S1 Reliability Pillar › Back up data — " + URL) - 2
    )


@node
def test_the_file_of_a_turn_without_a_tools_line_has_no_empty_place_for_it():
    # a review job names no tools: its turn has an empty tools line, and the file ends at the cost
    job = {**KEPT_TURN, "question": "Review of my-arch", "tools": ""}
    job["result"] = {"answer": "Six findings."}
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([job]),
    )
    assert text == "\n".join(
        [
            "# AWS Architecture Advisor",
            "",
            "## Review of my-arch",
            "",
            "Six findings.",
            "",
            KEPT_TURN["meta"],
            "",
        ]
    )


@node
def test_a_line_break_in_a_question_or_a_source_stays_on_its_line_of_the_file():
    # a heading and a list item are one line each: a break in a title would start a new block
    # (a heading, a list) under the name of a source. The answer is the model's Markdown, as it is
    broken = {
        "question": "How to back up\na data lake?",
        "result": {
            "answer": "Line one.\nLine two.",
            "sources": [
                {
                    "label": "S1\n",
                    "title": "Reliability\r\n# Pillar",
                    "section": "Back up\n- data",
                    "url": URL + "\n# x",
                }
            ],
        },
        "meta": "m",
        "tools": "",
    }
    lines = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([broken]),
    ).split("\n")
    assert "## How to back up a data lake?" in lines
    assert "- S1 Reliability # Pillar › Back up - data — " + URL + " # x" in lines
    assert "Line one." in lines and "Line two." in lines
    assert not [
        line for line in lines if line.startswith(("# x", "# Pillar", "- data"))
    ]


@node
def test_a_heading_of_the_file_has_no_bare_carriage_return_and_no_space_at_its_ends():
    # a lone CR ends a line in Markdown as a line feed does; a break at an end leaves no space
    odd = {**KEPT_TURN, "question": "\nHow to back up\ra data lake?\n"}
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([odd]),
    )
    assert "\r" not in text
    assert text.split("\n")[2] == "## How to back up a data lake?"


@node
@pytest.mark.parametrize(
    ("trace", "name"),
    [
        ("2d6f7ae9ab4e47de8ae01ac29210b802", "advisor-2d6f7ae9.md"),
        ("../../etc/passwd", "advisor-etcpassw.md"),  # a name, never a path
        ("", "advisor-result.md"),
        (None, "advisor-result.md"),
    ],
)
def test_the_file_is_named_after_the_trace_of_the_last_turn(trace, name):
    first = {**KEPT_TURN, "result": {"answer": "a", "trace_id": "ffffffffffff"}}
    last = {**KEPT_TURN, "result": {"answer": "a", "trace_id": trace}}
    out = _run(
        "function fileName(turns)",
        "process.stdout.write(fileName(JSON.parse(process.argv[1])));",
        json.dumps([first, last]),
    )
    assert out == name


@node
def test_the_file_of_an_answer_without_sources_has_no_sources_label():
    bare = {**KEPT_TURN, "result": {"answer": "No source was needed."}}
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([bare]),
    )
    assert "Sources:" not in text and "No source was needed." in text.splitlines()


@node
def test_the_file_names_a_source_without_an_https_address_and_leaves_the_address_out():
    # the page gives a link only to an https address (render); the file follows the same rule
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([KEPT_TURN]),
    )
    assert "- S2 No section" in text.splitlines()
    assert "javascript:" not in text


@node
def test_the_file_holds_every_turn_of_a_conversation_in_its_order():
    second = {**KEPT_TURN, "question": "And across regions?", "tools": "tools: none"}
    text = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([KEPT_TURN, second]),
    )
    assert text.index("## How to back up a data lake?") < text.index(
        "## And across regions?"
    )
    assert text.count("Turn on **versioning** [S1].") == 2


@node
def test_what_the_tab_kept_is_read_back_as_it_was_written():
    stored = json.dumps(
        {"turns": [KEPT_TURN], "steps": "▸ job 2c9dd020… done", "open": True}
    )
    out = _run(
        "function readKept(text)",
        "process.stdout.write(JSON.stringify(readKept(process.argv[1])));",
        stored,
    )
    assert json.loads(out) == json.loads(stored)


@node
@pytest.mark.parametrize(
    "stored",
    [
        "",
        "not json",
        "null",
        "[1]",
        '{"turns": []}',
        '{"turns": "x"}',
        '{"turns": [null]}',
        '{"turns": [{"question": "q", "meta": "", "tools": ""}]}',  # no result
        '{"turns": [{"question": "q", "result": {"answer": 5}, "meta": "", "tools": ""}]}',
        '{"turns": [{"question": 1, "result": {"answer": "a"}, "meta": "", "tools": ""}]}',
        '{"turns": [{"question": "q", "result": {"answer": "a"}, "tools": ""}]}',  # no meta
        (
            '{"turns": [{"question": "q", "result": {"answer": "a", "sources": "x"},'
            ' "meta": "", "tools": ""}]}'
        ),
        (
            '{"turns": [{"question": "q", "result": {"answer": "a", "sources": [null]},'
            ' "meta": "", "tools": ""}]}'
        ),
        (
            '{"turns": [{"question": "q", "result": {"answer": "a", "sources": [5]},'
            ' "meta": "", "tools": ""}]}'
        ),
        '{"turns": [{"question": "q", "result": {"answer": "a"}, "meta": ""}]}',  # no tools
    ],
)
def test_a_kept_result_the_page_cannot_draw_is_not_read(stored):
    out = _run(
        "function readKept(text)",
        "process.stdout.write(JSON.stringify(readKept(process.argv[1])));",
        stored,
    )
    assert out == "null"


@node
@pytest.mark.parametrize(
    ("extra", "steps", "is_open"),
    [
        ({}, "", False),  # an older page wrote neither
        ({"steps": 5, "open": "yes"}, "", False),
        ({"steps": "▸ job done", "open": 1}, "▸ job done", False),
        ({"steps": "▸ job done", "open": True}, "▸ job done", True),
    ],
)
def test_a_kept_result_without_its_line_or_its_state_reads_as_none_and_ended(
    extra, steps, is_open
):
    # the follow-up row comes back only for a conversation the tab itself marked as open
    out = _run(
        "function readKept(text)",
        "process.stdout.write(JSON.stringify(readKept(process.argv[1])));",
        json.dumps({"turns": [KEPT_TURN], **extra}),
    )
    assert json.loads(out) == {"turns": [KEPT_TURN], "steps": steps, "open": is_open}


NAME = "advisor.result.v1"
# `saveKept` with the page around it replaced: argv is the kept turns, the conversation id, and
# what the storage does ("full": setItem throws; "off": every call throws)
SAVE = """
const KEEP = "advisor.result.v1";
const mode = process.argv[3];
const nodes = {};
const $ = (id) => (nodes[id] ??= { textContent: "", hidden: null });
let kept = JSON.parse(process.argv[1]);
let conversationId = process.argv[2] || null;
const calls = [];
const sessionStorage = {
  setItem(name, text) {
    if (mode) throw new Error("quota");
    calls.push(["set", name, JSON.parse(text)]);
  },
  removeItem(name) {
    if (mode === "off") throw new Error("denied");
    calls.push(["remove", name]);
  },
};
$("steps").textContent = "▸ review of my-arch: job 2c9dd020… done";
saveKept();
process.stdout.write(JSON.stringify({ calls, hidden: $("keep-row").hidden }));
"""


def _saved(kept: list, conversation: str = "", mode: str = "") -> dict:
    return json.loads(
        _run("function saveKept()", SAVE, json.dumps(kept), conversation, mode)
    )


@node
@pytest.mark.parametrize(("conversation", "is_open"), [("c1", True), ("", False)])
def test_the_tab_keeps_the_turns_the_shared_line_and_whether_the_conversation_is_open(
    conversation, is_open
):
    out = _saved([KEPT_TURN], conversation)
    stored = {
        "turns": [KEPT_TURN],
        "steps": "▸ review of my-arch: job 2c9dd020… done",
        "open": is_open,
    }
    assert out == {"calls": [["set", NAME, stored]], "hidden": False}


@node
def test_with_no_turn_on_the_page_the_tab_keeps_nothing():
    assert _saved([]) == {"calls": [["remove", NAME]], "hidden": True}


@node
def test_a_storage_that_is_full_does_not_keep_an_older_result():
    # the write that failed leaves the earlier value: a reload would show a page that is gone
    out = _saved([KEPT_TURN], "c1", "full")
    # the row stays: Download reads the page's own turns, not the storage
    assert out == {"calls": [["remove", NAME]], "hidden": False}


@node
def test_a_storage_that_refuses_every_call_leaves_the_page_working():
    # a private mode: `check=True` of the run is the assertion that nothing was thrown
    assert _saved([KEPT_TURN], "c1", "off") == {"calls": [], "hidden": False}


# `restore` with the page around it replaced: argv is the stored text and a mode ("off": the
# storage throws; "broken": drawing throws)
RESTORE = """
const KEEP = "advisor.result.v1";
const mode = process.argv[2];
const nodes = {};
const $ = (id) => (nodes[id] ??= { textContent: "" });
let kept = [], turn = null, asked = null;
const calls = [], drawn = [];
const sessionStorage = { getItem(name) {
  if (mode === "off") throw new Error("denied");
  asked = name;
  return process.argv[1];
} };
function newTurn(question) {
  turn = { question, tools: { textContent: "" } };
  drawn.push(turn);
}
function render(result, live) {
  if (mode === "broken") throw new Error("no such element");
  turn.answer = result.answer; turn.live = live;
}
function endConversation() { calls.push("end"); }
function saveKept() { calls.push("save " + kept.length); }
function clearResult() { calls.push("clear"); }
restore();
process.stdout.write(JSON.stringify({
  asked, kept, calls, steps: $("steps").textContent,
  drawn: drawn.map((t) => [t.question, t.answer, t.live, t.tools.textContent]),
}));
"""


def _restored(stored: str, mode: str = "") -> dict:
    heads = ("function readKept(text)", "function restore()")
    return json.loads(_run(heads, RESTORE, stored, mode))


@node
def test_a_reload_draws_every_kept_turn_with_its_tools_line_and_the_shared_line():
    second = {**KEPT_TURN, "question": "And across regions?", "tools": "tools: none"}
    line = "▸ approval #1: approved"
    out = _restored(
        json.dumps({"turns": [KEPT_TURN, second], "steps": line, "open": True})
    )
    answer = KEPT_TURN["result"]["answer"]
    assert out["asked"] == NAME
    # `false`: a kept result does not make the page read the approvals once more
    assert out["drawn"] == [
        [KEPT_TURN["question"], answer, False, KEPT_TURN["tools"]],
        ["And across regions?", answer, False, "tools: none"],
    ]
    assert out["steps"] == line
    # the page holds the turns again: Download has them, the next follow-up is saved after them
    assert out["kept"] == [KEPT_TURN, second]
    assert out["calls"] == ["save 2"]


@node
def test_a_reload_of_an_ended_conversation_ends_it_again_and_saves_once():
    out = _restored(json.dumps({"turns": [KEPT_TURN], "steps": "", "open": False}))
    assert out["kept"] == [KEPT_TURN]
    # `endConversation` saves (test_a_new_question_or_review_drops_what_was_kept)
    assert out["calls"] == ["end"]


@node
@pytest.mark.parametrize(
    ("stored", "mode"), [("not json", ""), ('{"turns": []}', ""), ("{}", "off")]
)
def test_a_kept_result_the_page_cannot_read_is_dropped_from_the_tab(stored, mode):
    # else the tab holds what the page does not show, until the next question
    out = _restored(stored, mode)
    assert out["drawn"] == [] and out["kept"] == []
    assert out["calls"] == ["save 0"]  # with no turn held, `saveKept` removes the entry


@node
def test_a_kept_result_that_fails_to_draw_leaves_an_empty_page():
    stored = json.dumps({"turns": [KEPT_TURN], "steps": "", "open": True})
    assert _restored(stored, "broken")["calls"] == ["clear"]


# `handleEvent` with the page around it replaced: argv is a list of [name, data] events; the
# output is the tools line as it stood each time a turn was kept
EVENTS = """
let turn = { used: new Map(), tools: { textContent: "" }, answer: { textContent: "" } };
const seen = [];
class ServiceError {}
function render() {}
function failedRun() {}
function showError() {}
function usedTool(name) { turn.used.set(name, 1); turn.tools.textContent = "tools: " + name; }
function keepTurn() { seen.push(turn.tools.textContent); }
for (const [name, data] of JSON.parse(process.argv[1])) handleEvent(name, data);
process.stdout.write(JSON.stringify(seen));
"""
STEP = ["step", {"tool": "search_corpus"}]


@node
@pytest.mark.parametrize(
    ("events", "seen"),
    [
        ([["done", {}]], ["tools: none"]),
        ([["done", {"cached": True}]], ["tools: none (cached answer)"]),
        ([STEP, ["done", {}]], ["tools: search_corpus"]),
        (
            [STEP, ["done", {"cached": True}]],
            ["tools: search_corpus (failed run; cached answer shown)"],
        ),
        ([STEP, ["error", {"code": "model_unavailable", "message": "m"}]], []),
    ],
)
def test_a_turn_is_kept_after_its_tools_line_is_final_and_not_when_the_run_failed(
    events, seen
):
    out = _run("function handleEvent(name, data)", EVENTS, json.dumps(events))
    assert json.loads(out) == seen


@node
def test_a_follow_up_saves_the_cleared_shared_line_before_it_asks():
    # else a follow-up that fails leaves the old line in the tab, and a reload brings it back
    script = """
const nodes = {};
const $ = (id) => (nodes[id] ??= { textContent: "", value: "" });
let running = false, conversationId = "c1";
const order = [];
$("followup").value = "and across regions?";
$("steps").textContent = "▸ approval #1: approved";
function saveKept() { order.push("save:" + $("steps").textContent); }
async function stream() { order.push("stream"); return false; }
send().then(() => process.stdout.write(JSON.stringify(order)));
"""
    # patch 40.25: `send` asks `scope` and `asked` for the architecture; the box is off here
    heads = (
        "function scope()",
        "function asked(question, id)",
        "async function send()",
    )
    assert json.loads(_run(heads, script)) == ["save:", "stream"]


DECISION_HEADS = (
    "function decisionDetails(a)",
    "function decisionLine(id, a)",
    "async function decide(id, decision, reason, buttons)",
)


# patch 40.21: the line says what the decision did (the finding written, the reason given); it
# said "approval #3: approved (recorded)" and, for a rejection, "rejected (rejected)"
@node
@pytest.mark.parametrize(
    ("answer", "line"),
    [
        (
            {"status": "approved", "outcome": "recorded", "finding_id": 7},
            "approval #3: approved — finding #7 (recorded)",
        ),
        (
            {"status": "approved", "outcome": "already_open", "finding_id": 7},
            "approval #3: approved — finding #7 (already open)",
        ),
        (
            {"status": "rejected", "outcome": "rejected", "reason": "rebuilt daily"},
            "approval #3: rejected — reason: “rebuilt daily”",
        ),
    ],
)
def test_the_outcome_of_a_decision_is_kept_with_the_turns_it_stands_under(answer, line):
    script = """
const nodes = {};
const $ = (id) => (nodes[id] ??= { textContent: "" });
const order = [];
async function call() { return JSON.parse(process.argv[1]); }
function step(text) { order.push(text); }
function saveKept() { order.push("save"); }
function loadApprovals() { order.push("load"); }
function showError() { order.push("error"); }
decide(3, "approve", undefined, []).then(() => process.stdout.write(JSON.stringify(order)));
"""
    out = _run(DECISION_HEADS, script, json.dumps(answer))
    assert json.loads(out) == [line, "save", "load"]


def test_a_result_is_kept_in_the_tab_and_nowhere_longer():
    # an answer can hold the asker's own values, put back at the output (ADR-0019): they go to
    # the tab's storage, which ends with the tab's session, never to the one that has no end
    html = PAGE.read_text(encoding="utf-8")
    assert "localStorage" not in html and "document.cookie" not in html
    save = _function(html, "function saveKept()")
    assert "sessionStorage.setItem(KEEP, JSON.stringify(" in save
    assert "sessionStorage.removeItem(KEEP)" in save  # nothing shown: nothing kept


def test_only_a_turn_with_an_answer_is_kept():
    html = PAGE.read_text(encoding="utf-8")
    handle = _function(html, "function handleEvent(")
    done, error = handle.split('} else if (name === "error") {')
    assert "keepTurn(data);" in done and "keepTurn(" not in error
    assert "render(now.result); keepTurn(now.result);" in _function(
        html, "async function review("
    )
    assert "keepTurn(" not in _function(
        html, "async function stream("
    )  # a broken stream keeps none
    keep = _function(html, "function keepTurn(")
    # the two lines under the answer are kept as shown: the tools line is not in the result
    assert (
        "meta: turn.meta.textContent" in keep
        and "tools: turn.tools.textContent" in keep
    )


def test_a_new_question_or_review_drops_what_was_kept():
    html = PAGE.read_text(encoding="utf-8")
    clear = _function(html, "function clearResult()")
    assert "kept = [];" in clear
    assert clear.index("kept = [];") < clear.index("endConversation();")
    assert "saveKept();" in _function(html, "function endConversation()")


def test_the_kept_result_is_drawn_at_load_by_the_function_that_draws_a_new_one():
    # one way to the page for a result: textContent and the https check of `render`
    html = PAGE.read_text(encoding="utf-8")
    restore = _function(html, "function restore()")
    assert "readKept(sessionStorage.getItem(KEEP))" in restore
    assert "newTurn(t.question);" in restore and "render(t.result, false);" in restore
    assert "restore();\nloadArchitectures();" in html


def test_a_restored_result_asks_the_service_nothing():
    # `render` reloads the approvals when a new answer queued one; a reload of the page reads
    # them once at its end, not once more per kept turn
    html = PAGE.read_text(encoding="utf-8")
    render = _function(html, "function render(result, live = true)")
    assert (
        "if (live && (result.pending_approvals || []).length) loadApprovals();"
        in render
    )
    restore = _function(html, "function restore()")
    assert "call(" not in restore and "fetch(" not in restore


def test_a_conversation_that_ended_stays_ended_after_a_reload():
    html = PAGE.read_text(encoding="utf-8")
    assert "open: conversationId !== null" in _function(html, "function saveKept()")
    assert "if (!state.open) endConversation();" in _function(
        html, "function restore()"
    )


def test_the_page_has_a_download_button_hidden_until_a_result_is_kept():
    html = PAGE.read_text(encoding="utf-8")
    assert re.search(
        r'<div id="keep-row" class="row" hidden>\s*<button id="download">', html
    )
    assert '$("keep-row").hidden = !kept.length;' in _function(
        html, "function saveKept()"
    )
    assert '$("download").addEventListener("click", download);' in html


def test_the_download_is_made_in_the_browser_and_stays_usable_during_a_run():
    html = PAGE.read_text(encoding="utf-8")
    download = _function(html, "function download()")
    assert "new Blob([markdown(kept)]" in download
    assert "link.download = fileName(kept);" in download
    assert "URL.revokeObjectURL(" in download
    assert (
        "call(" not in download and "fetch(" not in download
    )  # no request: the page has it
    assert '"download"' not in _function(html, "function busy(on)")


# --- patch 40.18: the stages of a request under its answer, and the service's counters -----------

STAGES = [
    {"name": "rate_limit", "ms": 1},
    {"name": "model", "ms": 3000},
    {"name": "rerank", "ms": 3600},
    {"name": "retrieve", "ms": 525},
    {"name": "total", "ms": 7400},
]
STAGE_HEADS = ("function duration(ms)", "function stageRows(result)")
STATS = {
    "efficiency": {
        "spend_usd": 0.021853,
        "avg_cost_usd": 0.001987,
        "cache_hit_rate": 0.6667,
        "tokens_in": 10946,
        "tokens_out": 812,
    },
    "speed": {
        "p50": {"s": 0.05, "over": False},
        "p95": {"s": 300, "over": True},
        "avg_ttft_s": 2.4,
        "avg_model_s": 2.4,
        "avg_embed_s": 0.021,
        "avg_retrieve_s": 0.5,
        "avg_rerank_s": 3.6,
    },
    "reliability": {
        "requests": 12,
        "answered": 11,
        "server_failures": 0,
        "provider_errors": 1,
        "model_retries": 2,
        "degraded": {"cached": 1},
        "circuit": "closed",
        "stops": {"answer": 10, "max_steps": 1},
        "not_found": 1,
    },
    "limits": {
        "guardrail_blocks": 1,
        "rejections": {},
        "budget_used_share": 0.04,
        "budget_used_share_total": None,
        "runs_running": 1,
        "runs_waiting": 0,
        "jobs_queued": 0,
        "jobs_running": 1,
    },
}


def _stage_rows(result: dict) -> dict:
    return json.loads(
        _run(
            STAGE_HEADS,
            "process.stdout.write(JSON.stringify(stageRows(JSON.parse(process.argv[1]))));",
            json.dumps(result),
        )
    )


def _groups(stats: dict) -> dict:
    out = _run(
        ("function duration(ms)", "function statsGroups(stats)"),
        "process.stdout.write(JSON.stringify(statsGroups(JSON.parse(process.argv[1]))));",
        json.dumps(stats),
    )
    return {title: dict(rows) for title, rows in json.loads(out)}


@node
def test_the_stages_are_drawn_slowest_first_with_the_total_apart():
    out = _stage_rows({"stages": STAGES})
    assert out["total"] == 7400
    assert [r["name"] for r in out["rows"]] == [
        "rerank",
        "model",
        "retrieve",
        "rate_limit",
    ]
    # a bar is as long as the stage's share of the slowest one
    assert out["rows"][0]["share"] == 1
    assert out["rows"][1]["share"] == pytest.approx(3000 / 3600)


@node
@pytest.mark.parametrize(
    "result",
    [
        {},  # a job stored before the patch, a turn kept by an older page
        {"stages": "model"},
        {"stages": [None, {"name": 7, "ms": 1}, {"name": "x", "ms": "1"}]},
        {"stages": [{"name": "x", "ms": -1}, {"name": "y"}]},
    ],
)
def test_stages_of_another_shape_draw_nothing(result):
    assert _stage_rows(result) == {"rows": [], "total": None}


@node
def test_a_request_of_zero_milliseconds_has_bars_of_no_length():
    out = _stage_rows({"stages": [{"name": "cache", "ms": 0}]})
    assert out["rows"] == [{"name": "cache", "ms": 0, "share": 0}]


@node
@pytest.mark.parametrize(
    ("ms", "text"),
    [
        (0, "0 ms"),
        (29.4, "29 ms"),
        (999, "999 ms"),
        (999.6, "1.0 s"),  # rounded first: never "1000 ms" (review of patch 40.18, M7)
        (1000, "1.0 s"),
        (3649, "3.6 s"),
    ],
)
def test_a_duration_is_milliseconds_below_a_second(ms, text):
    out = _run(
        "function duration(ms)",
        "process.stdout.write(duration(Number(process.argv[1])));",
        str(ms),
    )
    assert out == text


@node
def test_the_stages_as_one_line_for_the_file():
    line = _run(
        (*STAGE_HEADS, "function stageLine(result)"),
        "process.stdout.write(stageLine(JSON.parse(process.argv[1])));",
        json.dumps({"stages": STAGES}),
    )
    assert line == (
        "time: rerank 3.6 s · model 3.0 s · retrieve 525 ms · rate_limit 1 ms"
        " · total 7.4 s"
    )
    none = _run(
        (*STAGE_HEADS, "function stageLine(result)"),
        "process.stdout.write(stageLine(JSON.parse(process.argv[1])));",
        json.dumps({}),
    )
    assert none == ""


@node
def test_the_file_of_a_result_has_its_stages_between_the_cost_and_the_tools():
    timed = {**KEPT_TURN, "time": "time: model 3.0 s · total 3.1 s"}
    lines = _run(
        "function markdown(turns)",
        "process.stdout.write(markdown(JSON.parse(process.argv[1])));",
        json.dumps([timed, KEPT_TURN]),  # the second was kept before the patch: no line
    ).splitlines()
    assert lines.count(timed["time"]) == 1
    at = lines.index(timed["time"])
    assert lines.index(KEPT_TURN["meta"]) < at < lines.index(KEPT_TURN["tools"])


def test_a_turn_draws_its_stages_as_text_and_keeps_them_for_the_file():
    html = PAGE.read_text(encoding="utf-8")
    assert "drawStages(result);" in _function(
        html, "function render(result, live = true)"
    )
    new_turn = _function(html, "function newTurn(")
    # hidden until a result names stages; the tools line stays the last of the turn (40.14)
    assert "turn.stages.hidden = true;" in new_turn
    assert "turn.sources, turn.stages, turn.meta, turn.tools);" in new_turn
    draw = _function(html, "function drawStages(result)")
    assert "box.hidden = !rows.length;" in draw
    assert "bar.style.width" in draw  # the style object: the policy has no inline style
    assert "time: stageLine(result)" in _function(html, "function keepTurn(result)")


@node
def test_a_kept_turn_may_lack_its_stage_line_but_not_hold_another_type():
    read = "process.stdout.write(JSON.stringify(readKept(process.argv[1])));"
    old = json.dumps({"turns": [KEPT_TURN]})
    assert json.loads(_run("function readKept(text)", read, old)) is not None
    odd = json.dumps({"turns": [{**KEPT_TURN, "time": 7}]})
    assert json.loads(_run("function readKept(text)", read, odd)) is None


@node
def test_the_panel_of_the_service_reads_every_number_of_the_stats():
    groups = _groups(STATS)
    assert list(groups) == ["Efficiency", "Speed", "Reliability", "Safety and limits"]
    assert groups["Efficiency"] == {
        "Spend since start": "$0.0219",
        "Avg cost per answer": "$0.0020",
        "Cache hit rate (questions)": "67%",
        "Tokens in / out": "10,946 / 812",
    }
    speed = groups["Speed"]
    # a quantile is the bound of its bucket: "at most", and "more than" past the last one
    assert speed["Latency p50 / p95"] == "≤ 50 ms / > 300.0 s"
    assert speed["Avg time to first token"] == "2.4 s"
    assert speed["Avg search: embed / retrieve / rerank"] == "21 ms / 500 ms / 3.6 s"
    reliability = groups["Reliability"]
    assert reliability["Answered (200)"] == "92% of 12"
    assert reliability["Degraded answers"] == "cached 1"
    assert reliability["Answers by stop"] == "answer 10 · max_steps 1"
    assert reliability["Circuit breaker"] == "closed"
    limits = groups["Safety and limits"]
    assert limits["Refused by a limit"] == "0"
    assert limits["Daily budget used: this key / all keys"] == "4% / —"
    assert limits["Runs: running / waiting"] == "1 / 0"


@node
def test_a_number_that_does_not_exist_yet_is_a_dash_not_a_zero():
    empty = json.loads(json.dumps(STATS))
    empty["efficiency"].update(avg_cost_usd=None, cache_hit_rate=None)
    empty["speed"] = dict.fromkeys(STATS["speed"])
    empty["reliability"].update(requests=0, answered=0)
    groups = _groups(empty)
    assert groups["Efficiency"]["Avg cost per answer"] == "—"
    assert groups["Efficiency"]["Cache hit rate (questions)"] == "—"
    assert groups["Speed"]["Latency p50 / p95"] == "— / —"
    assert groups["Speed"]["Avg model call"] == "—"
    assert groups["Reliability"]["Answered (200)"] == "—"


def test_the_stats_are_read_at_load_after_a_run_and_on_refresh_never_on_a_timer():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="stats-body"' in html and 'id="refresh"' in html
    assert '$("refresh").addEventListener("click", loadStats);' in html
    assert "loadApprovals();\nloadStats();\n</script>" in html
    for run in ("async function stream(question, body)", "async function review()"):
        assert "loadStats();" in _function(html, run)
    # the service counts a request before its last event: there is nothing to wait for
    assert "STATS_DELAY_MS" not in html
    assert "setInterval" not in html
    load = _function(html, "async function loadStats()")
    assert 'fetch("/v1/stats")' in load
    # a failure stays in the panel: the shared error line belongs to a run
    assert '$("stats-note")' in load and '"error"' not in load


# a read of the stats that fails, with the panel's two elements and the clock replaced: argv is
# the answer of the call as JSON, or "throw" for a fetch with no response, or a ServiceError
STATS_FAIL = """
const nodes = {};
const $ = (id) => (nodes[id] ??= {
  textContent: "", children: [],
  replaceChildren(...c) { this.children = c; this.textContent = c.map((n) => n.textContent).join(""); },
  append(...c) { this.children.push(...c); },
});
const el = (tag, text) => ({ tag, textContent: text ?? "", append() {} });
let clock = 0;
Date.prototype.toLocaleTimeString = () => `T${clock}`;
const answers = process.argv.slice(1);
// "throw": no response; "busy": a 503 with the service's body; "html": a 200 that is no JSON
async function fetch() {
  const a = answers.shift();
  if (a === "throw") throw new TypeError("Failed to fetch");
  const error = { error: { code: "not_ready", message: "the search index is still loading" } };
  return {
    ok: a !== "busy", status: a === "busy" ? 503 : 200, statusText: "",
    headers: { get: () => null },
    json: async () => {
      if (a === "html") throw new SyntaxError("Unexpected token '<'");
      return a === "busy" ? error : JSON.parse(a);
    },
  };
}
const statsGroups = () => [["Efficiency", [["Spend since start", "$0.0027"]]]];
(async () => {
  const seen = [];
  for (let i = 0; i < answers.length + seen.length; i++) {
    clock += 1;
    await loadStats();
    seen.push({ rows: $("stats-body").children.length, note: $("stats-note").textContent });
  }
  process.stdout.write(JSON.stringify(seen));
})();
"""


def _stats_reads(*answers: str) -> list:
    return json.loads(
        _run(
            (
                "class ServiceError extends Error",
                "async function refusal(response)",
                "function statsFailure(error, reached)",
                "async function loadStats()",
            ),
            "let statsAt = null;\n" + STATS_FAIL,
            *answers,
        )
    )


@node
def test_a_failed_read_keeps_the_numbers_read_before_and_marks_them_stale():
    ok = json.dumps(STATS)
    seen = _stats_reads(ok, "throw", "busy", ok)
    assert seen[0]["rows"] == 1 and seen[0]["note"].startswith("as of T1 ")
    # the service stopped: the numbers of T1 stay, and the note says so in words, not the
    # browser's "Failed to fetch"
    assert seen[1] == {
        "rows": 1,
        "note": "stale: the numbers above are as of T1; at T2 the service is not reachable",
    }
    assert seen[2]["rows"] == 1
    assert seen[2]["note"] == (
        "stale: the numbers above are as of T1; "
        "at T3 503 not_ready: the search index is still loading"
    )
    assert seen[3]["rows"] == 1 and seen[3]["note"].startswith("as of T4 ")


@node
def test_a_failed_first_read_has_nothing_to_keep():
    seen = _stats_reads("throw")
    assert seen == [{"rows": 1, "note": "the service is not reachable (T1)"}]


@node
def test_an_answer_that_is_no_json_is_named_as_an_answer_not_as_no_service():
    # a proxy's page with a 200: the service, or something in front of it, answered (M5)
    seen = _stats_reads(json.dumps(STATS), "html")
    assert seen[1]["rows"] == 1
    assert seen[1]["note"] == (
        "stale: the numbers above are as of T1; "
        "at T2 the answer could not be read: Unexpected token '<'"
    )


# `drawStages` run under node (review of patch 40.18, M6): the elements are plain objects
DRAW = """
function el(tag, text, cls) {
  return { tag, textContent: text ?? "", className: cls, children: [], style: {},
    append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; } };
}
let turn = { stages: el("details") };
drawStages(JSON.parse(process.argv[1]));
const box = turn.stages;
process.stdout.write(JSON.stringify({
  hidden: box.hidden,
  summary: box.children.length ? box.children[0].textContent : null,
  rows: box.children.slice(1).map((line) => [line.children[0].textContent, line.children[1].style.width]),
}));
"""


def _drawn(result: dict) -> dict:
    return json.loads(
        _run((*STAGE_HEADS, "function drawStages(result)"), DRAW, json.dumps(result))
    )


@node
def test_the_bars_are_drawn_as_text_with_a_width_by_the_slowest_stage():
    drawn = _drawn({"stages": STAGES})
    assert drawn["hidden"] is False
    assert drawn["summary"] == "time by stage · total 7.4 s"
    assert drawn["rows"] == [
        ["rerank · 3.6 s", "100.0%"],
        ["model · 3.0 s", "83.3%"],
        ["retrieve · 525 ms", "14.6%"],
        ["rate_limit · 1 ms", "0.0%"],
    ]


@node
def test_a_result_without_stages_hides_the_block_and_draws_no_bar():
    assert _drawn({}) == {"hidden": True, "summary": None, "rows": []}
    # no total: the heading has none either
    assert (
        _drawn({"stages": [{"name": "cache", "ms": 3}]})["summary"] == "time by stage"
    )


# patch 40.21: the history of decisions --------------------------------------------------------

HISTORY_HEADS = (
    "function decisionDetails(a)",
    "function localTime(iso)",
    "function historyRow(a)",
)
APPROVED = {
    "id": 1,
    "status": "approved",
    "architecture_id": "lakehouse-iceberg",
    "best_practice": "REL09-BP01",
    "pillar": "Reliability",
    "severity": "high",
    "summary": "No backup plan for the Iceberg tables.",
    "decided_at": "2026-12-11T14:32:05.123456+00:00",
    "decided_by": "demo",
    "reason": None,
    "finding_id": 7,
    "outcome": "reopened",
}
REJECTED = {
    **APPROVED,
    "id": 2,
    "status": "rejected",
    "best_practice": "SEC02-BP01",
    "decided_at": "2026-12-11T09:05:00+00:00",
    "reason": "the tables are rebuilt from the raw zone",
    "finding_id": None,
    "outcome": "rejected",
}


# a Date that reads at most three digits of a fraction, as the standard promises and no more
STRICT_DATE = """
const LaxDate = Date;
globalThis.Date = class extends LaxDate {
  constructor(...args) {
    if (typeof args[0] === "string" && /\\.\\d{4,}/.test(args[0])) super(NaN);
    else super(...args);
  }
};
"""


def _history_row(a: dict, tz: str = "UTC") -> dict:
    # the reader's time zone is the test's: UTC by default, so the time is the service's own
    call = (
        STRICT_DATE
        + f'process.env.TZ = "{tz}";'
        + "process.stdout.write(JSON.stringify(historyRow(JSON.parse(process.argv[1]))));"
    )
    return json.loads(_run(HISTORY_HEADS, call, json.dumps(a)))


def test_the_approvals_have_a_history_button_and_a_window_closed_at_first():
    html = PAGE.read_text(encoding="utf-8")
    section = html[html.index('<section id="approvals">') : html.index("</section>")]
    assert '<button id="history-open">History</button>' in section
    window = re.search(r'<dialog id="history"[^>]*>', html)
    assert window and " open" not in window.group(
        0
    )  # a dialog is shown by showModal only
    assert 'id="history-close"' in html and 'id="history-rows"' in html
    assert '$("history").showModal()' in _function(html, "function openHistory()")


def test_the_history_asks_for_the_statuses_and_the_limit_of_the_route():
    from src.api.routes import approvals as route

    html = PAGE.read_text(encoding="utf-8")
    window = html[html.index('<dialog id="history"') : html.index("</dialog>")]
    options = re.findall(r'<option value="([a-z]+)">', window)
    assert options[0] == "decided" and set(options) == set(route.DECIDED)
    assert f"const HISTORY_LIMIT = {route.HISTORY_LIMIT};" in html
    load = _function(html, "async function loadHistory()")
    assert "(`/v1/approvals?status=${encodeURIComponent(filter)}`" in load


@node
def test_an_approved_row_names_the_finding_it_wrote_and_when():
    assert _history_row(APPROVED) == {
        "id": "#1",
        "decision": "approved",
        "finding": "lakehouse-iceberg · REL09-BP01",
        "summary": "No backup plan for the Iceberg tables.",
        "severity": "high · Reliability",
        "decided": "2026-12-11 14:32",
        "by": "by demo",
        "details": "finding #7 (reopened)",
    }


@node
def test_the_time_of_a_decision_is_in_the_readers_time_zone():
    # review of patch 40.21, M5: under UTC a time read as UTC passes too
    assert _history_row(APPROVED, tz="Europe/Kyiv")["decided"] == "2026-12-11 16:32"
    assert (
        _history_row(APPROVED, tz="America/New_York")["decided"] == "2026-12-11 09:32"
    )


@node
def test_a_time_with_microseconds_is_read_by_a_date_that_reads_three_digits():
    # review, M7: the service sends six digits of a fraction; a Date is promised three. The
    # tests above run under STRICT_DATE, so this one checks the stand-in itself refuses six
    out = _run(
        (),
        STRICT_DATE
        + 'process.stdout.write(String(isNaN(new Date("2026-12-11T14:32:05.123456+00:00"))));',
    )
    assert out == "true"
    assert (
        _history_row({**APPROVED, "decided_at": "2026-12-11T14:32:05+00:00"})["decided"]
        == "2026-12-11 14:32"
    )


@node
def test_an_open_history_is_read_again_after_a_decision():
    # review, M1: a decision that lands after the window read its list
    script = """
const nodes = { history: { open: process.argv[1] === "open" } };
const $ = (id) => (nodes[id] ??= { textContent: "" });
const order = [];
async function call() { return { status: "approved", outcome: "recorded", finding_id: 1 }; }
function step() {}
function saveKept() {}
function loadApprovals() { order.push("approvals"); }
function loadHistory() { order.push("history"); }
function showError() { order.push("error"); }
decide(1, "approve", undefined, []).then(() => process.stdout.write(JSON.stringify(order)));
"""
    assert json.loads(_run(DECISION_HEADS, script, "open")) == ["approvals", "history"]
    assert json.loads(_run(DECISION_HEADS, script, "closed")) == ["approvals"]


@node
def test_a_new_read_of_the_history_clears_the_rows_of_the_last_one():
    # review, M2: the rows of "approved" do not stand under "rejected" while it loads
    script = """
const nodes = {};
const $ = (id) => (nodes[id] ??= { textContent: "", value: "rejected",
  rows: ["old"], replaceChildren() { this.rows = []; } });
let historySeq = 0;
const seen = [];
async function fetch() {
  seen.push({ rows: $("history-rows").rows.length, note: $("history-note").textContent });
  return { ok: true, headers: { get: () => null }, json: async () => [] };
}
function sandboxNote() { return ""; }
function drawHistory() {}
function showError() {}
loadHistory().then(() => process.stdout.write(JSON.stringify(seen)));
"""
    out = _run("async function loadHistory()", script)
    assert json.loads(out) == [{"rows": 0, "note": "loading…"}]


@node
def test_a_rejected_row_names_its_reason():
    row = _history_row(REJECTED)
    assert (row["decision"], row["decided"], row["details"]) == (
        "rejected",
        "2026-12-11 09:05",
        "reason: “the tables are rebuilt from the raw zone”",
    )


@node
def test_a_decision_without_a_time_has_a_dash_not_a_wrong_date():
    row = _history_row({**APPROVED, "decided_at": None, "decided_by": None})
    assert (row["decided"], row["by"]) == ("—", "")


@node
@pytest.mark.parametrize(
    ("count", "filter", "note"),
    [
        (0, "decided", "nothing decided yet"),
        (0, "approved", "no approved decision yet"),
        (1, "rejected", "1 rejected decision, the last first"),
        (3, "decided", "3 decisions, the last first"),
        # a full list says how many it may hold, not that older ones exist (review, M3)
        (200, "decided", "the last 200 decisions (the list holds at most 200)"),
    ],
)
def test_the_note_under_the_history_counts_what_it_lists(count, filter, note):
    # the page's own limit is pinned to the route's by the test above
    call = (
        "const HISTORY_LIMIT = 200;"
        "process.stdout.write(historyNote(Number(process.argv[1]), process.argv[2]));"
    )
    out = _run("function historyNote(count, filter)", call, str(count), filter)
    assert out == note


# patch 40.23: the history of the sandbox team says since when it is kept ------------------------

SANDBOX_NOTE = (
    "The page acts for the demo team, a sandbox: its approvals and findings are cleared at "
    "every start of the service, so this list holds only those since 2026-12-11 19:58."
)


@node
def test_the_sandbox_note_names_the_start_in_the_readers_time():
    call = (
        'process.env.TZ = "UTC";'
        "process.stdout.write(JSON.stringify("
        '[sandboxNote("2026-12-11T19:58:05.123456+00:00"), sandboxNote(null)]));'
    )
    out = _run(("function localTime(iso)", "function sandboxNote(since)"), call)
    assert json.loads(out) == [SANDBOX_NOTE, ""]


LOAD_HISTORY = """
process.env.TZ = "UTC";
// the note of an earlier read is on show: each case must hide or write it itself (review, M1)
const nodes = { "history-sandbox": { textContent: "an earlier note", hidden: false } };
const $ = (id) => (nodes[id] ??= { textContent: "", value: "decided", hidden: true,
  replaceChildren() {} });
let historySeq = 0;
const answer = JSON.parse(process.argv[1]);
async function fetch(path) {
  return {
    ok: answer.ok, status: answer.ok ? 200 : 503,
    headers: { get: (name) => (name === "X-Sandbox-Since" ? answer.since : null) },
    json: async () => [],
  };
}
async function refusal(response) { return new Error(String(response.status)); }
function drawHistory() {}
function showError() {}
loadHistory().then(() => process.stdout.write(JSON.stringify(
  { hidden: $("history-sandbox").hidden, text: $("history-sandbox").textContent })));
"""
LOAD_HISTORY_HEADS = (
    "function localTime(iso)",
    "function sandboxNote(since)",
    "async function loadHistory()",
)


@node
@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        ({"ok": True, "since": "2026-12-11T19:58:05+00:00"}, SANDBOX_NOTE),
        ({"ok": True, "since": None}, None),  # a team with a key: kept across restarts
        (
            {"ok": False, "since": None},
            None,
        ),  # a failed read says nothing of the sandbox
    ],
)
def test_the_history_shows_the_sandbox_note_only_when_the_service_sends_its_time(
    answer, shown
):
    out = json.loads(_run(LOAD_HISTORY_HEADS, LOAD_HISTORY, json.dumps(answer)))
    if shown is None:
        assert out["hidden"] is True
    else:
        assert out == {"hidden": False, "text": shown}


def test_the_window_has_a_place_for_the_sandbox_note_hidden_at_first():
    html = PAGE.read_text(encoding="utf-8")
    window = html[html.index('<dialog id="history"') : html.index("</dialog>")]
    assert re.search(r'<div id="history-sandbox"[^>]*\bhidden\b', window)


# patch 40.24: the last review of the selected architecture ------------------------------------------

LAST_REVIEW = """
process.env.TZ = "Europe/Kyiv";
const log = [];
const input = JSON.parse(process.argv[1]);
const nodes = { architecture: { value: input.selected } };
const $ = (id) => (nodes[id] ??= { textContent: "", value: "" });
let running = input.running;
class ServiceError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}
async function call(path) {
  log.push(["call", path]);
  if (input.job) return input.job;
  throw new ServiceError(404, "not_found", "no finished review");
}
function busy(on) { log.push(["busy", on]); }
function clearResult() { log.push(["clear"]); }
function newTurn(question) { log.push(["turn", question]); }
function render(result, live) { log.push(["render", result.answer, live]); }
function keepTurn(result) { log.push(["keep", result.answer]); }
function showError(error) { log.push(["error", error.code || error.message]); }
lastReview().then(() => process.stdout.write(JSON.stringify(log)));
"""
LAST_REVIEW_HEADS = ("function localTime(iso)", "async function lastReview()")
ARCH = "improved-v2-lakehouse-iceberg"
PATH = f"/v1/architectures/{ARCH}/review"


@node
def test_last_review_shows_the_review_of_the_selected_architecture_with_its_time():
    job = {"finished_at": "2026-12-12T05:40:10.123456+00:00", "result": {"answer": "A"}}
    out = _run(
        LAST_REVIEW_HEADS,
        LAST_REVIEW,
        json.dumps({"selected": ARCH, "running": False, "job": job}),
    )
    assert json.loads(out) == [
        ["busy", True],
        ["clear"],  # what the page showed was another run: it goes at the click
        ["call", PATH],
        ["turn", f"Last review of {ARCH} · finished 2026-12-12 07:40"],
        ["render", "A", False],  # a kept result: it reads the approvals no second time
        ["keep", "A"],  # Download .md and a reload hold it as any result
        ["busy", False],
    ]


CHANGED = " · the architecture changed since: run a review of its current version"


@node
@pytest.mark.parametrize(
    ("changed", "suffix"), [(True, CHANGED), (False, ""), (None, "")]
)
def test_last_review_says_when_the_architecture_changed_since(changed, suffix):
    # review of 40.24, I1: an edit after the review; None (cannot tell) says nothing
    job = {
        "finished_at": "2026-12-12T05:40:10+00:00",
        "result": {"answer": "A"},
        "architecture_changed": changed,
    }
    out = json.loads(
        _run(
            LAST_REVIEW_HEADS,
            LAST_REVIEW,
            json.dumps({"selected": ARCH, "running": False, "job": job}),
        )
    )
    assert ["turn", f"Last review of {ARCH} · finished 2026-12-12 07:40{suffix}"] in out


@node
def test_last_review_without_a_kept_review_says_so_and_draws_nothing():
    out = _run(
        LAST_REVIEW_HEADS,
        LAST_REVIEW,
        json.dumps({"selected": ARCH, "running": False, "job": None}),
    )
    assert json.loads(out) == [
        ["busy", True],
        ["clear"],  # no review of another architecture stays under the selected one
        ["call", PATH],
        ["error", "not_found"],
        ["busy", False],
    ]


@node
@pytest.mark.parametrize(
    "state", [{"selected": "", "running": False}, {"selected": ARCH, "running": True}]
)
def test_last_review_does_nothing_without_a_selection_or_during_a_run(state):
    out = _run(LAST_REVIEW_HEADS, LAST_REVIEW, json.dumps({**state, "job": None}))
    assert json.loads(out) == []


def test_the_last_review_button_sits_by_run_a_review_and_waits_for_a_run():
    html = PAGE.read_text(encoding="utf-8")
    assert (
        '<button id="review">Run a review</button>\n  <button id="lastreview">Last review</button>'
        in html
    )
    assert '$("lastreview").addEventListener("click", lastReview);' in html
    busy = _function(html, "function busy(on)")
    assert '"lastreview"' in busy  # it replaces the result: never while a run writes it
    last = _function(html, "async function lastReview()")
    assert "`/v1/architectures/${encodeURIComponent(id)}/review`" in last


# patch 40.25: a question asked within the selected architecture -------------------------------------

WITHIN_HEADS = (
    "function scope()",
    "function asked(question, id)",
    "function ask()",
    "async function send()",
)
WITHIN_SCRIPT = """
const input = JSON.parse(process.argv[1]);
const nodes = {
  question: { value: "How do I back it up?" },
  followup: { value: "And its RPO?" },
  architecture: { value: input.selected },
  within: { checked: input.ticked },
};
const $ = (id) => (nodes[id] ??= { textContent: "", value: "" });
let running = false, conversationId = "c1";
const sent = [];
function clearResult() {}
function saveKept() {}
async function stream(question, body) { sent.push([question, body]); return false; }
(input.call === "ask" ? Promise.resolve(ask()) : send())
  .then(() => process.stdout.write(JSON.stringify(sent)));
"""


@node
@pytest.mark.parametrize(
    ("ticked", "selected", "field"),
    [
        (True, "lakehouse-iceberg", "lakehouse-iceberg"),
        (False, "lakehouse-iceberg", None),  # the default: the question as typed
        (True, "", None),  # ticked, but the list has nothing selected
    ],
)
@pytest.mark.parametrize("call", ["ask", "send"])
def test_the_tick_sends_the_selected_architecture_and_the_turn_names_it(
    ticked, selected, field, call
):
    out = json.loads(
        _run(
            WITHIN_HEADS,
            WITHIN_SCRIPT,
            json.dumps({"ticked": ticked, "selected": selected, "call": call}),
        )
    )
    question = "How do I back it up?" if call == "ask" else "And its RPO?"
    expected = (
        {"question": question, "new_conversation": True}
        if call == "ask"
        else {"question": question, "conversation_id": "c1"}
    )
    if field:
        expected["architecture_id"] = field
    shown = f"{question} (within {field})" if field else question
    assert out == [[shown, expected]]


def test_the_tick_is_off_at_first_with_the_hint_by_the_ask_box():
    html = PAGE.read_text(encoding="utf-8")
    box = re.search(r'<input type="checkbox" id="within"[^>]*>', html)
    assert box and "checked" not in box.group(0)  # off by default (Petro, 12.12)
    # review of 40.25, M4: a browser that keeps a form's state over a reload keeps none of it
    assert 'autocomplete="off"' in box.group(0)
    assert "Ask within the selected architecture" in html
    assert (
        "Without the tick, Ask does not use the architecture selected below: name it in the "
        "question" in html
    )
    # review of 40.25, M5: a tick with no architecture in the list asks as without it
    assert "With nothing selected, the tick does nothing." in html
    assert html.index('id="within"') < html.index('id="architecture"')  # by the Ask box
    assert '"within"' in _function(
        html, "function busy(on)"
    )  # not changed during a run
    assert '$("architecture").addEventListener("change", withinName);' in html
    assert "  withinName();" in _function(html, "async function loadArchitectures()")


@node
@pytest.mark.parametrize(
    ("selected", "name"),
    [("lakehouse-iceberg", "(lakehouse-iceberg)"), ("", "(no architecture selected)")],
)
def test_the_tick_names_the_architecture_it_would_use(selected, name):
    script = f"""
const nodes = {{ architecture: {{ value: {json.dumps(selected)} }} }};
const $ = (id) => (nodes[id] ??= {{ textContent: "" }});
withinName();
process.stdout.write($("within-name").textContent);
"""
    assert _run("function withinName()", script) == name


# patch 40.26: the readability of the page ------------------------------------------------------------


def _parts(text: str) -> list:
    return json.loads(
        _run(
            "function answerParts(text)",
            "process.stdout.write(JSON.stringify(answerParts(process.argv[1])));",
            text,
        )
    )


@node
@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("Next steps:", [["b", "Next steps:"]]),
        (
            "**Review: x** done",
            [["b", "Review: x"], ["t", " done"]],
        ),
        (
            "Next steps:\n- Decide on backup (Finding 1).",
            [
                ["b", "Next steps:"],
                ["t", "\n"],
                ["t", "- Decide on backup (Finding 1)."],
            ],
        ),
        # not labels: a sentence with a colon inside, a lower-case line, a lone pair of stars
        (
            "Finding 1 [high]: no backup [S1]",
            [["t", "Finding 1 [high]: no backup [S1]"]],
        ),
        ("note:", [["t", "note:"]]),
        ("2 ** 3 is 8", [["t", "2 ** 3 is 8"]]),
        # review of 40.26: a label is at most four words, however long they are (M1)
        (
            "Finding recorded against lakehouse-iceberg:",
            [["b", "Finding recorded against lakehouse-iceberg:"]],
        ),
        (
            "Please confirm which is correct:",
            [["t", "Please confirm which is correct:"]],
        ),
        # bold pairs: never across a line (I1), never with a space inside a marker (M2)
        ("**a\nb**", [["t", "**a"], ["t", "\n"], ["t", "b**"]]),
        ("2 ** 3 ** 4", [["t", "2 ** 3 ** 4"]]),
    ],
)
def test_an_answer_is_bold_only_where_it_asks_for_it(text, parts):
    assert _parts(text) == parts


@node
def test_an_answer_keeps_its_text_whole():
    text = "**Review: a** (eu)\n\nFinding 1 [x] y [S1].\nNext steps:\n- z"
    assert "".join(piece for _kind, piece in _parts(text)) == text.replace("**", "")


# a node stand-in for the page's DOM: elements with their tag, text, class, hidden and children
DOM = """
const make = (tag) => ({ tag, textContent: "", className: "", hidden: false, open: false,
  children: [], append(...k) { this.children.push(...k); }, replaceChildren(...k) { this.children = k; } });
const document = { createElement: make, createTextNode: (t) => ({ tag: "#text", textContent: t }) };
const nodes = {};
const $ = (id) => (nodes[id] ??= make("div"));
let turn = null;
"""


@node
def test_an_answer_is_drawn_as_bold_elements_and_text_nodes():
    # review of 40.26, I1: the drawing itself, not only the call to it
    script = (
        DOM
        + """
const box = make("div");
drawAnswer(box, process.argv[1]);
process.stdout.write(JSON.stringify(box.children.map((c) => [c.tag, c.textContent])));
"""
    )
    out = _run(
        ("function el(", "function answerParts(text)", "function drawAnswer("),
        script,
        "Next steps:\n- turn on **versioning** [S1]",
    )
    assert json.loads(out) == [
        ["strong", "Next steps:"],
        ["#text", "\n"],
        ["#text", "- turn on "],
        ["strong", "versioning"],
        ["#text", " [S1]"],
    ]


@node
def test_a_turn_has_a_sources_title_hidden_until_it_cites_one():
    # review of 40.26, I1: the title is in the turn, between the answer and the sources
    script = (
        DOM
        + """
newTurn("q");
const box = $("turns").children[0];
process.stdout.write(JSON.stringify({
  classes: box.children.map((c) => c.className),
  title: turn.sourcesTitle.textContent, hidden: turn.sourcesTitle.hidden,
  result: $("result-title").hidden,
}));
"""
    )
    out = json.loads(_run(("function el(", "function newTurn("), script))
    assert out["classes"][:4] == ["q", "answer", "sources-title", "sources"]
    assert out["title"] == "Sources" and out["hidden"] is True
    assert out["result"] is False


@node
@pytest.mark.parametrize(
    ("call", "line"),
    [
        ('step("review of x: job 1… queued")', "steps"),
        ('showError(new Error("boom"))', "error"),
    ],
)
def test_the_result_title_stands_over_progress_and_errors_too(call, line):
    # review of 40.26, M5: a review's progress line and an error sit in the result area
    script = (
        DOM
        + f"""
class ServiceError extends Error {{}}
$("result-title").hidden = true;
{call};
process.stdout.write(JSON.stringify([$("result-title").hidden, $("{line}").textContent]));
"""
    )
    hidden, text = json.loads(_run(("function showError(", "function step("), script))
    assert hidden is False and text


@node
def test_an_error_on_a_line_of_its_own_leaves_the_result_title_alone():
    script = (
        DOM
        + """
class ServiceError extends Error {}
$("result-title").hidden = true;
showError(new Error("boom"), "arch-error");
process.stdout.write(JSON.stringify($("result-title").hidden));
"""
    )
    assert json.loads(_run("function showError(", script)) is True


def test_the_two_areas_have_titles():
    html = PAGE.read_text(encoding="utf-8")
    assert re.search(
        r'<h2 id="result-title" hidden>Result</h2>\s*<div id="turns">', html
    )
    panel = _function(html, "function renderArchitecture(")
    assert "`Architecture: ${a.id} — ${a.name}" in panel
    # review of 40.26, M4: both titles are headings, so a screen reader finds both
    assert 'el("h2", `Architecture:' in panel
    assert '$("result-title").hidden = false;' in _function(html, "function newTurn(")
    assert '$("result-title").hidden = true;' in _function(
        html, "function clearResult("
    )


def test_the_sources_have_a_title_and_a_bold_label():
    html = PAGE.read_text(encoding="utf-8")
    assert 'el("div", "Sources", "sources-title")' in _function(
        html, "function newTurn("
    )
    render = _function(html, "function render(")
    assert "turn.sourcesTitle.hidden = !(result.sources || []).length;" in render
    assert 'el("strong", s.label)' in render
    assert "drawAnswer(turn.answer, result.answer);" in render


def test_an_empty_queue_says_what_puts_an_item_in_it():
    html = PAGE.read_text(encoding="utf-8")
    assert 'el("li", EMPTY_QUEUE, "muted")' in html
    assert "A review alone records nothing." in html
    # review of 40.26, M3: an item can appear; the gates of a finding may still refuse it
    assert "An item can appear when you ask" in html
    assert "already waits or was rejected" in html
    assert "in the box at the top" not in html
    assert 'nothing waits for a decision"' not in html


# patch 40.27: a review's title is not said twice ----------------------------------------------------


@node
@pytest.mark.parametrize(
    ("question", "answer", "echoed"),
    [
        # Petro's case: the answer's first line names the architecture
        (
            "Review of lakehouse-iceberg-v2",
            "**Review: lakehouse-iceberg-v2** (eu-central-1)\n\nFinding 1 …",
            True,
        ),
        ("Review of streaming-ingest", "\n\nReview of **streaming-ingest** (L…)", True),
        # no heading of its own: the page's title stays
        ("Review of streaming-ingest", "Finding 1 [high]: one AZ [S1]", False),
        # the name further down only: the first line does not name it
        ("Review of streaming-ingest", "Findings:\nstreaming-ingest has one AZ", False),
        # another architecture whose id holds this one: not a name of it
        (
            "Review of lakehouse-iceberg",
            "**Review: lakehouse-iceberg-v2** (eu-central-1)",
            False,
        ),
        # not a review: a question, the last review (its time and note stay), none
        ("How do I back it up?", "How do I back it up?", False),
        (
            "Last review of streaming-ingest · finished 2026-12-12 08:46",
            "**Review: streaming-ingest**",
            False,
        ),
        ("", "", False),
    ],
)
def test_a_review_title_the_answer_repeats_is_not_shown(question, answer, echoed):
    out = _run(
        "function echoes(question, answer)",
        "process.stdout.write(JSON.stringify(echoes(process.argv[1], process.argv[2])));",
        question,
        answer,
    )
    assert json.loads(out) is echoed


def test_a_turn_hides_its_title_when_the_answer_repeats_it():
    html = PAGE.read_text(encoding="utf-8")
    new_turn = _function(html, "function newTurn(question)")
    assert 'q: el("div", question, "q")' in new_turn
    assert "box.append(turn.q, turn.answer," in new_turn
    # in `render`, so a kept turn redrawn after a reload hides it too
    render = _function(html, "function render(")
    assert "turn.q.hidden = echoes(turn.question, result.answer);" in render
