"""Personal data masks (spec §10 "PII", ADR-0019).

A value that matches a rule becomes a numbered mask, `<PHONE_1>`; the mapping lives only in the
`Masker` of one request, in memory. The agent, the cache and the trace see masks; the client gets
its own values back (`unmask`, and `Unmasker` for the stream).

- **The rules**, in the order they run (a more specific rule first, so its digits are not taken by
  a looser one): an API token by its prefix (Anthropic `sk-ant-`, GitHub `ghp_` and its kin), a
  secret after its label, a password after its label, an AWS access key id, an e-mail address, an
  IBAN (a Ukrainian one by its form, any other by its check digits), a payment card (Luhn), a
  phone (the Ukrainian forms with a code of the numbering plan, `UA_CODE`; a general `+<digits>`
  form; the `(415) 555-2671` form), the Ukrainian taxpayer number.
- **A taxpayer number** (РНОКПП, ІПН) is ten digits whose checksum holds, not ten equal digits,
  whose first five digits (the day of birth) are not after today. After its label (`ІПН`, `ІНН`,
  `ИНН`, `РНОКПП`, `ДРФО`, `tax id`, `taxpayer`) it is always masked; right after a time word
  (`timestamp`, `exp`, `created_at`, `ttl`, `LastModifiedTime`, `at` …; the list is
  `_TIME_WORD`) it is seconds since 1970 and is left, and so is one side of a decimal point;
  with neither it is masked: a real number missed is worse than a number masked (patch 40.11).
- **A password** is a literal that follows `password`, `passwd`, `pwd` or `пароль` (a word of its
  own or the end of a name: `MasterUserPassword`, `DB_PASSWORD`) and a `:` or `=`: anything in
  quotes; without quotes, a value with a digit or a sign in it, up to white space, `;` or `&`; one
  word of letters only when the line ends with it. Not a password, because a review needs to read
  it: a reference or a placeholder (`!Ref …`, `{{resolve:…}}`, `${…}`, `<…>`, `****`), a keyword
  (`true`, `null`), a name or a call that says where the password comes from (`var.db_password`,
  `os.environ[…]`), the first word of a sentence (`Password: minimum 14 characters`).
- **Not masked**, stated in the README: twelve-digit AWS account ids, names, street addresses,
  tokens of other providers, a password with no label.
- **A mask the client typed** (`what does <PHONE_1> mean?`) is text: its number is reserved, so
  the masks this object makes never take it, and `unmask` replaces only the masks it made.
"""

import re
from collections.abc import Callable, Iterable
from datetime import date, timedelta

KINDS = (
    "EMAIL",
    "PHONE",
    "TAX_ID",
    "CARD",
    "IBAN",
    "AWS_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
)

MASK = re.compile(r"<(" + "|".join(KINDS) + r")_(\d+)>")
# the longest mask is "<PASSWORD_" plus digits; 16 characters leave room for four-digit numbers
HOLD_MAX = 16
_HOLD = re.compile(rf"<[A-Z0-9_]{{0,{HOLD_MAX - 1}}}$")

# Ukrainian taxpayer number (РНОКПП, ІПН): the tenth digit is (Σ dᵢ·wᵢ mod 11) mod 10 over the first
# nine digits with these weights. Source: uk.wikipedia.org, "Реєстраційний номер облікової картки
# платника податків", section on the check digit; the same rule at iban.pp.ua/check/rnokpp.
TAX_ID_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


# The number's first five digits are the day of birth, counted from this day (1 is 01.01.1900).
TAX_ID_DAY_ZERO = date(1899, 12, 31)


def tax_id_ok(digits: str) -> bool:
    """The checksum only; `Masker` also asks `tax_id_possible` and reads the words before it."""
    if len(digits) != 10 or not digits.isdigit():
        return False
    total = sum(int(d) * w for d, w in zip(digits[:9], TAX_ID_WEIGHTS, strict=True))
    return total % 11 % 10 == int(digits[9])


