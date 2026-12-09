"""The memory seed of a team and the rebuild of the sandbox team (spec §7, D46, D47, Task 31.2)."""

import json

import pytest
from pydantic import ValidationError

from src.agent.store import MAX_RULES
from src.api.seed import (
    MemorySeed,
    apply_seed,
    load_seed,
    rebuild_sandbox,
    seed_hash,
)
from tests.agent_fixtures import memory_store


def test_the_committed_seeds_are_valid():
    dp = load_seed("data-platform")
    assert set(dp.facts) == {"region", "focus_pillars", "answer_style"}
    assert len(load_seed("payments").facts) == 1


def test_a_missing_seed_is_an_empty_memory(tmp_path):
    assert load_seed("data-platform", tmp_path) == MemorySeed()
    assert seed_hash("data-platform", tmp_path) == ""


def test_the_seed_hash_follows_the_files_bytes(tmp_path):
    path = tmp_path / "t1.json"
    path.write_text('{"facts": {"region": "eu-west-1"}}')
    first = seed_hash("t1", tmp_path)
    path.write_text('{"facts": {"region": "eu-west-2"}}')
    assert first and seed_hash("t1", tmp_path) not in ("", first)


@pytest.mark.parametrize(
    "facts",
    [
        {"owner": "someone"},
        {"region": "Frankfurt"},
        {"answer_style": "poetic"},
        {"focus_pillars": "Speed"},
    ],
)
def test_a_seed_fact_the_remember_tool_would_refuse_is_refused(tmp_path, facts):
    (tmp_path / "t1.json").write_text(json.dumps({"facts": facts}))
    with pytest.raises(ValidationError):
        load_seed("t1", tmp_path)


def test_more_rules_than_the_store_keeps_are_refused():
    with pytest.raises(ValidationError):
        MemorySeed(rules=[f"rule {i}" for i in range(MAX_RULES + 1)])


def test_an_unknown_top_level_field_is_refused():
    with pytest.raises(ValidationError):
        MemorySeed.model_validate({"facts": {}, "notes": "x"})


def test_apply_makes_the_facts_equal_to_the_seed():
    store = memory_store()
    store.set_fact("region", "us-east-1")
    store.set_fact("answer_style", "short")
    apply_seed(store, MemorySeed(facts={"region": "eu-central-1"}))
    assert store.facts() == {"region": "eu-central-1"}


def test_apply_twice_adds_no_second_rule():
    store = memory_store()
    seed = MemorySeed(rules=["End with a checklist."])
    apply_seed(store, seed)
    apply_seed(store, seed)
    assert store.rules() == ["End with a checklist."]


def test_rebuild_renames_the_sandbox_files_and_leaves_the_other_team(tmp_path):
    for n in ("data-platform.db", "data-platform.approvals.db", "payments.db"):
        (tmp_path / n).write_text(n)
    renamed = rebuild_sandbox("data-platform", tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "data-platform.approvals.db.prev",
        "data-platform.db.prev",
        "payments.db",
    ]
    assert sorted(p.name for p in renamed) == [
        "data-platform.approvals.db",
        "data-platform.db",
    ]


def test_rebuild_moves_the_wal_and_shm_files_too(tmp_path):
    for n in ("data-platform.db", "data-platform.db-wal", "data-platform.db-shm"):
        (tmp_path / n).write_text(n)
    rebuild_sandbox("data-platform", tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "data-platform.db-shm.prev",
        "data-platform.db-wal.prev",
        "data-platform.db.prev",
    ]


def test_rebuild_keeps_one_generation(tmp_path):
    (tmp_path / "data-platform.db").write_text("first")
    rebuild_sandbox("data-platform", tmp_path)
    (tmp_path / "data-platform.db").write_text("second")
    rebuild_sandbox("data-platform", tmp_path)
    assert (tmp_path / "data-platform.db.prev").read_text() == "second"
    assert not (tmp_path / "data-platform.db").exists()


def test_rebuild_with_no_files_does_nothing(tmp_path):
    assert rebuild_sandbox("data-platform", tmp_path) == []
    assert rebuild_sandbox("data-platform", tmp_path / "missing") == []


def test_rebuild_does_not_touch_a_team_whose_name_starts_the_same(tmp_path):
    (tmp_path / "data-platform-2.db").write_text("x")
    rebuild_sandbox("data-platform", tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["data-platform-2.db"]


def test_rebuild_moves_the_added_architectures_of_the_sandbox_team(tmp_path):  # 40.13
    added = tmp_path / "architectures"
    for team, name in (("data-platform", "a.json"), ("payments", "b.json")):
        (added / team).mkdir(parents=True)
        (added / team / name).write_text("{}")
    renamed = rebuild_sandbox("data-platform", tmp_path)
    assert (added / "data-platform.prev" / "a.json").is_file()
    assert not (added / "data-platform").exists()
    assert (added / "payments" / "b.json").is_file()
    assert added / "data-platform" in renamed


def test_rebuild_keeps_one_generation_of_the_added_architectures(tmp_path):  # 40.13
    folder = tmp_path / "architectures" / "data-platform"
    folder.mkdir(parents=True)
    (folder / "a.json").write_text("{}")
    rebuild_sandbox("data-platform", tmp_path)
    folder.mkdir()
    (folder / "c.json").write_text("{}")
    rebuild_sandbox("data-platform", tmp_path)
    prev = tmp_path / "architectures" / "data-platform.prev"
    assert sorted(p.name for p in prev.iterdir()) == ["c.json"]
