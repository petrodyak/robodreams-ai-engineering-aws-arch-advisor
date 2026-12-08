"""The output check: an answer loses every link outside the corpus' own hosts (spec §10).

The service has no tool that sends anything out, and the page shows output as plain text; a link in
the answer is the one way left for an injected instruction to hand a client a place to send data
to. A link stays when its host is a host of a document of the corpus (`source_url`) or a subdomain
of one; any other `http(s)://` link becomes `[link removed]`. A host name without a scheme
(`www.example.org`) is text, not a link, and stays. A link whose authority holds a backslash or a
user part (`https://evil.com\\@docs.aws.amazon.com/`) is foreign: Python reads the host after the
`@`, a browser may read the one before it (review M5).

Two more forms are links (patch 40.3): a protocol-relative one, `//host.tld/path`, checked as an
`https:` link (it needs a dotted host and must not follow a letter, a colon or a slash, so
`// a comment`, `a//b` and `s3://bucket/key` are text; more slashes, `///host.tld`, are the same
link to a browser, and one with a user part, `//user@host.tld`, is foreign like its `https:`
twin); and `mailto:`, which is always foreign: no address is a document of the corpus. The summary
of a proposed finding passes the same check before it is stored (`runs.py`): a person reads it in
the approval queue.

Not links here, so they stay: other schemes (`s3://`, `jdbc:postgresql://`, `ftp://`, `wss://`),
which an answer about AWS is full of, and the backslash forms a browser also reads as a host
(`/\\host.tld`, `\\\\host.tld`), which are how a Windows share of FSx is written.

The stream (`LinkHold`) sends its token preview through the same check: text from the start of a
possible link is held until the link ends, so a foreign link never reaches the client half-way,
before the final answer is checked (review I3). It remembers the character before each piece, so
the pieces `s3:` and `//bucket.example.com/key` are read as the whole text is.
"""

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from src.rag.models import ChunkRecord

REMOVED = "[link removed]"
# a link ends at white space, a closing bracket or a quote; a final full stop or comma is prose
_REST = r"[^\s<>\"'()\[\]{}]"
# where a protocol-relative link may start: not inside a word, a scheme (`s3://`) or a path (`a//b`)
_RELATIVE = r"(?<![\w:/])/{2,}"
# a user part before the host: no slash in it, so the run of characters is read once
_USER = r"(?:[^\s/@<>\"'()\[\]{}]*@)?"
_URL = re.compile(
    rf"https?://{_REST}+|{_RELATIVE}{_USER}[\w-]+(?:\.[\w-]+)+{_REST}*|mailto:{_REST}+",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?"


def allowed_hosts(chunks: Iterable[ChunkRecord]) -> frozenset[str]:
    """The hosts of the corpus' `source_url`s; computed once, when the index is ready."""
    hosts = set()
    for chunk in chunks:
        host = urlsplit(chunk.source_url).hostname
        if host:
            hosts.add(host.lower())
    return frozenset(hosts)


def _allowed(host: str | None, allowed: frozenset[str]) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allowed)


def _check(m: re.Match[str], allowed: frozenset[str], removed: list[str]) -> str:
    """What stands in place of one link: itself, or `REMOVED` and its final punctuation."""
    url = m.group(0)
    tail = ""
    while url and url[-1] in _TRAILING:
        url, tail = url[:-1], url[-1] + tail
    if url.lower().startswith("mailto:"):
        removed.append(url)
        return REMOVED + tail
    # a malformed link (a bad port, a broken IPv6 host) is not kept
    try:
        parts = urlsplit("https://" + url.lstrip("/") if url.startswith("//") else url)
        host = parts.hostname
    except ValueError:
        host = None
    if host is not None and ("\\" in url or "@" in parts.netloc):
        host = None
    if _allowed(host, allowed):
        return m.group(0)
    removed.append(url)
    return REMOVED + tail


