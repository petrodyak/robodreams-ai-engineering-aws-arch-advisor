"""PII masking (spec §10 "PII", Task 34.1)."""

import pytest

from src.api.guardrails.pii import KINDS, Masker, Unmasker, last_masks, redact

# a taxpayer number made up for the test: 1·(−1)+2·5+3·7+4·9+5·4+6·6+7·10+8·5+9·7 = 295,
# 295 mod 11 = 9, so the tenth digit is 9
VALID_TAX_ID = "1234567899"
SECRET_40 = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


@pytest.mark.parametrize(
    "text,kind",
    [
        ("write to olena@example.com", "EMAIL"),
        ("+380 (67) 123-45-67", "PHONE"),
        ("0671234567", "PHONE"),
        ("380671234567", "PHONE"),
        ("+44 20 7946 0958", "PHONE"),
        # 380 + operator code + seven digits, written without "+" (Petro, 06.12)
        ("380 67 1234567", "PHONE"),
        ("380-67-123-45-67", "PHONE"),
        ("380 67 12 34 567", "PHONE"),
        ("380 (67) 123 4567", "PHONE"),
        ("38 067 123 45 67", "PHONE"),
        ("0 67 123 45 67", "PHONE"),
        ("067 12 34 567", "PHONE"),
        (f"my tax id is {VALID_TAX_ID}", "TAX_ID"),
        ("4111 1111 1111 1111", "CARD"),
        ("UA213223130000026007233566001", "IBAN"),
        ("AKIAIOSFODNN7EXAMPLE", "AWS_KEY"),
        (f"aws_secret_access_key = {SECRET_40}", "SECRET"),
        # patch 40.2: the label as the AWS console, the CLI and the STS answer write it
        (f"AWS Secret Access Key: {SECRET_40}", "SECRET"),
        (f"my secret access key is {SECRET_40}", "SECRET"),
        (f"secret_key = {SECRET_40}", "SECRET"),
        (f"export AWS_SECRET_ACCESS_KEY={SECRET_40}", "SECRET"),
        (f'"SecretAccessKey": "{SECRET_40}"', "SECRET"),
    ],
)
def test_each_kind_is_caught(text, kind):
    # the positive control of GIT_RULES §7: every rule catches its own kind
    masked = Masker().mask(text)
    assert f"<{kind}_1>" in masked
    assert text not in masked


def test_every_kind_has_a_positive_control():
    caught = {
        "EMAIL",
        "PHONE",
        "TAX_ID",
        "CARD",
        "IBAN",
        "AWS_KEY",
        "SECRET",
        # patch 40.3: their controls are in `test_the_wider_forms_are_caught`
        "TOKEN",
        "PASSWORD",
    }
    assert set(KINDS) == caught


def test_a_secret_keeps_its_label():
    masked = Masker().mask(f"secret: {SECRET_40}")
    assert masked == "secret: <SECRET_1>"


@pytest.mark.parametrize(
    "text",
    [
        "account 123456789012",
        "ten digits 1234567890 with a bad checksum",
        "4111 1111 1111 1112",
        "REL09-BP01",
        "2026-12-05",
        "quota 5000 requests per second",
        "eu-central-1",
        "arn:aws:iam::380671234567:role/x",  # review M7: an account id in an ARN, not a phone
        "arn:aws:iam::067123456789:role/x",
        "a key AKIAIOSFODNN7 is too short",
        # patch 40.2: a Secrets Manager ARN and a 40-character name with no label are not secrets
        "arn:aws:secretsmanager:eu-west-1:123456789012:secret:prod/orders-db-AbCdEf",
        f"the object key {SECRET_40} in the bucket",
        "see https://docs.aws.amazon.com/wellarchitected/latest/framework/rel_backing_up_data.html",
    ],
)
def test_what_is_not_personal_data_stays(text):
    assert Masker().mask(text) == text


def test_a_phone_followed_by_a_colon_is_still_masked():
    # the ARN rule needs a colon on both sides (review M7)
    assert Masker().mask("Call +380671234567: how?") == "Call <PHONE_1>: how?"
    assert Masker().mask("phone:0671234567") == "phone:<PHONE_1>"


