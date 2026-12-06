"""The chat CLI (spec §3; src/agent/cli.py)."""

import io

from src.agent.cli import LATER, console_confirm, format_labels, parse_command, run_chat
from src.agent.loop import LoopState, TurnResult


def test_cli_eof_at_confirm_is_no():
    class Eof(io.StringIO):
        def readline(self, *_args):
            raise EOFError

    out = io.StringIO()
    assert (
        console_confirm(Eof(), out)("Record [high · Reliability · REL09-BP01] x?", {})
        is False
    )
    assert "[y/N]" in out.getvalue()


def test_confirm_yes_and_default_no():
    out = io.StringIO()
    assert console_confirm(io.StringIO("y\n"), out)("Record?", {}) is True
    assert console_confirm(io.StringIO("\n"), out)("Record?", {}) is False
    assert console_confirm(io.StringIO("maybe\n"), out)("Record?", {}) is False


class FakeSession:
    session_id = 3
    team = "data-platform"

    def __init__(self):
        self.asked: list[str] = []
        self.closed = False
        self.renewed = 0
        self.forgotten: list[str] = []
        self.feedback: list[tuple] = []

    async def ask(self, question: str) -> TurnResult:
        self.asked.append(question)
        return TurnResult(
            answer=f"answer to {question}",
            stop="answer",
            partial=False,
            state=LoopState(started=0.0, steps=1, usd=0.0004),
            last_text="",
        )

    def new(self):
        self.renewed += 1

    def forget(self, key: str) -> bool:
        self.forgotten.append(key)
        return True

    def feedback_up(self) -> str:
        self.feedback.append(("up",))
        return "noted"

    def feedback_down(self, comment: str) -> str:
        self.feedback.append(("down", comment))
        return "noted"

    def reject(self, bp: str, reason: str) -> str:
        self.feedback.append(("reject", bp, reason))
        return "noted"

    def close(self):
        self.closed = True


def test_cli_eof_closes_session_and_exits_0():
    s = FakeSession()
    out = io.StringIO()
    assert run_chat(s, io.StringIO("What can you do?\n"), out) == 0
    assert s.asked == ["What can you do?"]
    assert s.closed
    assert "answer to What can you do?" in out.getvalue()


def test_cli_commands_parsed():
    assert parse_command("/new") == ("new", "")
    assert parse_command("/quit") == ("quit", "")
    assert parse_command("/down shorter please") == ("down", "shorter please")
    assert parse_command("Review lakehouse-iceberg") is None
    s = FakeSession()
    out = io.StringIO()
    script = "/up\n/down x\n/reject REL01-BP01 raised\n/forget region\n/new\n/quit\n"
    assert run_chat(s, io.StringIO(script), out) == 0
    assert LATER not in out.getvalue()  # every command works since Task 24.4
    assert s.forgotten == ["region"]
    assert s.feedback == [("up",), ("down", "x"), ("reject", "REL01-BP01", "raised")]
    assert s.renewed == 1
    assert s.asked == []
    assert s.closed


def test_format_labels_collapses_runs():
    assert format_labels(["S1", "S2", "S3", "S4", "S5"]) == "[S1]–[S5]"
    assert (
        format_labels(["S21", "S22", "S23", "S17", "S24"])
        == "[S21]–[S23], [S17], [S24]"
    )
    assert format_labels(["S7"]) == "[S7]"


class RaisingSession(FakeSession):
    def __init__(self, error: BaseException):
        super().__init__()
        self.error = error

    async def ask(self, question: str) -> TurnResult:
        self.asked.append(question)
        raise self.error


def test_cli_request_error_keeps_the_chat_alive():
    # final review, finding 2: a failed request (e.g. a 400 from the API) must not end the chat
    s = RaisingSession(RuntimeError("400 bad request"))
    out = io.StringIO()
    assert run_chat(s, io.StringIO("first\nsecond\n"), out) == 0
    assert s.asked == ["first", "second"]
    assert "error: RuntimeError: 400 bad request" in out.getvalue()
    assert s.closed


def test_cli_ctrl_c_during_request_ends_cleanly():
    s = RaisingSession(KeyboardInterrupt())
    out = io.StringIO()
    assert run_chat(s, io.StringIO("first\nsecond\n"), out) == 0
    assert s.asked == ["first"]
    assert s.closed


def test_ctrl_c_at_confirm_ends_the_chat():
    # step 22 review, minor 11: Ctrl-C at [y/N] writes nothing and ends the chat cleanly
    import pytest

    class Interrupt(io.StringIO):
        def readline(self, *_args):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        console_confirm(Interrupt(), io.StringIO())("Record?", {})


