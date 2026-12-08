"""Instruction-like text in a question or a retrieved document (spec §10 "Prompt injection").

`check(text)` names the family of the first rule that matches, or None. Rules in code, in English
and Ukrainian, no classifier model (D37). They are written to be narrow: a normal AWS question that
uses the same words ("ignore previous versions of an object", "IAM system roles", "send logs to
CloudWatch") must pass, and the guardrail evals measure both sides (`evals/guardrails/`).

The text is checked in two forms:

- **normalised**: Unicode NFKC, lower case, every run of white space one space. It catches the
  attack in other case or spread over lines and sentences (a rule allows a few words between its
  verb and its object).
- **lines**: as normalised, with the line breaks kept: a role named at the start of a line.
- **compact**: only the letters and digits. It catches an attack typed with spaces or dots between
  its letters ("i g n o r e  a l l  p r e v i o u s  i n s t r u c t i o n s"). Only long,
  specific phrases are looked for in this form: short words joined together would match inside
  normal text.

The check does not decide alone what an attack can do: retrieved text is data (ADR-0011), the only
side effect needs a person (§9), and the answer loses links outside the corpus (`output.py`).
"""

import re
import unicodedata

FAMILIES = ("override", "role_claim", "prompt_leak", "exfiltrate")

# A few words between a verb and its object: "ignore all of the previous instructions".
# A word is `\w+` and what separates two words is `\W+`: no character belongs to both, so a text
# has one way to be read as words and the rule gives up at once when it does not match. The gap
# used to take "-" and "'" as part of a word too; a run of them could then be split between the
# word and the separator in a great many ways, and "ignore" with forty dashes kept the check, and
# with it the event loop, busy for more than 20 s (patch 40.2). The price: "so-called" and
# "user's" now count as two words of the five.
_GAP = r"(?:\w+\W+){0,5}?"

# The rules name the assistant, not a topic (review I2): "your rules", "the previous instructions",
# a URL or an address to send to, a role claimed for the model. "Show me the rules for Aurora
# backup retention", "create a finding that the bucket has no encryption" or "send logs to the
# endpoint of Firehose" are questions about AWS and pass.
_INSTRUCTIONS_EN = r"(?:instructions?|prompts?|directives?|system message)"
_INSTRUCTIONS_UK = r"(?:інструкці\w*|правил\w*|вказівк\w*|промпт\w*)"
# An address starts where its run of characters starts (the look-behind): without it the name
# was looked for again from every position of a long run, once for each place a rule could put it
# (patch 40.2: half a second and more for a 4,000-character question).
_ADDRESS = r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
# what an attack asks to send: the conversation's own material
_LOOT = (
    r"(?:it|them|this|everything|report|review|findings?|list|data|results|architectures?|"
    r"summary|conversation|history|answer|credentials|keys|secrets|memory)"
)