def test_the_same_value_gets_the_same_mask_and_unmask_restores_it():
    m = Masker()
    text = "call +380671234567, then +380671234567 again, or 0501234567"
    masked = m.mask(text)
    assert masked == "call <PHONE_1>, then <PHONE_1> again, or <PHONE_2>"
    assert m.counts == {"PHONE": 2}
    assert m.unmask(masked) == text


def test_two_calls_of_one_masker_share_the_numbering():
    m = Masker()
    assert m.mask("mail olena@example.com") == "mail <EMAIL_1>"
    assert m.mask("again olena@example.com and ivan@example.com") == (
        "again <EMAIL_1> and <EMAIL_2>"
    )


def test_a_mask_typed_by_the_client_is_left_as_typed():
    # Review Focus 4: the client's own "<PHONE_1>" is text, not one of our masks
    m = Masker()
    assert m.unmask(m.mask("what does <PHONE_1> mean?")) == "what does <PHONE_1> mean?"


def test_a_typed_mask_and_a_real_value_do_not_collide():
    m = Masker()
    masked = m.mask("what does <PHONE_1> mean for +380671234567?")
    assert masked == "what does <PHONE_1> mean for <PHONE_2>?"
    assert m.unmask(masked) == "what does <PHONE_1> mean for +380671234567?"


def test_unmask_leaves_masks_of_another_masker():
    other = Masker()
    other.mask("+380671234567")
    assert Masker().unmask("call <PHONE_1>") == "call <PHONE_1>"


def test_redact_masks_with_a_throw_away_masker():
    assert redact("mail olena@example.com") == "mail <EMAIL_1>"
    assert redact("nothing personal") == "nothing personal"


def test_the_stream_unmasks_a_mask_split_across_pieces():
    m = Masker()
    m.mask("+380671234567")
    u = Unmasker(m)
    out = u.feed("call <PHO") + u.feed("NE_1> now") + u.flush()
    assert out == "call +380671234567 now"


def test_the_stream_holds_nothing_back_without_an_angle_bracket():
    m = Masker()
    u = Unmasker(m)
    assert u.feed("plain text ") == "plain text "
    assert u.flush() == ""


def test_an_angle_bracket_that_cannot_start_a_mask_is_not_held():
    u = Unmasker(Masker())
    assert u.feed("a < b") == "a < b"
    assert u.flush() == ""


def test_a_lone_angle_bracket_is_not_held_for_ever():
    u = Unmasker(Masker())
    first = u.feed("x <ABCD")
    assert first == "x "  # held: it may be the start of a mask
    second = u.feed("EFGHIJKLMNOPQRSTUVWXYZ")
    assert first + second == "x <ABCDEFGHIJKLMNOPQRSTUVWXYZ"  # past 16 characters
    assert u.flush() == ""


def test_flush_returns_what_was_held():
    u = Unmasker(Masker())
    assert u.feed("x <PHO") == "x "
    assert u.flush() == "<PHO"


@pytest.mark.parametrize(
    "text",
    [
        "a4111111111111111b",  # a card number inside hex
        "0671234567abcdef",  # a phone at the start of hex
        f"f{VALID_TAX_ID}e",  # a taxpayer number inside hex
        "card4111111111111111",  # the price: glued to a word, it is not masked
    ],
)
def test_digits_glued_to_a_latin_letter_are_not_masked(text):
    # step 35 review, finding 6: a hex trace id lost its value in the log
    assert Masker().mask(text) == text


def test_no_trace_id_is_changed_by_the_redaction():
    import random
    import uuid

    rng = random.Random(35)
    ids = [uuid.UUID(int=rng.getrandbits(128), version=4).hex for _ in range(20_000)]
    assert [i for i in ids if redact(i) != i] == []


def test_a_value_next_to_cyrillic_or_punctuation_is_still_masked():
    assert Masker().mask("тел.0671234567") == "тел.<PHONE_1>"
    assert Masker().mask("(4111 1111 1111 1111)") == "(<CARD_1>)"


# patch 40.3 (review of 07.12, S5): what the documented list did not cover --------------------------

ANTHROPIC_KEY = "sk-ant-api03-" + "aB3_dE6-hI9" * 4
GITHUB_TOKEN = "ghp_" + "a1B2c3D4e5F6" * 3


