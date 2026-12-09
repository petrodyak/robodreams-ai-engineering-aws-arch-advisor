"""config/api.yaml and the environment → Settings (spec §7, §15, Task 31.1)."""

import logging
from pathlib import Path

import pytest
from dotenv import dotenv_values

from src.api.settings import KeyLimits, load_settings

ENV = {
    "API_KEYS": "demo:k-demo-0123456789:data-platform,pay-ci:k-pay-0123456789:payments",
    "DEMO_KEY_NAME": "demo",
}


def test_config_api_yaml_loads_with_the_values_of_the_plan():
    api = load_settings(ENV).api
    assert api.default_limits == KeyLimits(requests_per_minute=20, daily_usd=1.00)
    assert api.key_limits["demo"] == KeyLimits(requests_per_minute=20, daily_usd=0.50)
    # patch 40.4: the benchmark holds four requests in flight (task 40.4.4, Review Focus 3)
    assert api.key_limits["bench"] == KeyLimits(
        requests_per_minute=600, daily_usd=2.00, max_runs=4
    )
    assert (api.default_limits.max_runs, api.default_limits.max_jobs) == (2, 1)
    assert (api.requests_per_minute_all, api.failed_keys_per_minute) == (120, 30)
    assert (api.daily_usd_total, api.cancelled_call_usd) == (5.00, 0.001)
    assert (api.cache_ttl_s, api.cache_stale_s) == (3600, 86400)
    assert (api.ask_max_seconds, api.max_question_chars) == (90, 4000)
    assert (api.max_concurrent_runs, api.run_wait_s) == (4, 5)
    assert (api.max_concurrent_jobs, api.job_ttl_s) == (2, 86400)
    assert (api.circuit_failures, api.circuit_open_s) == (3, 30)
    assert (api.alert_window_s, api.alert_min_calls) == (300, 5)
    assert (api.alert_failure_share, api.alert_every_s) == (0.2, 30)
    assert (api.alert_error_share, api.alert_min_requests) == (0.2, 5)
    assert api.var_dir == Path("var/api")
    assert api.max_conversation_turns == 20  # step 41, design §5.1
    assert api.max_added_architectures == 10  # patch 40.13, design §5.2


def test_the_environment_switches(tmp_path):
    s = load_settings(
        {
            **ENV,
            "UI_ENABLED": "1",
            "REDIS_URL": "redis://redis:6379/0",
            "ALERT_WEBHOOK_URL": "http://hook",
            "FAULTS": "503:model",
            "OVERLAY": "adversarial",
            "CACHE": "off",
            "ANTHROPIC_API_KEY": "sk-x",
        }
    )
    assert s.ui_enabled and s.overlay and s.model_configured and not s.cache_enabled
    assert s.redis_url == "redis://redis:6379/0"
    assert s.alert_webhook_url == "http://hook"
    assert [(f.kind, f.tool) for f in s.faults] == [("503", "model")]


def test_the_defaults_of_a_bare_environment():
    s = load_settings({})
    assert s.keys.names == [] and s.demo_key_name is None and s.sandbox_team is None
    assert not s.ui_enabled and not s.overlay and not s.model_configured
    assert s.cache_enabled and s.faults == [] and s.alert_webhook_url is None
    assert s.redis_url == "redis://localhost:6379/0"


def test_a_team_without_a_folder_stops_the_start(tmp_path):
    (tmp_path / "data-platform").mkdir()
    with pytest.raises(ValueError, match="payments"):
        load_settings(ENV, registry=tmp_path)


def test_a_demo_key_name_that_names_no_key_stops_the_start():
    with pytest.raises(ValueError, match="DEMO_KEY_NAME"):
        load_settings({**ENV, "DEMO_KEY_NAME": "nobody"})


def test_a_malformed_key_table_stops_the_start():
    with pytest.raises(ValueError):
        load_settings({"API_KEYS": "a:b"})


def test_limits_for_a_key_that_does_not_exist_are_a_warning_and_no_keys_at_all_still_start(
    caplog,
):
    with caplog.at_level(logging.WARNING):
        s = load_settings({})
    assert "bench" in caplog.text and "demo" in caplog.text
    assert s.keys.names == []


def test_limits_for_falls_back_to_the_default():
    s = load_settings(ENV)
    assert s.limits_for("demo").daily_usd == 0.50
    assert s.limits_for("pay-ci") == s.api.default_limits


def test_the_sandbox_team_is_the_demo_keys_team_and_none_with_demo_mode_off():
    assert load_settings(ENV).sandbox_team == "data-platform"
    assert load_settings({**ENV, "DEMO_KEY_NAME": ""}).sandbox_team is None


def test_env_example_starts_in_demo_mode_with_a_key_for_each_team():
    env = {k: v for k, v in dotenv_values(".env.example").items() if v is not None}
    s = load_settings(env)
    assert s.sandbox_team == "data-platform"
    assert s.keys.teams == {"data-platform", "payments"}
    assert not s.model_configured


def _example_env() -> dict[str, str]:
    return {k: v for k, v in dotenv_values(".env.example").items() if v is not None}


