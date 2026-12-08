"""Personal data masks (spec §10 "PII", ADR-0019).

A value that matches a rule becomes a numbered mask, `<PHONE_1>`; the mapping lives only in the
`Masker` of one request, in memory. The agent, the cache and the trace see masks; the client gets
its own values back (`unmask`, and `Unmasker` for the stream).

- **The rules**, in the order they run (a more specific rule first, so its digits are not taken by
  a looser one): a secret after its label, an AWS access key id, an e-mail address, a Ukrainian
  IBAN, a payment card (Luhn), a phone (the Ukrainian forms, then a general `+<digits>` form), the
  Ukrainian taxpayer number (checksum).
- **Not masked**, stated in the README: twelve-digit AWS account ids, names, street addresses.
- **A mask the client typed** (`what does <PHONE_1> mean?`) is text: its number is reserved, so
  the masks this object makes never take it, and `unmask` replaces only the masks it made.
"""

import re
from collections.abc import Callable

KINDS = ("EMAIL", "PHONE", "TAX_ID", "CARD", "IBAN", "AWS_KEY", "SECRET")

MASK = re.compile(r"<(" + "|".join(KINDS) + r")_(\d+)>")
# the longest mask is "<AWS_KEY_" plus digits; 16 characters leave room for four-digit numbers
HOLD_MAX = 16
_HOLD = re.compile(rf"<[A-Z0-9_]{{0,{HOLD_MAX - 1}}}$")

# Ukrainian taxpayer number (РНОКПП, ІПН): the tenth digit is (Σ dᵢ·wᵢ mod 11) mod 10 over the first
# nine digits with these weights. Source: uk.wikipedia.org, "Реєстраційний номер облікової картки
# платника податків", section on the check digit; the same rule at iban.pp.ua/check/rnokpp.
TAX_ID_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def tax_id_ok(digits: str) -> bool:
    if len(digits) != 10 or not digits.isdigit():
        return False
    total = sum(int(d) * w for d, w in zip(digits[:9], TAX_ID_WEIGHTS, strict=True))
    return total % 11 % 10 == int(digits[9])


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


# (kind, pattern, the group that is masked, a check of the masked text)
_Rule = tuple[str, re.Pattern[str], int, Callable[[str], bool] | None]
RULES: tuple[_Rule, ...] = (
    (
        "SECRET",
        # The label, then what joins it to the value, then 40 characters of the base64 alphabet.
        # The label is "secret" with the words AWS puts around it, in any of its spellings
        # (patch 40.2: "AWS Secret Access Key: …" of the console, "secret_key = …",
        # `"SecretAccessKey": "…"` of an STS answer); before the patch only `secret` directly
        # before the value was a label. "_" may come before it, a letter or a digit may not.
        re.compile(
            r"(?i)(?<![A-Za-z0-9])(?:aws[ _-]?)?secret(?:[ _-]?access)?(?:[ _-]?key)?"
            r"(?:[\"']?\s*[:=]\s*[\"']?|\s+(?:is\s+)?[\"']?)"
            r"([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])"
        ),
        1,
        None,
    ),
    (
        "AWS_KEY",
        re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"),
        0,
        None,
    ),
    (
        "EMAIL",
        re.compile(
            r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
        ),
        0,
        None,
    ),
    ("IBAN", re.compile(r"(?<![A-Za-z0-9])UA\d{2}(?: ?\d){25}(?!\d)"), 0, None),
    (
        "CARD",
        # 13–19 digits, in groups of four with one kind of separator, or in one run
        re.compile(r"(?<!\d)\d{4}([ -]?)\d{4}\1\d{4}\1\d{1,7}(?!\d)"),
        0,
        lambda s: luhn_ok(_digits(s)),
    ),
    (
        "PHONE",
        # +380 / 380 / 38 / none, then 0 and the operator code (in brackets or not, with a space
        # or a dash between them or not), then the seven digits of the number in any grouping
        re.compile(
            r"(?<![\w+])(?:\+?38[ -]?)?(?:0[ -]?\(\d{2}\)|\(0\d{2}\)|0[ -]?\d{2})"
            r"[ -]?\d(?:[ -]?\d){6}(?!\d)"
        ),
        0,
        None,
    ),
    ("PHONE", re.compile(r"(?<![\w+])\+\d(?:[ \-()]{0,2}\d){6,14}(?!\d)"), 0, None),
    ("TAX_ID", re.compile(r"(?<!\w)\d{10}(?!\w)"), 0, tax_id_ok),
)