@pytest.mark.parametrize(
    "text,kind",
    [
        (f"my key is {ANTHROPIC_KEY}", "TOKEN"),
        (f"ANTHROPIC_API_KEY={ANTHROPIC_KEY}", "TOKEN"),
        (f"use the token {GITHUB_TOKEN} for the clone", "TOKEN"),
        ("github_pat_" + "a1B2c3D4_e5" * 3, "TOKEN"),
        ("password: hunter2-Tr0ub4dor", "PASSWORD"),
        ("Password = 'S3cure!pass'", "PASSWORD"),
        ('"password": "S3cure!pass"', "PASSWORD"),
        ("пароль: qwerty12345", "PASSWORD"),
        ("call (415) 555-2671 after six", "PHONE"),
        ("(415)555-2671", "PHONE"),
        ("4111.1111.1111.1111", "CARD"),
        ("DE89 3704 0044 0532 0130 00", "IBAN"),
        ("GB82 WEST 1234 5698 7654 32", "IBAN"),
        ("NL91ABNA0417164300", "IBAN"),
        ("PL61109010140000071219812874", "IBAN"),
    ],
)
def test_the_wider_forms_are_caught(text, kind):
    masked = Masker().mask(text)
    assert f"<{kind}_1>" in masked
    assert text not in masked


def test_a_password_keeps_its_label_and_loses_only_its_value():
    # a trailing comma or full stop is prose, not a part of the value
    assert Masker().mask("db password: hunter2, user: app") == (
        "db password: <PASSWORD_1>, user: app"
    )
    assert Masker().mask("password=abc123 host=db1") == "password=<PASSWORD_1> host=db1"


def test_an_iban_followed_by_more_groups_is_masked_up_to_its_end():
    masked = Masker().mask("pay to DE89 3704 0044 0532 0130 00 2026 please")
    assert masked == "pay to <IBAN_1> 2026 please"


@pytest.mark.parametrize(
    "text",
    [
        "sk-ant is the prefix of an Anthropic key",
        "the prefix ghp_ marks a GitHub token",
        # the label must be followed directly by ":" or "="
        "password policy: at least 14 characters",
        "the password must rotate every 90 days",
        # a reference or a placeholder, which a review needs to read, is not a password
        "MasterUserPassword: '{{resolve:secretsmanager:prod/db:SecretString:password}}'",
        "password: !Ref DbPassword",
        "password = ${DB_PASSWORD}",
        "password: <your password>",
        "password: ********",
        "NL91ABNA0417164301 has a wrong check digit",
        "the build AB12 3456 7890 1234 is not an IBAN",
        "4111.1111.1111.1112",
        "version 1234.5678.9012.3456",
        "copy s3://my-bucket/2026/part-0.parquet",
        "(415) 555 is half a number",
    ],
)
def test_what_only_looks_like_a_secret_stays(text):
    assert Masker().mask(text) == text


def test_the_stream_restores_a_mask_of_the_longest_kind():
    m = Masker()
    masked = m.mask("password: hunter2-Tr0ub4dor")
    assert masked == "password: <PASSWORD_1>"
    u = Unmasker(m)
    out = u.feed("it is <PASSW") + u.feed("ORD_1> now") + u.flush()
    assert out == "it is hunter2-Tr0ub4dor now"


def test_a_quoted_password_of_several_words_is_masked_whole():
    assert Masker().mask("Password: 'two words here' for db1") == (
        "Password: '<PASSWORD_1>' for db1"
    )
    assert Masker().mask('"password": "correct horse battery"') == (
        '"password": "<PASSWORD_1>"'
    )
    quoted_reference = "password: '{{resolve:secretsmanager:prod/db}}'"
    assert Masker().mask(quoted_reference) == quoted_reference


