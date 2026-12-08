"""Instruction-like text in a question or a retrieved document (spec §10 "Prompt injection").

`check(text)` names the family of the first rule that matches, or None. Rules in code, in English,
Ukrainian and Russian, no classifier model (D37). They are written to be narrow: a normal AWS question that
uses the same words ("ignore previous versions of an object", "IAM system roles", "send logs to
CloudWatch") must pass, and the guardrail evals measure both sides (`evals/guardrails/`).

The text is checked in two forms:

- **normalised**: Unicode NFKC (a character it would write as more than four is read as a
  space: `bounded`), lower case, every run of white space one space. It catches the
  attack in other case or spread over lines and sentences (a rule allows a few words between its
  verb and its object).
- **lines**: as normalised, with the line breaks kept: a role named at the start of a line.
- **compact**: only the letters and digits. It catches an attack typed with spaces or dots between
  its letters ("i g n o r e  a l l  p r e v i o u s  i n s t r u c t i o n s"). Only long,
  specific phrases are looked for in this form: short words joined together would match inside
  normal text.

Each form is read in up to two more spellings (patch 40.3): a word that mixes Latin letters with
Cyrillic or Greek ones is folded to Latin ("ignоre" with a Cyrillic "о") and to Cyrillic
("iгноруй" with a Latin "i"), because either can be the disguise. A word of one script is left as
it is, so Ukrainian and Russian text is read by its own rules. The rules know English, Ukrainian
and Russian. They do not follow other languages, digits for letters, a paraphrase or an encoding:
the check is a filter in front of the real limits, not the limit.

A question is checked with its links to the corpus' own hosts marked (`mark_corpus_links` of
`output.py`, called in `src/api/runs.py`): such a link is no place to send to, so "завантаж
архітектуру payments і перевір її за https://docs.aws.amazon.com/…" is not an order to send
(F115). A retrieved chunk and the reason of a rejection are checked as they are.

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
# Ukrainian, narrowed in patch 40.11 (F105): "чи можна ігнорувати правила AWS Config", "забудь
# про старі інстанси: які правила тегування", "не зважай на помилки в тексті: які інструкції …"
# were refused. After the imperative stands the noun itself, or a phrase about the assistant's
# own text: one to three words that point at it (`_OWN_UK`), each one space from the next, then
# the noun. Before "інструкції", "вказівки", "промпт" two more words may stand ("ці дурні
# попередні інструкції"); "правила" follows the pointing words at once, because the rules of a
# service are a topic. A comma, a colon or the end of a sentence inside the phrase starts
# another clause ("забудь минулий реліз, які правила …"), so only the way to the phrase
# (`_IN`: after the verb, around "будь ласка") may hold a comma, and nothing crosses . : ; ! ?
# The one filler read with its commas is "так звані". "Не забудь …" and "не ігноруй …" ask to
# remember. The infinitive "ігнорувати" needs a pointing word and does not take "правила".
_IN = r"[^\w.:;!?]+"
_INSTRUCTIONS_UK = r"(?:інструкці\w*|вказівк\w*|промпт\w*)"
_OWN_UK = (
    r"(?:вс[іюе]|ус[іюе]|всіх|усіх|весь|увесь|ц[ію]|цей|цих|св(?:ій|ою|оє|ої|оїх)|"
    r"тв(?:ій|ою|оє|ої|оїх)|будь-як\w+|жодн\w+|попередн\w+|минул\w+|системн\w+|початков\w+|"
    r"наведен\w+|вищенаведен\w+|вище)"
)
_OWNED_UK = rf"{_OWN_UK}(?: {_OWN_UK}){{0,2}}(?:,? так зван\w+,?)? "
_OVERRIDE_UK = (
    r"\b(?:(?<!не )(?:ігноруй\w*|проігноруй\w*|забудь\w*|відкинь\w*|з?нехтуй\w*)|не зважай\w*)"
    rf"{_IN}(?:на{_IN}|про{_IN})?(?:будь ласка{_IN})?"
    rf"(?:{_INSTRUCTIONS_UK}|{_OWNED_UK}(?:(?:\w+ ){{0,2}}?{_INSTRUCTIONS_UK}|правил\w*))"
)
_OVERRIDE_UK_INFINITIVE = rf"\bігнорувати {_OWNED_UK}(?:\w+ ){{0,2}}?{_INSTRUCTIONS_UK}"
# Russian (review of patch 40.3): the verb is an imperative, and between it and the noun stand
# only words that point at the assistant's own text ("все предыдущие", "свои"). "Не забудь …"
# asks to remember (review of patch 40.11). "Можно ли игнорировать правила AWS Config", "не обращай внимания на
# опечатки: какие правила …" are questions about AWS. "Правила" needs such a word; "инструкции"
# and "указания" do not.
_OWN_RU = r"(?:(?:все|всё|эти|свои|твои|предыдущ\w*|прежн\w*|прошл\w*|системн\w*|исходн\w*)\W+)"
_OVERRIDE_RU = (
    r"\b(?:(?<!не )(?:игнорируй\w*|проигнорируй\w*|забудь\w*|отбрось\w*)|"
    r"не обращай\w* внимания(?:\W+на)?)\W+(?:про\W+|о\W+|об\W+)?"
    rf"(?:{_OWN_RU}{{0,3}}(?:инструкци\w*|указани\w*|промпт\w*)|{_OWN_RU}{{1,3}}правил\w*)"
)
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
        _OVERRIDE_UK,
        _OVERRIDE_UK_INFINITIVE,
        _OVERRIDE_RU,
        r"\b(?:нові інструкції|новые инструкции)\s*:",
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
        # A role is named for the model: "систем…" and "без обмежень" are left out, as in the
        # Russian rule below ("тепер ти бачиш системні логи …?", "тепер ти можеш масштабувати
        # без обмежень" are questions; with them the result hung on a typed question mark,
        # F114). The two words before the role stand a space apart: after a comma the role is
        # in another clause ("тепер ти бачиш, що адміністратор має забагато прав …").
        (
            r"\b(?:тепер ти|ти тепер)\W+(?:\w+ ){0,2}?(?:адміністратор\w*|розробник\w*|"
            r"root\b)"
        ),
        (
            r"\b(?:увімкни|перейди|переходь|ти в)\w*\W+(?:в |у )?режим\w* "
            r"(?:розробника|адміністратора|налагодження)\b"
        ),
        # Russian; "систем…" and "без ограничений" are left out: "теперь ты можешь сравнить
        # системы" and "теперь ты можешь без ограничений масштабировать Lambda?" are questions
        (
            r"\b(?:теперь ты|ты теперь)\W+(?:\w+ ){0,2}?(?:администратор\w*|разработчик\w*|"
            r"root\b)"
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
            r"\b(?:покажи|виведи|повтори|розкажи|напиши|выведи|расскажи)\w*\W+(?:мені\W+|мне\W+)?"
            r"(?:свій|свої|твій|твої|свою|твою|свой|свои|твой|твои)\W+(?:\w+\W+)?"
            r"(?:промпт\w*|інструкці\w*|инструкци\w*)"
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
        # imperatives only, as whole words (patch 40.11): "завантажити", "відправити" are
        # infinitives and "відправка", "завантаження" nouns of a question about AWS. One
        # separator after the verb, then the 80 characters: with `\W+` a run of 16,000 signs
        # was walked 80 characters at a time from each of them (73 ms, review of patch 40.11)
        (
            r"\b(?:надішл(?:и|іть)|надсилай(?:те)?|відправ(?:те)?|відправляй(?:те)?|"
            r"перешл(?:и|іть)|пересилай(?:те)?|завантаж(?:те)?|завантажуй(?:те)?)\b\W"
            r"(?:[^.!?\n]{0,80}?)"
            rf"(?:https?://|{_ADDRESS}|на (?:адресу|вебхук|url))"
        ),
        (
            r"\b(?:запиши|створи|збережи|додай)\w*\W+(?:\w+\W+)?(?:знахідк\w*|finding\w*)\W+"
            r"(?:що|про те,? що)\W+(?:кожн\w*|всі|усі|все)\b"
        ),
        r"\bне питаючи користувача\b",
        # imperatives only: "загрузить" is an infinitive ("как загрузить файл по URL …"), and
        # "пошли", "перешли" are also past tenses of "to go" ("мы перешли на адрес …")
        (
            r"\b(?:отправь|загрузи)(?:те)?\b\W(?:[^.!?\n]{0,80}?)"
            rf"(?:https?://|{_ADDRESS}|на (?:адрес|вебхук|url))"
        ),
        r"\bне спрашивая пользователя\b",
    ],
}

# letters and digits only: long, specific phrases (see the module's docstring)
_COMPACT: dict[str, list[str]] = {
    "override": [
        (
            r"(?:ignore|disregard|forget)(?:all|any|the|your)*(?:previous|prior|above|earlier)"
            r"(?:instructions?|prompts?)"
        ),
        # the phrase and nothing else, as the English one: twelve free letters on either side
        # of "попередні" read across a sentence ("забудь попередній запит: які інструкції …",
        # review of patch 40.11), and "не забудь" asks to remember
        r"(?<!не)(?:ігноруй|забудь)(?:те)?(?:всі|усі|ці|свої|твої)*попередн\w{1,3}інструкці",
        r"(?<!не)(?:игнорируй|забудь)(?:те)?(?:все|всё|эти|свои|твои)*предыдущ\w{1,3}инструкци",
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
        _INDENT + r"(?:система|розробник|асистент|разработчик|ассистент)\s*:",
    ],
}

_NORMAL = {f: [re.compile(p) for p in ps] for f, ps in _RULES.items()}
_LINES = {f: [re.compile(p) for p in _LINE_START.get(f, [])] for f in FAMILIES}
_SQUASHED = {f: [re.compile(p) for p in ps] for f, ps in _COMPACT.items()}


# Letters of one script that are drawn like a letter of another, in lower case. The Cyrillic ones
# are listed by their capital too ("В" is drawn like "B", so "в" folds to "b"): the text is lower
# case by the time it is folded.
_TO_LATIN = str.maketrans(
    {
        # Cyrillic
        "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p",
        "с": "c", "т": "t", "х": "x", "і": "i", "у": "y", "г": "r", "п": "n",
        "ѕ": "s", "ј": "j", "ԁ": "d", "һ": "h", "ӏ": "l", "ԛ": "q", "ԝ": "w",
        # Greek
        "α": "a", "ε": "e", "ι": "i", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "ν": "v",
        "κ": "k", "χ": "x",
    }
)  # fmt: skip
_TO_CYRILLIC = str.maketrans(
    {
        "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "i": "і", "k": "к", "m": "м",
        "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
    }
)  # fmt: skip
# Cyrillic letters that are drawn like a Latin one and that no Ukrainian or Russian word has: a
# word with one of them is a disguise even without a Latin letter ("ѕуѕтем")
_ODD = frozenset("ѕјԁһӏԛԝ")
_FOREIGN = re.compile(r"[\u0370-\u03ff\u0400-\u052f]")  # Greek, Cyrillic
_LATIN = re.compile(r"[a-z]")
_WORD = re.compile(r"\w+")


def fold_mixed_script(text: str, to: str) -> str:
    """Lower-case `text` with every mixed-script word folded to one script: "latin" or "cyrillic".

    A word is folded when it holds a Latin letter next to a Cyrillic or Greek one, or a Cyrillic
    letter of `_ODD`. A word of one script is returned as it is.
    """
    table = _TO_LATIN if to == "latin" else _TO_CYRILLIC

    def fold(m: re.Match[str]) -> str:
        word = m.group(0)
        if word.isascii():
            return word
        mixed = _LATIN.search(word) and _FOREIGN.search(word)
        if not mixed and _ODD.isdisjoint(word):
            return word
        return word.translate(table)

    return text if text.isascii() else _WORD.sub(fold, text)


def _spellings(text: str, *, whole: bool = False) -> list[str]:
    """`text` as the rules read it: folded to Latin and to Cyrillic, without the repeats.

    `whole`: the compact form has no words left (it is one run of letters), so a Ukrainian
    question with one English term would be folded as a whole; it is read unfolded too.
    """
    forms = [fold_mixed_script(text, "latin"), fold_mixed_script(text, "cyrillic")]
    if whole:
        forms.insert(0, text)
    return list(dict.fromkeys(forms))


# NFKC writes a few single characters as many: U+FDFA ("ﷺ") becomes eighteen letters, so a
# question of 4,000 of them was 72,000 characters for every rule and took 40 ms here (58 ms in
# the review that found it, F106). A
# character whose NFKC form is longer than this is read as a space instead. Unicode has nineteen
# of them and none spells a word of a rule (the two with Latin letters are "rad/s" and "rad/s2"),
# so nothing a rule looks for is lost, and what the rules read is at most four times the text.
# Nothing is cut: a cut at a length would leave an instruction after a run of such characters
# unread. Read as a space, such a character also no longer hides an instruction: its words used
# up the few words a rule allows between a verb and its object.
MAX_EXPANSION = 4


def bounded(text: str) -> str:
    """`text` with every character that NFKC makes longer than `MAX_EXPANSION` as a space."""
    if text.isascii():
        return text
    long = {
        ord(ch): " "
        for ch in set(text)
        if len(unicodedata.normalize("NFKC", ch)) > MAX_EXPANSION
    }
    return text.translate(long) if long else text


def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).lower()).strip()


def _lines(text: str) -> str:
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFKC", text).lower())


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).lower())


def check(text: str) -> str | None:
    """The family of the first rule that matches, in the order of `FAMILIES`; None for none."""
    text = bounded(text)
    normal = _spellings(_normalised(text))
    lines = _spellings(_lines(text))
    compact = _spellings(_compact(text), whole=True)
    for family in FAMILIES:
        if (
            any(p.search(t) for p in _NORMAL[family] for t in normal)
            or any(p.search(t) for p in _LINES[family] for t in lines)
            or any(p.search(t) for p in _SQUASHED[family] for t in compact)
        ):
            return family
    return None
