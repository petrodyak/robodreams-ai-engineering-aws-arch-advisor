"""The page (spec §14, Task 38.1): one static file, served only with the UI on, no key in it."""

import base64
import hashlib
import re
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import create_app
from tests.api_fixtures import KEYS, resources, settings

PAGE = Path(__file__).resolve().parent.parent / "src" / "api" / "static" / "index.html"
ROUTES = {  # the /v1 calls the page may make (spec §3)
    "/v1/ask/stream",
    "/v1/architectures",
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


def test_the_page_is_served_when_the_ui_is_on_and_404_when_off(tmp_path):
    with client(tmp_path, ui=True) as c:
        r = c.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "AWS Architecture Advisor" in r.text
    with client(tmp_path, ui=False) as c:
        r = c.get("/")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_the_page_carries_a_content_security_policy(tmp_path):
    with client(tmp_path, ui=True) as c:
        headers = c.get("/").headers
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


def _inline(tag: str) -> list[str]:
    return re.findall(
        rf"<{tag}>(.*?)</{tag}>", PAGE.read_text(encoding="utf-8"), re.DOTALL
    )


def _sha256(text: str) -> str:
    return (
        "'sha256-"
        + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        + "'"
    )


def test_the_policy_allows_exactly_the_inline_script_and_style_of_the_file(tmp_path):
    # no 'unsafe-inline': a script or a style that is not the file's own would not run
    with client(tmp_path, ui=True) as c:
        csp = c.get("/").headers["content-security-policy"]
    assert "unsafe-inline" not in csp
    directives = {d.split()[0]: d for d in csp.split("; ")}
    for tag, directive in (("script", "script-src"), ("style", "style-src")):
        blocks = _inline(tag)
        assert len(blocks) == 1, f"one inline {tag} in the page"
        assert _sha256(blocks[0]) in directives[directive].split()


def test_head_of_the_page_answers_like_get(tmp_path):
    with client(tmp_path, ui=True) as c:
        r = c.head("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")


def test_the_page_needs_no_key_to_be_read(tmp_path):
    # a static file: it is served before any /v1 check, and with the index still loading
    with client(tmp_path, ui=True, demo=False, loading=True) as c:
        assert (
            c.get("/v1/architectures").status_code == 503
        )  # the index is still loading
        assert c.get("/").status_code == 200


def test_the_page_holds_no_key_and_asks_for_none():
    html = PAGE.read_text(encoding="utf-8")
    assert "X-API-Key" not in html and "k-demo" not in html
    for entry in KEYS.split(","):
        assert entry.split(":")[1] not in html


def test_model_output_is_never_written_as_html():
    html = PAGE.read_text(encoding="utf-8")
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


def test_the_page_loads_nothing_from_another_origin():
    html = PAGE.read_text(encoding="utf-8")
    assert not re.search(r"""(src|href)\s*=\s*["']?\s*(https?:)?//""", html)
    assert "@import" not in html and "url(" not in html


def test_the_page_calls_only_the_service_routes():
    html = PAGE.read_text(encoding="utf-8")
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


def test_the_page_still_writes_no_html_from_the_service():
    html = PAGE.read_text(encoding="utf-8")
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