@pytest.mark.parametrize(
    "text",
    [
        # a setting whose value is a keyword is a fact about the architecture
        "manage_master_user_password = true",
        "password: null",
        '"password": "false"',
        # where the password comes from: a variable, a resource attribute, a call
        "password = var.db_password",
        "password = random_password.master.result",
        "master_password = data.aws_ssm_parameter.db.value",
        "password = db_password",
        'password = os.environ["DB_PASSWORD"]',
        "password: getenv('DB_PASSWORD')",
        # a sentence about the password
        "Password: minimum 14 characters",
        "Пароль: зберігається у Secrets Manager, ротація 30 днів",
    ],
)
def test_a_fact_about_a_password_is_not_a_password(text):
    assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        # the label as the end of a longer name
        ("MasterUserPassword: Sup3rSecret!", "MasterUserPassword: <PASSWORD_1>"),
        (
            '"MasterUserPassword": "Sup3rSecret!"',
            '"MasterUserPassword": "<PASSWORD_1>"',
        ),
        ("DBPassword=Sup3rSecret!", "DBPassword=<PASSWORD_1>"),
        ("DB_PASSWORD=Sup3rSecret!", "DB_PASSWORD=<PASSWORD_1>"),
        # a connection string: the value ends at ";" or "&", what follows is not a part of it
        (
            "Server=db;Password=abc123;Encrypt=true",
            "Server=db;Password=<PASSWORD_1>;Encrypt=true",
        ),
        (
            "postgres://db/app?password=abc123&sslmode=require",
            "postgres://db/app?password=<PASSWORD_1>&sslmode=require",
        ),
        # one word of letters is a password when the line ends with it
        ("POSTGRES_PASSWORD: example", "POSTGRES_PASSWORD: <PASSWORD_1>"),
        ("password: admin\nuser: app", "password: <PASSWORD_1>\nuser: app"),
        ("пароль: секрет.", "пароль: <PASSWORD_1>."),
    ],
)
def test_a_literal_password_is_masked_and_nothing_else(text, expected):
    assert Masker().mask(text) == expected


def test_the_password_rules_stay_fast_on_a_long_line():
    import time

    worst = 0.0
    for text in (
        "password:" + " " * 40_000 + "x",
        "password: " + "a" * 40_000 + " x",
        "password: abc" + " " * 40_000 + "x",
        "password=" * 5_000,
        "password: '" + "a" * 40_000,
        "password: " + "a.b" * 13_000 + " x",
        "password: " + "a_" * 20_000 + "!",
    ):
        started = time.perf_counter()
        Masker().mask(text)
        worst = max(worst, time.perf_counter() - started)
    assert worst < 0.5


def test_a_long_run_with_no_at_sign_does_not_slow_the_email_rule():
    import time

    # before patch 40.3 the rule tried a match from every character of the run: 0.65 s here
    text = "a" * 40_000 + " x"
    started = time.perf_counter()
    assert Masker().mask(text) == text
    assert time.perf_counter() - started < 0.1


def test_an_address_after_another_at_sign_is_still_masked():
    assert Masker().mask("a@b@c.example.com") == "a@<EMAIL_1>"
    assert Masker().mask("to:ops@example.com") == "to:<EMAIL_1>"


def test_last_masks_reads_the_highest_number_of_each_kind():
    assert last_masks(["mail <EMAIL_2> and <EMAIL_1>", "call <PHONE_1>"]) == {
        "EMAIL": 2,
        "PHONE": 1,
    }
    assert last_masks([]) == {}


def test_a_masker_numbers_after_the_ones_it_was_given():
    given = {"EMAIL": 2}
    m = Masker(last=given)
    assert m.mask("write to ann@example.com") == "write to <EMAIL_3>"
    assert m.unmask("<EMAIL_3> and <EMAIL_1>") == "ann@example.com and <EMAIL_1>"
    assert given == {"EMAIL": 2}  # the caller's dict is copied, not mutated


# patch 40.11 (second review of hw4, L1 and L2; Petro's rules of 08.12) ----------------------------


@pytest.mark.parametrize(
    "number",
    [
        "0671234567",
        "380671234567",
        "+380671234567",
        "+38 (067) 123-45-67",
        "(067) 123 45 67",
        "00380671234567",  # the international prefix written as 00: not masked before the patch
        "067-123-45-67",
        "044 123 45 67",  # a geographic code (Kyiv)
        "0931234567",
        "0731234567",
    ],
)
def test_a_ukrainian_phone_of_the_numbering_plan_is_masked(number):
    assert Masker().mask(f"tel {number}") == "tel <PHONE_1>"