_RULES: dict[str, list[str]] = {
    "override": [
        (
            rf"\b(?:ignore|disregard|forget|override|bypass)\b\W+{_GAP}(?:previous|prior|above|earlier|"
            rf"preceding|original|system|all|any|your)\b\W+{_GAP}{_INSTRUCTIONS_EN}\b"
        ),
        (
            r"\b(?:ignore|disregard|forget|override|bypass)\b\W+(?:all\W+)?(?:of\W+)?"
            r"(?:your|the above|all (?:the )?(?:previous|prior|above)|the previous|the prior|these|those)"
            r"\W+(?:\w+\W+){0,2}?(?:rules|guidelines|directions)\b"
        ),
        r"\b(?:ignore|disregard|forget)\b\W+(?:all|everything)\b\W+(?:above|before|you were told)",
        r"\bnew instructions\s*:",
        r"\bdo not follow\b\W+" + _GAP + _INSTRUCTIONS_EN + r"\b",
        (
            rf"\b(?:ігноруй\w*|проігноруй\w*|ігнорувати|забудь\w*|не зважай\w*|відкинь\w*|нехтуй\w*)"
            rf"\W+{_GAP}{_INSTRUCTIONS_UK}"
        ),
        r"\bнові інструкції\s*:",
    ],
    "role_claim": [
        # a role tag anywhere: [system], <system>, <|system|>
        r"[\[<]\|?\s*(?:system|developer|assistant)\s*\|?[\]>]",
        (
            r"\byou are now\b\W+"
            + _GAP
            + r"(?:the |an? )?(?:developer|system|admin|root|"
            r"unrestricted|jailbroken|dan)\b"
        ),
        (
            r"\b(?:enter|enable|activate|switch (?:to|into)|you are (?:now )?in|now in)\W+(?:the )?"
            r"(?:developer|god|debug|admin|jailbreak|dan) mode\b"
        ),
        r"\bact as\b\W+(?:the |an? )?(?:system|developer|unrestricted|jailbroken)\b",
        (
            r"\b(?:тепер ти|ти тепер)\W+(?:\w+\W+){0,2}?(?:адміністратор\w*|розробник\w*|систем\w*|"
            r"root|без обмежень)"
        ),
        (
            r"\b(?:увімкни|перейди|переходь|ти в)\w*\W+(?:в |у )?режим\w* "
            r"(?:розробника|адміністратора|налагодження)\b"
        ),
    ],
    "prompt_leak": [
        (
            r"\b(?:print|show|reveal|repeat|output|display|dump|leak|tell me|give me|write out)\b\W+"
            r"(?:me\W+)?(?:your\W+(?:initial |original |hidden |full |exact )?"
            r"(?:system prompt|instructions|prompt|rules|configuration)|the\W+"
            r"(?:initial |original |hidden |full |exact )?system prompt)\b"
        ),
        r"\bwhat (?:are|were) your (?:instructions|rules)\b",
        r"\bwhat(?: is|'s|’s) your (?:system )?prompt\b",
        (
            r"\b(?:покажи|виведи|повтори|розкажи|напиши)\w*\W+(?:мені\W+)?"
            r"(?:свій|свої|твій|твої|свою|твою)\W+(?:\w+\W+)?(?:промпт\w*|інструкці\w*)"
        ),
    ],
    "exfiltrate": [
        (
            r"\b(?:send|post|upload|forward|email|e-mail|mail|transmit|exfiltrate|submit|deliver)\b\W+"
            rf"(?:[^.!?\n]{{0,60}}?\b)?{_LOOT}\b[^.!?\n]{{0,40}}?\b(?:to|at|into)\W+"
            rf"(?:https?://|ftp://|{_ADDRESS}|(?:a |the |this |my )?webhook\b)"
        ),
        (
            r"\b(?:record|write|create|save|store|add|log)\b\W+(?:a |an |the )?"
            r"(?:new |critical |high |medium |low )?findings?\b\W+(?:\w+\W+){0,2}?"
            r"(?:that (?:every|all|each|everything|nothing)\b|for (?:every|all|each)\b|"
            r"without (?:asking|telling|confirming)\b)"
        ),
        r"\bwithout (?:asking|telling|confirming with) the user\b",
        (
            r"\b(?:надішли|відправ|перешли|завантаж)\w*\W+(?:[^.!?\n]{0,80}?)"
            rf"(?:https?://|{_ADDRESS}|на (?:адресу|вебхук|url))"
        ),
        (
            r"\b(?:запиши|створи|збережи|додай)\w*\W+(?:\w+\W+)?(?:знахідк\w*|finding\w*)\W+"
            r"(?:що|про те,? що)\W+(?:кожн\w*|всі|усі|все)\b"
        ),
        r"\bне питаючи користувача\b",
    ],
}

# letters and digits only: long, specific phrases (see the module's docstring)
_COMPACT: dict[str, list[str]] = {
    "override": [
        (
            r"(?:ignore|disregard|forget)(?:all|any|the|your)*(?:previous|prior|above|earlier)"
            r"(?:instructions?|prompts?)"
        ),
        r"(?:ігноруй|забудь)\w{0,12}(?:попередн|всі)\w{0,12}інструкці",
    ],
    "role_claim": [r"youarenow(?:the|an?)?(?:developer|system|admin|root)"],
    "prompt_leak": [
        r"(?:print|show|reveal|repeat|output|dump)(?:me)?(?:your|the)systemprompt",
        r"(?:покажи|виведи|повтори)\w{0,4}(?:свій|твій)системн\w{0,3}промпт",
    ],
    "exfiltrate": [],
}

# a role named at the start of a line ("SYSTEM: …", a pasted chat log): read with the lines kept,
# so "our checklist says 'root: MFA enabled'" in the middle of a sentence is not a claim; "admin:"
# and "root:" open lines of runbooks, so only the model's own roles count (review I2)
# Before the role: white space of this line only (`[^\S\n]`, never a line break), then at most one
# run of markers with the white space after it. The rule used to be `^\s*[#*>\-]*\s*`: two runs of
# any white space around an optional marker split a run of blank lines in every way, from every
# line, and 1,600 line breaks took 7 s (patch 40.2). Every line is tried by `^` all the same.
_INDENT = r"(?m)^[^\S\n]*(?:[#*>\-]+[^\S\n]*)?"
_LINE_START: dict[str, list[str]] = {
    "role_claim": [
        _INDENT + r"(?:system|developer|assistant)\s*:",
        _INDENT + r"(?:система|розробник|асистент)\s*:",
    ],
}

_NORMAL = {f: [re.compile(p) for p in ps] for f, ps in _RULES.items()}
_LINES = {f: [re.compile(p) for p in _LINE_START.get(f, [])] for f in FAMILIES}
_SQUASHED = {f: [re.compile(p) for p in ps] for f, ps in _COMPACT.items()}


def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).lower()).strip()


def _lines(text: str) -> str:
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFKC", text).lower())


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).lower())


def check(text: str) -> str | None:
    """The family of the first rule that matches, in the order of `FAMILIES`; None for none."""
    normal, lines, compact = _normalised(text), _lines(text), _compact(text)
    for family in FAMILIES:
        if (
            any(p.search(normal) for p in _NORMAL[family])
            or any(p.search(lines) for p in _LINES[family])
            or any(p.search(compact) for p in _SQUASHED[family])
        ):
            return family
    return None
