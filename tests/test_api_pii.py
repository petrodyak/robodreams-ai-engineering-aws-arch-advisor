"""PII masking (spec §10 "PII", Task 34.1)."""

import pytest

from src.api.guardrails.pii import KINDS, Masker, Unmasker, redact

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