def test_the_example_keys_next_to_a_model_key_are_a_warning_that_names_them(caplog):
    # patch 40.2: `cp .env.example .env` plus a model key is the README's quick start; the keys
    # are in a public repository, so whoever reaches the port can spend the model key
    with caplog.at_level(logging.WARNING):
        s = load_settings({**_example_env(), "ANTHROPIC_API_KEY": "sk-x"})
    assert s.model_configured
    assert "public example" in caplog.text
    assert "'demo'" in caplog.text and "'payments-example'" in caplog.text
    assert "replace-me" not in caplog.text  # a key's value never reaches the log


def test_the_example_keys_without_a_model_key_are_not_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        load_settings(_example_env())
    assert "public example" not in caplog.text


def test_keys_of_ones_own_next_to_a_model_key_are_not_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        load_settings({**ENV, "ANTHROPIC_API_KEY": "sk-x"})
    assert "public example" not in caplog.text


def test_var_dir_moves_the_team_databases_out_of_a_synced_folder(tmp_path):
    # F75: a sync client (OneDrive) moved an open SQLite file away; the databases go elsewhere
    s = load_settings({**ENV, "VAR_DIR": str(tmp_path / "state")})
    assert s.api.var_dir == tmp_path / "state"


def test_var_dir_expands_the_home_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    s = load_settings({**ENV, "VAR_DIR": "~/.local/state/aws-arch-advisor"})
    assert s.api.var_dir == tmp_path / ".local/state/aws-arch-advisor"


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_var_dir_keeps_the_one_of_config_api_yaml(value):
    assert load_settings({**ENV, "VAR_DIR": value}).api.var_dir == Path("var/api")


def test_env_example_leaves_var_dir_empty():
    assert dotenv_values(".env.example")["VAR_DIR"] == ""


def test_the_allowed_hosts_are_read_from_the_environment():  # patch 40.3
    from src.api.settings import LOCAL_HOSTS, parse_hosts

    assert load_settings({}).allowed_hosts == LOCAL_HOSTS
    assert parse_hosts(" Advisor.Example.com , api.example.com,") == frozenset(
        {"advisor.example.com", "api.example.com"}
    )
    assert parse_hosts(" , ") == LOCAL_HOSTS


# Task 40.4.1 (F103): a value that cannot work stops the start and names its field ---------------

BAD_VALUES = [
    ("default_limits.requests_per_minute", 0),
    ("default_limits.daily_usd", 0),
    ("default_limits.daily_usd", -1),
    ("default_limits.max_runs", 0),
    ("default_limits.max_jobs", 0),
    ("max_concurrent_runs", 0),
    ("max_concurrent_jobs", 0),
    ("ask_max_seconds", 0),
    ("run_wait_s", -1),
    ("max_question_chars", 0),
    ("max_body_bytes", 0),
    ("cache_ttl_s", -1),
    ("cache_stale_s", -1),
    ("job_ttl_s", 0),
    ("circuit_failures", 0),
    ("circuit_open_s", 0),
    ("alert_window_s", 0),
    ("alert_min_calls", 0),
    ("alert_failure_share", 0),
    ("alert_failure_share", 1.5),
    ("alert_every_s", 0),
    ("alert_error_share", 0),
    ("alert_error_share", 1.5),
    ("alert_min_requests", 0),
    ("daily_usd_total", 0),
    ("cancelled_call_usd", -0.001),
    ("requests_per_minute_all", 0),
    ("failed_keys_per_minute", 0),
    ("max_conversation_turns", 0),
    ("max_added_architectures", 0),
]


def _config_with(tmp_path: Path, dotted: str, value: object) -> Path:
    import yaml

    data = yaml.safe_load(Path("config/api.yaml").read_text(encoding="utf-8"))
    *parents, leaf = dotted.split(".")
    node = data
    for part in parents:
        node = node[part]
    node[leaf] = value
    path = tmp_path / "api.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize(("dotted", "value"), BAD_VALUES)
def test_a_value_that_cannot_work_stops_the_start(tmp_path, dotted, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as caught:
        load_settings(ENV, api_path=_config_with(tmp_path, dotted, value))
    assert dotted.split(".")[-1] in str(caught.value)


def test_an_alert_more_often_than_its_window_stops_the_start(tmp_path):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="alert_every_s"):
        load_settings(ENV, api_path=_config_with(tmp_path, "alert_every_s", 301))


@pytest.mark.parametrize(
    ("dotted", "value"),
    [
        ("cache_ttl_s", 0),
        ("run_wait_s", 0),
        ("alert_failure_share", 1),
        ("cancelled_call_usd", 0),
    ],
)
def test_the_edges_of_a_range_still_start(tmp_path, dotted, value):
    load_settings(ENV, api_path=_config_with(tmp_path, dotted, value))


def test_the_shipped_config_loads():
    load_settings(ENV)


def test_the_added_registry_is_an_absolute_folder_under_var_dir(tmp_path):  # 40.13
    s = load_settings({**ENV, "VAR_DIR": str(tmp_path / "var" / "api")})
    assert s.added_registry == (tmp_path / "var" / "api" / "architectures").resolve()
    relative = load_settings(ENV)  # var_dir of config/api.yaml is relative: var/api
    assert relative.added_registry.is_absolute()
    assert relative.added_registry == (Path("var/api") / "architectures").resolve()