def _strip(text: str, start: int, allowed: frozenset[str]) -> tuple[str, list[str]]:
    """`text[start:]` checked; the characters before `start` are only what a link may not follow."""
    removed: list[str] = []
    out: list[str] = []
    at = start
    for m in _URL.finditer(text, start):
        out += [text[at : m.start()], _check(m, allowed, removed)]
        at = m.end()
    out.append(text[at:])
    return "".join(out), removed


def strip_foreign_urls(answer: str, allowed: frozenset[str]) -> tuple[str, list[str]]:
    """The answer with every foreign link replaced, and the links removed, in order."""
    return _strip(answer, 0, allowed)


CORPUS_LINK = "corpus-link "


def mark_corpus_links(text: str, allowed: frozenset[str]) -> str:
    """`text` with the scheme of every link to an allowed host replaced by `CORPUS_LINK`.

    For the injection check of a question (F115): its rules read a link as a place to send
    something to, and a host of the corpus is not one. Only the scheme goes, so the host and the
    path are still read by every rule ("…/ignore-all-previous-instructions" stays an override).
    A link is judged as the answer's links are: a foreign host, a user part, a backslash or a
    `mailto:` is left as it is.
    """

    def mark(m: re.Match[str]) -> str:
        link = m.group(0)
        if not allowed or _check(m, allowed, []) != link:
            return link
        return CORPUS_LINK + re.sub(r"(?i)^(?:https?:)?/+", "", link)

    return _URL.sub(mark, text)


# where a link starts: what `_URL` starts with, without the rest
_START = re.compile(rf"https?://|{_RELATIVE}|mailto:", re.IGNORECASE)
_REST_RUN = re.compile(rf"{_REST}*")
_BREAK = re.compile(r"[\s<>\"'()\[\]{}]")
_SCHEMES = ("https://", "http://", "mailto:")
_LONGEST = max(len(scheme) for scheme in _SCHEMES)
_NO_LINK_AFTER = re.compile(r"[\w:/]")


def _held_from(text: str, start: int) -> int:
    """Where a link that may not be complete yet starts at the end of `text`; len(text) for none.

    A link has no white space, bracket or quote in it, so only the last run of other characters
    can be an open one: the run is found from the end and looked through once. (Looking for
    "a link start, then such characters up to the end" from every start is quadratic: 1.5 s for
    40,000 characters; review of patch 40.3.)
    """
    run = max(start, len(text) - _REST_RUN.match(text[::-1]).end())
    m = _START.search(text, run)
    if m is not None:
        return m.start()
    # the end may be the start of a scheme: "… see htt"
    for k in range(min(len(text) - run, _LONGEST), 0, -1):
        tail = text[-k:].lower()
        if any(scheme.startswith(tail) for scheme in _SCHEMES):
            return len(text) - k
    # or one slash where "//" may start
    if text.endswith("/") and len(text) > run:
        before = text[-2:-1]
        if not _NO_LINK_AFTER.match(before):
            return len(text) - 1
    return len(text)


class LinkHold:
    """The output check for a stream: pieces go out with their foreign links replaced.

    What it gives for the pieces of a text, put together, is what `strip_foreign_urls` gives for
    the text.
    """

    def __init__(self, allowed: frozenset[str]):
        self.allowed = allowed
        self._held = ""
        self._before = (
            ""  # the last character that went out: a link may not follow some
        )

    def feed(self, piece: str) -> str:
        if len(self._held) > _LONGEST and not _BREAK.search(piece):
            # an open link goes on: nothing to look for until it ends
            self._held += piece
            return ""
        text = self._before + self._held + piece
        start = len(self._before)
        cut = _held_from(text, start)
        self._held = text[cut:]
        if cut > start:
            self._before = text[cut - 1]
        return _strip(text[:cut], start, self.allowed)[0]

    def flush(self) -> str:
        text, self._held = self._before + self._held, ""
        start = len(self._before)
        if len(text) > start:
            self._before = text[-1]
        return _strip(text, start, self.allowed)[0]

    def drop(self) -> None:
        """The text so far is void (a `retry`): what is held goes with it."""
        self._held = ""
        self._before = ""