def tax_id_possible(digits: str, *, today: date | None = None) -> bool:
    """Not one digit ten times (`0000000000` passes the checksum), and not a birth after today."""
    if len(set(digits)) == 1:
        return False
    born = TAX_ID_DAY_ZERO + timedelta(days=int(digits[:5]))
    return born <= (today or date.today())


# The two digits after the 0 of a Ukrainian number: the mobile codes 50, 63, 66, 67, 68, 73, 75,
# 77, 91–99 and the geographic codes, whose first digit is 3–6 (44 is Kyiv). Source: the national
# numbering plan (Національний план нумерації України, kept by the regulator, НКЕК). The list
# changes when the plan does: a new code is added here and in the README.
UA_CODE = r"(?:[3-6]\d|7[357]|9[1-9])"


def _plus_phone_ok(text: str) -> bool:
    """A number written as `+<digits>` is a phone: any country's, but a Ukrainian one (`+380…`)
    only with a code of the numbering plan and nine digits after 380, however it is grouped.

    `+1111111111` is nobody's number. `+380 (0)67 123 45 67` and `+380(067)1234567` write the
    trunk zero a second time, in brackets; `+3800671234567`, with no bracket, is a digit long
    (review of patch 40.11: the strict Ukrainian rule alone left such real numbers unmasked).
    """
    digits = _digits(text)
    if len(set(digits)) == 1:
        return False
    if not digits.startswith("380"):
        return True
    national = digits[3:]
    if "(0" in text and national.startswith("0"):
        national = national[1:]
    return len(national) == 9 and re.fullmatch(UA_CODE, national[:2]) is not None


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def iban_ok(text: str) -> bool:
    """The check digits of an IBAN (ISO 13616): the number read with its first four characters
    moved to the end and every letter as 10–35 leaves 1 when divided by 97."""
    iban = text.replace(" ", "")
    if not 15 <= len(iban) <= 34 or not iban.isascii() or not iban.isalnum():
        return False
    moved = iban[4:] + iban[:4]
    return int("".join(str(int(ch, 36)) for ch in moved)) % 97 == 1


# a password's label: a word of its own or the end of a longer name (`MasterUserPassword`,
# `DB_PASSWORD`), then ":" or "="
_PASSWORD_LABEL = r"(?:password|passwd|pwd|пароль)[\"']?\s*[:=]\s*"
# what stands after the label and is a fact about the architecture, not a password
_KEYWORDS = frozenset({"true", "false", "null", "none", "nil", "yes", "no"})
# words of letters joined by "." or "_": a sentence's first word, a variable (`db_password`)
_WORDS = re.compile(r"[^\W\d_]+(?:[._][^\W\d_]+)*")
# a dotted name: `var.db_password`, `random_password.master.result`
_DOTTED_NAME = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)+")
# the start of a call or of a look-up: `getenv(`, `os.environ[`
_CALL = re.compile(r"[^\W\d][\w.]*[\[(]")


def _not_a_keyword(value: str) -> bool:
    return value.lower() not in _KEYWORDS


def _password_like(value: str) -> bool:
    """An unquoted value after a password's label is a literal password, not a keyword, a name
    that says where the password comes from, or the first word of a sentence about it."""
    if not _not_a_keyword(value):
        return False
    return not (
        _WORDS.fullmatch(value) or _DOTTED_NAME.fullmatch(value) or _CALL.match(value)
    )


