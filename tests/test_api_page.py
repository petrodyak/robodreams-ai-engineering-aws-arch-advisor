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
