"""The image and the compose file, checked as text: CI has no Docker (spec §15, Task 31.6)."""

import re
from pathlib import Path

import yaml

DOCKERFILE = Path("Dockerfile").read_text(encoding="utf-8")
LINES = [line.strip() for line in DOCKERFILE.splitlines()]


def _first(pattern: str) -> int:
    return next(i for i, line in enumerate(LINES) if re.search(pattern, line))


def test_the_image_does_not_run_as_root_and_uses_the_exec_form():
    assert re.search(r"^USER (?!root)\S+", DOCKERFILE, re.MULTILINE)
    assert re.search(r"^CMD \[", DOCKERFILE, re.MULTILINE)
    assert "--factory" in DOCKERFILE and "0.0.0.0" in DOCKERFILE


def test_dependencies_are_installed_before_the_code_is_copied():
    sync = _first(r"uv sync .*--locked.*--no-install-project")
    assert _first(r"^COPY .*uv\.lock") < sync < _first(r"^COPY .*src/")
    assert "--no-dev" in LINES[sync]


def test_the_index_is_warmed_at_build_time_after_the_code_and_data():
    warm = _first(r"src\.api\.warm")
    assert LINES[warm].startswith("RUN")
    for path in ("src/", "config/", "data/rag/chunks.jsonl"):
        assert _first(rf"^COPY .*{re.escape(path)}") < warm


def test_the_image_carries_what_the_service_reads():
    copied = " ".join(line for line in LINES if line.startswith("COPY"))
    for path in (
        "src/",
        "config/",
        "prompts/",
        "architectures/",
        "data/rag/chunks.jsonl",
        "data/agent/",
        "data/gold/",
        "data/api/",
    ):
        assert path in copied, path


def test_compose_has_the_service_and_redis_with_health_checks():
    compose = yaml.safe_load(Path("compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert set(services) == {"api", "redis"}
    for service in services.values():
        assert service["healthcheck"]["test"]
    api = services["api"]
    assert api["environment"]["REDIS_URL"] == "redis://redis:6379/0"
    assert api["depends_on"]["redis"]["condition"] == "service_healthy"
    assert any(v.endswith(":/app/var") for v in api["volumes"])
    assert "healthz" in " ".join(api["healthcheck"]["test"])
    assert services["redis"]["image"].startswith("redis:7")


def test_a_clean_clone_starts_from_the_example_env_and_a_real_env_overrides_it():
    api = yaml.safe_load(Path("compose.yaml").read_text(encoding="utf-8"))["services"][
        "api"
    ]
    files = api["env_file"]
    assert files[0] == {"path": ".env.example", "required": True}
    assert files[1] == {"path": ".env", "required": False}


def test_env_and_var_are_not_copied_into_the_image():
    ignored = Path(".dockerignore").read_text(encoding="utf-8").split()
    for entry in (".env", "var/", ".git", ".venv"):
        assert entry in ignored, entry


def test_the_uv_cache_is_not_left_in_the_image():  # review M5
    assert re.search(r"^\s*UV_NO_CACHE=1", DOCKERFILE, re.MULTILINE)


def test_the_port_is_published_on_the_local_interface_only():
    # review M6: until the limits of step 32, anyone who reaches the port spends the model key
    api = yaml.safe_load(Path("compose.yaml").read_text(encoding="utf-8"))["services"][
        "api"
    ]
    assert api["ports"] == ["127.0.0.1:8000:8000"]


def test_the_container_keeps_its_databases_on_the_volume_whatever_env_says():
    # a VAR_DIR in .env names a folder of the host; inside the container it must be the volume
    api = yaml.safe_load(Path("compose.yaml").read_text(encoding="utf-8"))["services"][
        "api"
    ]
    assert api["environment"]["VAR_DIR"] == "/app/var/api"


def _compose() -> dict:
    return yaml.safe_load(Path("compose.yaml").read_text(encoding="utf-8"))


def _seconds(duration: str) -> int:
    assert re.fullmatch(r"\d+s", duration), duration
    return int(duration[:-1])


def test_both_services_come_back_after_a_crash_or_a_reboot():  # patch 40.2
    for name, service in _compose()["services"].items():
        assert service["restart"] == "unless-stopped", name


def test_a_stop_gives_a_question_in_flight_time_to_end_and_the_service_time_to_shut_down():
    # patch 40.2. Docker kills a container 10 s after SIGTERM unless told otherwise, and uvicorn
    # waits for open connections with no limit before it runs the lifespan shutdown: with a
    # question in flight the shutdown never ran, so the trace line was lost and the budget
    # reservation stayed booked. The order that makes it run: the longest question < uvicorn's
    # limit < Docker's. The longest question waits for a run slot, runs its time, and may end a
    # tool call that began just before the time ran out.
    api = yaml.safe_load(Path("config/api.yaml").read_text(encoding="utf-8"))
    agent = yaml.safe_load(Path("config/agent.yaml").read_text(encoding="utf-8"))
    longest = (
        api["run_wait_s"] + api["ask_max_seconds"] + agent["limits"]["tool_timeout_s"]
    )
    flag = re.search(r'"--timeout-graceful-shutdown", "(\d+)"', DOCKERFILE)
    assert flag, "the CMD sets no limit for uvicorn's graceful shutdown"
    graceful = int(flag.group(1))
    grace = _seconds(_compose()["services"]["api"]["stop_grace_period"])
    assert longest < graceful
    assert (
        graceful + 10 <= grace
    )  # the lifespan shutdown settles budgets (5 s each at most)


def test_redis_keeps_the_budgets_and_the_job_records_on_a_volume():
    # patch 40.2: without it `docker compose down && up` zeroed every key's spend of the day and
    # dropped the job records that tell a client its job was interrupted
    compose = _compose()
    redis = compose["services"]["redis"]
    assert "redis-data:/data" in redis["volumes"]
    assert "redis-data" in compose["volumes"]
    command = redis["command"]
    assert command[command.index("--appendonly") + 1] == "yes"


def test_the_example_env_leaves_the_host_names_at_the_local_ones():
    # patch 40.3: compose.yaml passes .env.example whole (env_file), and its port is published on
    # 127.0.0.1 only, so the default (localhost, 127.0.0.1, [::1]) is what its health check needs
    lines = Path(".env.example").read_text(encoding="utf-8").splitlines()
    assert "ALLOWED_HOSTS=" in lines


def test_one_process_and_a_health_check_that_outlasts_the_lease_wait():  # patch 40.5, P8
    # the lease (30 s) of a killed process is waited for up to 35 s at the next start; a second
    # worker would take the lease of the first and the start would fail
    assert "--workers" not in DOCKERFILE
    start_period = _seconds(
        _compose()["services"]["api"]["healthcheck"]["start_period"]
    )
    assert start_period >= 35 + 30  # the wait, and some of the start itself