# (kind, pattern, the group that is masked, a check of the masked text)
_Rule = tuple[str, re.Pattern[str], int, Callable[[str], bool] | None]
RULES: tuple[_Rule, ...] = (
    (
        "TOKEN",
        # a key that names itself by its prefix (patch 40.3): Anthropic, GitHub (classic and
        # fine-grained). The prefix alone ("the prefix sk-ant-") is too short to be one.
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:sk-ant-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{36,}|"
            r"github_pat_[A-Za-z0-9_]{22,})(?![A-Za-z0-9_-])"
        ),
        0,
        None,
    ),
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
        "PASSWORD",
        # in quotes: everything up to the closing quote, so a passphrase of several words is one
        # value. The unquoted rules below then find a mask after the label and leave it.
        re.compile(rf"(?i){_PASSWORD_LABEL}([\"'])(?![!{{$<*])([^\"'\n]{{3,}})\1"),
        2,
        _not_a_keyword,
    ),
    (
        "PASSWORD",
        # without quotes: the value runs to white space, a quote, ";" or "&" (a connection
        # string, a query string), and a final comma or full stop is prose. It is a password
        # only when `_password_like` says so.
        re.compile(
            rf"(?i){_PASSWORD_LABEL}[\"']?(?![!{{$<*])"
            r"([^\s\"';&]{3,}?)(?=[,.]?(?:[\s\"';&]|$))"
        ),
        1,
        _password_like,
    ),
    (
        "PASSWORD",
        # one word of letters is a password only when the line ends with it (`POSTGRES_PASSWORD:
        # example`); in the middle of a line it starts a sentence about the password.
        re.compile(rf"(?im){_PASSWORD_LABEL}([^\W\d_]{{3,}})(?=[,.]?[ \t]*\r?$)"),
        1,
        _not_a_keyword,
    ),
    (
        "AWS_KEY",
        re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"),
        0,
        None,
    ),
    (
        "EMAIL",
        # the look-behind lets a match start only where a run of these characters starts: from
        # inside the run it would reach the same "@", so without it a long run with no "@" is
        # tried from every character (quadratic; review of patch 40.3)
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
            r"\.[A-Za-z]{2,}"
        ),
        0,
        None,
    ),
    ("IBAN", re.compile(r"(?<![A-Za-z0-9])UA\d{2}(?: ?\d){25}(?!\d)"), 0, None),
    (
        "IBAN",
        # any other country (patch 40.3): two letters, two check digits, for some countries four
        # letters of a bank code, then digits; accepted only when the check digits hold. When
        # more groups of digits follow it ("… 0130 00 2026"), `_replace` tries it without them.
        re.compile(
            r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z]{4})?(?: ?\d){10,30}(?![A-Za-z0-9])"
        ),
        0,
        iban_ok,
    ),
    (
        "CARD",
        # 13–19 digits, in groups of four with one kind of separator (a space, a dash or a dot),
        # or in one run
        re.compile(r"(?<!\d)\d{4}([ .-]?)\d{4}\1\d{4}\1\d{1,7}(?!\d)"),
        0,
        lambda s: luhn_ok(_digits(s)),
    ),
    (
        "PHONE",
        # +380 / 00380 / 380 / 38 / none, then 0 and a code of the numbering plan (in brackets or
        # not, with a space or a dash between them or not), then the seven digits of the number
        # in any grouping
        re.compile(
            r"(?<![\w+])(?:(?:\+|00)?38[ -]?)?"
            rf"(?:0[ -]?\({UA_CODE}\)|\(0{UA_CODE}\)|0[ -]?{UA_CODE})"
            r"[ -]?\d(?:[ -]?\d){6}(?!\d)"
        ),
        0,
        None,
    ),
    # `+<digits>` in any grouping: another country's number, and a Ukrainian one written more
    # loosely than the rule above reads ("+380 (0)67 …", two spaces, " - "). `_plus_phone_ok`
    # holds a number that starts with 380 to the numbering plan, so "+3800671234567" and
    # "+38 (071) 123-45-67" are not phones here either.
    (
        "PHONE",
        re.compile(r"(?<![\w+])\+\d(?:[ \-()]{0,3}\d){6,14}(?!\d)"),
        0,
        _plus_phone_ok,
    ),
    # the North American way of writing one, with the area code in brackets (patch 40.3)
    (
        "PHONE",
        re.compile(r"(?<![\w+(])\(\d{3}\)[ -]?\d{3}[ -]\d{4}(?!\d)"),
        0,
        None,
    ),
    ("TAX_ID", re.compile(r"(?<!\w)\d{10}(?!\w)"), 0, tax_id_ok),  # and `_tax_id_here`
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


