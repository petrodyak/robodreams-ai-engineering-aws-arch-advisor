"""The output check: an answer loses every link outside the corpus' own hosts (spec §10).

The service has no tool that sends anything out, and the page shows output as plain text; a link in
the answer is the one way left for an injected instruction to hand a client a place to send data
to. A link stays when its host is a host of a document of the corpus (`source_url`) or a subdomain
of one; any other `http(s)://` link becomes `[link removed]`. A host name without a scheme
(`www.example.org`) is text, not a link, and stays. A link whose authority holds a backslash or a
user part (`https://evil.com\\@docs.aws.amazon.com/`) is foreign: Python reads the host after the
`@`, a browser may read the one before it (review M5).

The stream (`LinkHold`) sends its token preview through the same check: text from the start of a
possible link is held until the link ends, so a foreign link never reaches the client half-way,
before the final answer is checked (review I3).
"""

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from src.rag.models import ChunkRecord

REMOVED = "[link removed]"
# a link ends at white space, a closing bracket or a quote; a final full stop or comma is prose
_URL = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.IGNORECASE)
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


def strip_foreign_urls(answer: str, allowed: frozenset[str]) -> tuple[str, list[str]]:
    """The answer with every foreign link replaced, and the links removed, in order."""
    removed: list[str] = []

    def replace(m: re.Match[str]) -> str:
        url = m.group(0)
        tail = ""
        while url and url[-1] in _TRAILING:
            url, tail = url[:-1], url[-1] + tail
        # a malformed link (a bad port, a broken IPv6 host) is not kept
        try:
            parts = urlsplit(url)
            host = parts.hostname
        except ValueError:
            host = None
        if host is not None and ("\\" in url or "@" in parts.netloc):
            host = None
        if _allowed(host, allowed):
            return m.group(0)
        removed.append(url)
        return REMOVED + tail

    return _URL.sub(replace, answer), removed


_OPEN_LINK = re.compile(r"https?://[^\s<>\"'()\[\]{}]*$", re.IGNORECASE)
_SCHEMES = ("https://", "http://")


def _held_from(text: str) -> int:
    """Where a link that may not be complete yet starts at the end of `text`; len(text) for none."""
    m = _OPEN_LINK.search(text)
    if m is not None:
        return m.start()
    # the end may be the start of a scheme: "… see htt"
    for k in range(min(len(text), len(_SCHEMES[0])), 0, -1):
        tail = text[-k:].lower()
        starts_word = k == len(text) or not text[-k - 1].isalnum()
        if starts_word and any(s.startswith(tail) for s in _SCHEMES):
            return len(text) - k
    return len(text)


class LinkHold:
    """The output check for a stream: pieces go out with their foreign links replaced."""

    def __init__(self, allowed: frozenset[str]):
        self.allowed = allowed
        self._held = ""

    def feed(self, piece: str) -> str:
        text = self._held + piece
        cut = _held_from(text)
        self._held, text = text[cut:], text[:cut]
        return strip_foreign_urls(text, self.allowed)[0]

    def flush(self) -> str:
        text, self._held = self._held, ""
        return strip_foreign_urls(text, self.allowed)[0]

    def drop(self) -> None:
        """The text so far is void (a `retry`): what is held goes with it."""
        self._held = ""
