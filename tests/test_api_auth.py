"""Keys, key names, teams and demo mode (spec §7 "Keys", Task 31.1)."""

import pytest

from src.api.auth import Caller, KeyTable, resolve
from src.api.errors import ApiError

TABLE = KeyTable.parse(
    "demo:k-demo-0123456789:data-platform,pay-ci:k-pay-0123456789:payments"
)


def test_a_key_resolves_to_its_name_and_team():
    assert TABLE.find("k-pay-0123456789") == Caller(
        name="pay-ci", team="payments", demo=False
    )
    assert TABLE.by_name("demo") == Caller(
        name="demo", team="data-platform", demo=False
    )
    assert TABLE.names == ["demo", "pay-ci"]
    assert TABLE.teams == {"data-platform", "payments"}


def test_the_table_keeps_no_key_in_clear():
    assert "k-pay-0123456789" not in repr(vars(TABLE))
    assert "k-demo-0123456789" not in repr(TABLE)


def test_no_key_is_401_missing_key_and_a_wrong_one_401_unknown_key():
    with pytest.raises(ApiError) as missing:
        resolve(TABLE, None, None)
    assert (missing.value.status, missing.value.code) == (401, "missing_key")
    with pytest.raises(ApiError) as empty:
        resolve(TABLE, None, "")
    assert (empty.value.status, empty.value.code) == (401, "missing_key")
    with pytest.raises(ApiError) as wrong:
        resolve(TABLE, None, "k-nope")
    assert (wrong.value.status, wrong.value.code) == (401, "unknown_key")


def test_a_known_key_resolves_with_demo_mode_off():
    assert resolve(TABLE, None, "k-demo-0123456789") == Caller(
        name="demo", team="data-platform", demo=False
    )


def test_demo_mode_treats_a_request_without_a_key_as_the_demo_key():
    assert resolve(TABLE, "demo", None) == Caller(
        name="demo", team="data-platform", demo=True
    )


def test_demo_mode_does_not_accept_a_wrong_key():
    with pytest.raises(ApiError) as wrong:
        resolve(TABLE, "demo", "k-nope")
    assert (wrong.value.status, wrong.value.code) == (401, "unknown_key")


def test_demo_mode_still_resolves_another_teams_key():
    assert resolve(TABLE, "demo", "k-pay-0123456789").team == "payments"


def test_an_empty_table_refuses_every_key():
    empty = KeyTable.parse("")
    assert empty.names == [] and empty.find("anything") is None


K1 = "0123456789abcdef"  # 16 characters: the shortest key the table takes
K2 = "fedcba9876543210"


@pytest.mark.parametrize(
    "spec",
    [
        "a:b",
        f"a:{K1}:team,a:{K2}:team",
        "a::team",
        f"a:{K1}:Team!",
        f"a:{K1}:team,b:{K1}:team",
        f":{K1}:team",
        f"a:{K1}:team:x",
        "a:0123456789abcde:team",  # 15 characters
    ],
)
def test_a_malformed_table_is_refused(spec):
    with pytest.raises(ValueError):
        KeyTable.parse(spec)


def test_a_malformed_table_names_the_entry_but_never_the_key():
    with pytest.raises(ValueError) as caught:
        KeyTable.parse("a:secret-value:Team!")
    assert "secret-value" not in str(caught.value)


@pytest.mark.parametrize(
    "spec",
    [
        # name and key swapped: the key sits where the name goes, the name is too short for a key
        "secret-value-0123456:demo:data-platform",
        # key and team swapped: the key sits where the team goes
        "demo:data-platform:Secret-Value-0123456",
        "Secret-Value-0123456:demo-key-0123456789:data-platform",
    ],
)
def test_fields_in_the_wrong_order_are_refused_without_echoing_any_field(spec):
    with pytest.raises(ValueError) as caught:
        KeyTable.parse(spec)
    message = str(caught.value).lower()
    assert "secret-value" not in message and "entry 1" in message