def _between_colons(m: re.Match[str]) -> bool:
    """The account id of an ARN (`arn:aws:iam::380671234567:role/x`), not a phone (review M7).

    Both sides: a phone followed by a colon in prose ("call +380671234567: …") is still a phone.
    """
    text = m.string
    before = text[m.start() - 1] if m.start() > 0 else ""
    after = text[m.end()] if m.end() < len(text) else ""
    return before == ":" and after == ":"


# the kinds that are digits only: a run of them glued to a Latin letter is part of a token (a hex
# trace id, an ARN's resource id, a hash), not a value written in prose (step 35 review, finding 6)
_DIGIT_KINDS = {"CARD", "PHONE", "TAX_ID"}


def _glued_to_a_letter(m: re.Match[str]) -> bool:
    text = m.string
    before = text[m.start() - 1] if m.start() > 0 else ""
    after = text[m.end()] if m.end() < len(text) else ""
    return any(ch.isascii() and ch.isalpha() for ch in (before, after))


class Masker:
    """One per request: masks values and gives them back; the same value gets the same mask."""

    def __init__(self) -> None:
        self._mask_of: dict[tuple[str, str], str] = {}
        self._originals: dict[str, str] = {}
        self._last: dict[str, int] = {}
        self.counts: dict[str, int] = {}

    def _mask_for(self, kind: str, value: str) -> str:
        found = self._mask_of.get((kind, value))
        if found is not None:
            return found
        number = self._last.get(kind, 0) + 1
        self._last[kind] = number
        mask = f"<{kind}_{number}>"
        self._mask_of[(kind, value)] = mask
        self._originals[mask] = value
        self.counts[kind] = self.counts.get(kind, 0) + 1
        return mask

    def mask(self, text: str) -> str:
        for typed in MASK.finditer(text):  # the client's own masks keep their numbers
            kind, number = typed.group(1), int(typed.group(2))
            self._last[kind] = max(self._last.get(kind, 0), number)
        for kind, pattern, group, check in RULES:
            text = pattern.sub(
                lambda m, k=kind, g=group, c=check: self._replace(m, k, g, c), text
            )
        return text

    def _replace(
        self,
        m: re.Match[str],
        kind: str,
        group: int,
        check: Callable[[str], bool] | None,
    ) -> str:
        value = m.group(group)
        if check is not None and not check(value):
            return m.group(0)
        if kind == "PHONE" and _between_colons(m):
            return m.group(0)
        if kind in _DIGIT_KINDS and _glued_to_a_letter(m):
            return m.group(0)
        whole = m.group(0)
        start, end = m.start(group) - m.start(0), m.end(group) - m.start(0)
        return whole[:start] + self._mask_for(kind, value) + whole[end:]

    def unmask(self, text: str) -> str:
        return MASK.sub(lambda m: self._originals.get(m.group(0), m.group(0)), text)


def redact(text: str) -> str:
    """Masks with a throw-away `Masker`: for traces and logs, where nothing is unmasked."""
    return Masker().mask(text)


class Unmasker:
    """Unmasks a stream piece by piece; a mask split across two pieces is held until it closes.

    Only a tail that can still become a mask is held (`<`, capitals, digits, `_`), and at most
    `HOLD_MAX` characters of it: `a < b` and a long run of capitals go out at once.
    """

    def __init__(self, masker: Masker):
        self.masker = masker
        self._held = ""

    def feed(self, piece: str) -> str:
        text = self._held + piece
        tail = _HOLD.search(text)
        if tail is None:
            self._held = ""
        else:
            self._held, text = text[tail.start() :], text[: tail.start()]
        return self.masker.unmask(text)

    def flush(self) -> str:
        text, self._held = self._held, ""
        return self.masker.unmask(text)