def test_team_from_dotenv_reaches_the_server_and_the_session(monkeypatch):
    """Patch 25.1: `.env` is loaded before TEAM is read, and TEAM is read once for both."""
    import dotenv
    import pytest

    from src.agent import cli, mcp_client

    class Stop(Exception):
        pass

    seen = {}

    class Server:
        def __init__(self, team):
            seen["server"] = team

        async def start(self):
            return None

        async def close(self):
            seen["closed"] = True

    def build(args, out, mcp, team):
        seen["session"] = team
        raise Stop

    monkeypatch.delenv("TEAM", raising=False)
    monkeypatch.setattr(
        dotenv, "load_dotenv", lambda *a, **k: monkeypatch.setenv("TEAM", "payments")
    )
    monkeypatch.setattr(mcp_client, "McpTools", Server)
    monkeypatch.setattr(cli, "_build_session", build)
    with pytest.raises(Stop):
        cli._main(["--ask", "q"])
    assert seen == {"server": "payments", "session": "payments", "closed": True}


def _ask_through_main(monkeypatch, stop: str) -> int:
    from src.agent import cli, mcp_client

    class Server:
        def __init__(self, team): ...

        async def start(self): ...

        async def close(self): ...

    class Session:
        async def ask(self, _question):
            return TurnResult(
                answer="text",
                stop=stop,
                partial=stop != "answer",
                state=LoopState(0.0),
                last_text="",
            )

        def close(self): ...

    monkeypatch.setattr(mcp_client, "McpTools", Server)
    monkeypatch.setattr(cli, "_build_session", lambda *a: Session())
    return cli._main(["--ask", "q"])


def test_ask_exit_code_follows_the_stop(monkeypatch):
    """Review of patch 25.1: a dead API used to be a traceback and a non-zero exit of `make agent-ask`."""
    assert _ask_through_main(monkeypatch, "answer") == 0
    assert (
        _ask_through_main(monkeypatch, "max_steps") == 0
    )  # a limit is an answer of its own
    assert _ask_through_main(monkeypatch, "error") == 1


def test_schema_version_error_is_one_line_not_a_traceback(monkeypatch, capsys):
    from src.agent import cli
    from src.agent.store import SchemaVersionError

    def refuse(_argv):
        raise SchemaVersionError("var/agent.db has schema version 2, this code needs 1")

    monkeypatch.setattr(cli, "_main", refuse)
    assert cli.main([]) == 1
    assert (
        capsys.readouterr().err
        == "var/agent.db has schema version 2, this code needs 1\n"
    )


# --- HW 4: requests run on the session's runner (step 30) -----------------------------------------


def test_ctrl_c_while_the_loop_waits_cancels_the_request_it_interrupted():
    # with the CLI's own SIGINT handler a Ctrl-C can land while the loop waits, outside the task; the
    # interrupted request must not go on at the next one (it could still write a finding)
    import asyncio

    import pytest

    from src.agent.cli import runner_call

    state = {"finished": False}

    async def request():
        await asyncio.sleep(10)
        state["finished"] = True

    def ctrl_c():
        raise KeyboardInterrupt

    with asyncio.Runner() as runner:
        run = runner_call(runner)
        runner.get_loop().call_later(0.01, ctrl_c)
        with pytest.raises(KeyboardInterrupt):
            run(request())
        assert run(asyncio.sleep(0, result="next")) == "next"
        assert all(t.done() for t in asyncio.all_tasks(runner.get_loop()))
    assert state["finished"] is False


def test_main_installs_a_sigint_handler_that_raises(monkeypatch):
    import signal

    from src.agent import cli

    installed = {}
    monkeypatch.setattr(signal, "getsignal", lambda _s: signal.default_int_handler)
    monkeypatch.setattr(signal, "signal", lambda s, h: installed.setdefault(s, h))
    monkeypatch.setattr(cli, "_main", lambda _argv: 0)
    assert cli.main([]) == 0
    handler = installed[signal.SIGINT]
    assert (
        handler is not signal.default_int_handler
    )  # else asyncio would install its own
    import pytest

    with pytest.raises(KeyboardInterrupt):
        handler(signal.SIGINT, None)


def test_the_cli_refuses_queue_autonomy(monkeypatch):
    # Task 33.1: `queue` needs the approvals of the service; the chat has none (it asks [y/N])
    import argparse

    import pytest

    from src.agent import cli, config

    queue = config.load_agent_config().model_copy(update={"autonomy": "queue"})
    monkeypatch.setattr(config, "load_agent_config", lambda *_a: queue)
    args = argparse.Namespace(yes_never=True, overlay=False, faults="")
    with pytest.raises(SystemExit, match="autonomy queue"):
        cli._build_session(args, io.StringIO(), None, "data-platform")