def last_masks(texts: Iterable[str]) -> dict[str, int]:
    """The highest `<KIND_n>` number per kind in the texts (a conversation's stored messages)."""
    last: dict[str, int] = {}
    for text in texts:
        for found in MASK.finditer(text):
            kind, number = found.group(1), int(found.group(2))
            last[kind] = max(last.get(kind, 0), number)
    return last


# how far back from a ten-digit number its words are read
_TAX_ID_WINDOW = 40
# a label up to 20 characters before the number, on its line: with it the number is always masked
_TAX_ID_LABEL = re.compile(
    r"(?i)(?<![^\W\d_])(?:(?:іпн|інн|инн|рнокпп|дрфо)(?![^\W\d_])|tax[ _-]?id|taxpayer)"
    r"[^\n]{0,20}$"
)
# a time word right before the number, as a word or as a key (`"exp": …`, `timestamp=…`,
# `created_at: …`, `updatedAt`): such a number is seconds since 1970. The word starts where a
# word starts ("update" and "format" are not time words), or ends a camel-case name with its
# capital: `LastModifiedTime`, `CreationDate`, `expiresAt` are the keys AWS itself prints
# (review of patch 40.11).
_TIME_WORD = re.compile(
    r"(?:(?i:(?<![^\W\d_])(?:timestamp|datetime|unixtime|mtime|ctime|atime|time|epoch|ts|ttl|"
    r"date|created|updated|modified|expires|expiration|expiry|exp|iat|nbf|since|until|at))|"
    r"(?<=[a-z])(?:At|Time|Timestamp|Date|Created|Updated|Modified|Expires|Expiration|Expiry))"
    r"[\"']?\s*[:=]?\s*[\"']?$"
)
# the ten digits are one side of a decimal point: seconds with a fraction (`1733600007.123456`),
# a fraction, a version. A full stop after a number in prose is followed by a space or the end.
_DECIMAL_BEFORE = re.compile(r"\d\.$")
_DECIMAL_AFTER = re.compile(r"\.\d")


def _tax_id_here(m: re.Match[str]) -> bool:
    """A checksum-valid ten-digit number is a taxpayer number where it stands: always after its
    label, never right after a time word, and otherwise yes (a real one missed is worse than a
    number masked). Ten equal digits and a birth after today never are (Petro, 08.12)."""
    if not tax_id_possible(m.group(0)):
        return False
    before = m.string[max(0, m.start() - _TAX_ID_WINDOW) : m.start()]
    if _DECIMAL_BEFORE.search(before) or _DECIMAL_AFTER.match(m.string, m.end()):
        return False
    if _TAX_ID_LABEL.search(before):
        return True
    return _TIME_WORD.search(before) is None


class Masker:
    """One per request: masks values and gives them back; the same value gets the same mask.

    `last` is the highest number already used per kind (a conversation's earlier turns): new masks
    start after it, so `<EMAIL_1>` of an earlier turn is never reused for another value.
    """

    def __init__(self, last: dict[str, int] | None = None) -> None:
        self._mask_of: dict[tuple[str, str], str] = {}
        self._originals: dict[str, str] = {}
        self._last: dict[str, int] = dict(last or {})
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
            if kind != "IBAN":
                return m.group(0)
            # the pattern is greedy: digits written after the IBAN were taken with it. Try it
            # without its last groups, the longest first.
            head = value
            while " " in head:
                head = head.rsplit(" ", 1)[0]
                if check(head):
                    return self._mask_for(kind, head) + value[len(head) :]
            return m.group(0)
        if kind == "PHONE" and _between_colons(m):
            return m.group(0)
        if kind == "TAX_ID" and not _tax_id_here(m):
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


def redact_for_memory(text: str) -> str:
    """As `redact`, with no number in a mask (`<EMAIL>`): for text that is stored and read by the
    model in a later request. That request numbers its own masks from 1 again, and a stored
    `<EMAIL_1>` repeated in the answer would be given back as the request's own first address."""
    return MASK.sub(lambda m: f"<{m.group(1)}>", redact(text))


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