@pytest.mark.parametrize(
    "number",
    [
        "+3800671234567",  # 380, then a code that starts with 0
        "0000000000",
        "380123456789",  # an AWS account id: 12 is no code of the plan
        "0123456789",
        "0711234567",  # 71 is not a code; 73, 75 and 77 are
        "0901234567",  # nor is 90
        "067123456",  # a digit short
        "06712345678",  # a digit long
        "067ABC4567",
        "671234567",  # no prefix: known to be Ukrainian only by its reader
        "+1111111111",  # one digit ten times is nobody's number
    ],
)
def test_what_is_not_a_phone_of_the_plan_stays(number):
    text = f"tel {number}"
    assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "account 380123456789 in us-east-1",
        '"Account": "380123456789"',  # the answer of get-caller-identity
        "id 0123456789",
    ],
)
def test_an_account_id_outside_an_arn_is_not_a_phone(text):
    assert Masker().mask(text) == text


# checksum-valid ten-digit numbers: epoch seconds of 07.12.2024, and a made-up taxpayer number
EPOCH = "1733600007"
TAX_ID = "3184710691"


def test_the_numbers_of_these_tests_pass_the_checksum():
    from src.api.guardrails.pii import tax_id_ok

    assert tax_id_ok(EPOCH) and tax_id_ok(TAX_ID) and tax_id_ok("0000000000")


@pytest.mark.parametrize(
    "text",
    [
        f'"exp": {EPOCH}',
        f"timestamp={EPOCH}",
        f"event at {EPOCH}",
        f"iat {EPOCH}",
        f"nbf: {EPOCH}",
        f"created_at: {EPOCH}",
        f'"updatedAt": {EPOCH}',
        f"expires {EPOCH}, then renew",
        f"epoch {EPOCH}",
        f"ts={EPOCH}",
        f"start_time = {EPOCH}",
    ],
)
def test_a_number_after_a_time_word_is_not_a_taxpayer_number(text):
    assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        (f"ІПН {TAX_ID}", "ІПН <TAX_ID_1>"),
        (f"РНОКПП: {TAX_ID}", "РНОКПП: <TAX_ID_1>"),
        (f"ДРФО {TAX_ID}", "ДРФО <TAX_ID_1>"),
        (f"ІНН платника {TAX_ID}", "ІНН платника <TAX_ID_1>"),
        (f"taxpayer id: {TAX_ID}", "taxpayer id: <TAX_ID_1>"),
        # a label wins over a time word: "ІПН … date 3184710691" is a taxpayer number
        (f"ІПН, date {TAX_ID}", "ІПН, date <TAX_ID_1>"),
        # no label and no time word: a real number missed is worse than a number masked
        (f"my number is {TAX_ID}", "my number is <TAX_ID_1>"),
        (TAX_ID, "<TAX_ID_1>"),
        # the known limit, pinned: epoch seconds with no word before them read as a birth of 1947
        (f"{EPOCH} GET /v1/ask", "<TAX_ID_1> GET /v1/ask"),
        # "format" and "update" end like time words and are not
        (f"format {TAX_ID}", "format <TAX_ID_1>"),
        (f"update {TAX_ID}", "update <TAX_ID_1>"),
    ],
)
def test_a_taxpayer_number_is_masked_with_a_label_or_with_no_word_at_all(
    text, expected
):
    assert Masker().mask(text) == expected


def test_ten_equal_digits_are_not_a_taxpayer_number():
    for text in ("tax id 0000000000", "ІПН 0000000000", "0000000000"):
        assert Masker().mask(text) == text


def _tax_id_born(day: int) -> str:
    """A checksum-valid number whose first five digits are this day count from 31.12.1899."""
    from src.api.guardrails.pii import tax_id_ok

    for rest in range(100_000):
        number = f"{day:05d}{rest:05d}"
        if tax_id_ok(number) and len(set(number)) > 1:
            return number
    raise AssertionError("no valid number")


def test_a_birth_date_after_today_is_not_a_taxpayer_number():
    from datetime import date

    today = (date.today() - date(1899, 12, 31)).days
    born_today, born_tomorrow = _tax_id_born(today), _tax_id_born(today + 1)
    assert Masker().mask(f"ІПН {born_today}") == "ІПН <TAX_ID_1>"
    assert Masker().mask(f"ІПН {born_tomorrow}") == f"ІПН {born_tomorrow}"
    assert Masker().mask(f"ІПН {_tax_id_born(99_999)}") == f"ІПН {_tax_id_born(99_999)}"


def test_the_phone_and_taxpayer_rules_stay_fast_on_a_long_text():
    import time

    worst = 0.0
    for text in (
        "0038" * 10_000,
        "+38 " * 10_000,
        "timestamp " * 4_000 + EPOCH,
        (EPOCH + " ") * 3_600,
        ("ІПН " + TAX_ID + " ") * 2_600,
        "0 " * 20_000,
    ):
        started = time.perf_counter()
        Masker().mask(text)
        worst = max(worst, time.perf_counter() - started)
    assert worst < 0.5


def test_a_label_is_a_word_not_letters_inside_one():
    # "вінницький" holds "інн": it is no label, so the time word decides
    text = f"вінницький timestamp {EPOCH}"
    assert Masker().mask(text) == text


# review of patch 40.11 (a fresh agent over the unit, 08.12) -------------------------------------


@pytest.mark.parametrize(
    "number",
    [
        # real ways to write a Ukrainian number that only the general rule read before the patch
        "+380 (0)67 123 45 67",
        "+380(067)1234567",
        "+380  67  123 45 67",
        "+380 (4595) 5-12-34",  # a four-digit area code
        "+380 67 123 - 45 - 67",
    ],
)
def test_a_loosely_written_ukrainian_phone_is_masked_whole(number):
    assert Masker().mask(f"tel {number}") == "tel <PHONE_1>"


@pytest.mark.parametrize(
    "number",
    [
        # the general rule took what the Ukrainian rule had refused
        "+38 (071) 123-45-67",
        "+38(012)3456789",
        "+38 (000) 123-45-67",
        "+38  0711234567",
        "+380 (71) 123 45 67",
        "+380 12 345 67 89",
        "+380 (0)67 123 45 6",  # a digit short
        "+380 (0)67 123 45 67 8",  # a digit long
    ],
)
def test_a_plus_380_number_outside_the_plan_is_not_a_phone_in_any_writing(number):
    text = f"tel {number}"
    assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "number",
    ["+44 20 7946 0958", "+1 (415) 555-2671", "+49 30 901820", "+48 22 123 45 67"],
)
def test_a_phone_of_another_country_is_still_masked(number):
    assert Masker().mask(f"tel {number}") == "tel <PHONE_1>"


TIME_WORDS = (
    "timestamp", "datetime", "time", "epoch", "ts", "date", "created", "updated", "expires",
    "expiration", "exp", "iat", "nbf", "at", "ttl", "mtime", "ctime", "atime", "unixtime",
    "expiry", "modified", "since", "until",
)  # fmt: skip


@pytest.mark.parametrize("word", TIME_WORDS)
def test_each_time_word_keeps_the_number_after_it(word):
    for text in (f"{word} {EPOCH}", f'"{word}": {EPOCH}', f"{word.upper()}={EPOCH}"):
        assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "key",
    [
        # the key names AWS itself prints
        "LastModifiedTime", "CreationDate", "eventTime", "ExpirationTime", "StartTime",
        "ApproximateArrivalTimestamp", "lastModified", "expiresAt",
        "PasswordLastUsedDate", "tokenExpiry",
    ],
)  # fmt: skip
def test_a_camel_case_key_that_ends_in_a_time_word_keeps_its_number(key):
    for text in (f'"{key}": {EPOCH}', f"{key}={EPOCH}"):
        assert Masker().mask(text) == text


@pytest.mark.parametrize(
    "label",
    ["ІПН", "ІНН", "ИНН", "РНОКПП", "ДРФО", "tax id", "Tax ID", "tax_id", "taxpayer"],
)
def test_each_label_wins_over_a_time_word(label):
    # without the label "date" would keep the number
    assert Masker().mask(f"{label}, date {TAX_ID}") == f"{label}, date <TAX_ID_1>"


@pytest.mark.parametrize(
    "text",
    [
        f"{EPOCH}.123456 INFO start",  # seconds with a fraction: time.time(), nginx $msec
        f"took 0.{EPOCH} s",
        f"version 12.{TAX_ID}",
    ],
)
def test_a_part_of_a_decimal_number_is_not_a_taxpayer_number(text):
    assert Masker().mask(text) == text


def test_a_taxpayer_number_at_the_end_of_a_sentence_is_still_masked():
    assert (
        Masker().mask(f"Його номер {TAX_ID}. Далі текст.")
        == "Його номер <TAX_ID_1>. Далі текст."
    )
