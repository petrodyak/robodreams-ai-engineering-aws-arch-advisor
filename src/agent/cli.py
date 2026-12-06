"""`make agent`: the chat with the reviewer (spec §3); also `agent-ask`, `findings`, `findings-resolve`.

The `[y/N]` question before a finding is written is asked here, by code, never by the model (§8). An
empty answer, EOF or Ctrl-C at that prompt counts as no; EOF or Ctrl-C at the chat prompt ends the
session cleanly, with its episode saved (Review Focus 5).

HW 4 (ADR-0015): the agent is asynchronous, the chat is not. The chat loop stays synchronous and runs
each request on one `asyncio.Runner` that lives as long as the session (the MCP client lives on its
loop). Before the runner starts, `main` installs a SIGINT handler of its own that raises
`KeyboardInterrupt`; asyncio then installs none, so Ctrl-C behaves as in HW 3 at the chat prompt,
during a model call and at `[y/N]` (under asyncio's own handler the first Ctrl-C would only cancel the
task, and a `[y/N]` read would stay blocked until Enter).
"""

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, TextIO

LATER = "available from step 24"
COMMANDS = ("new", "quit", "up", "down", "reject", "forget")
HELP = "/up /down <comment> /reject <BP> <reason> /forget <key> /new /quit"


def parse_command(line: str) -> tuple[str, str] | None:
    """`/down shorter please` → ("down", "shorter please"); a question → None."""
    if not line.startswith("/"):
        return None
    name, _, rest = line[1:].partition(" ")
    return (name.lower(), rest.strip())


def console_confirm(stream_in: TextIO = sys.stdin, out: TextIO = sys.stdout):
    def confirm(prompt: str, _args: dict) -> bool:
        out.write(f"{prompt} [y/N] ")
        out.flush()
        try:
            answer = stream_in.readline()
        except EOFError:
            out.write("\n")
            return False
        except (
            KeyboardInterrupt
        ):  # nothing is written, and the chat ends cleanly (Review Focus 5)
            out.write("\n")
            raise
        return answer.strip().lower() in ("y", "yes")

    return confirm


def _short(value: Any, n: int = 60) -> str:
    text = str(value)
    return text if len(text) <= n else text[: n - 1] + "…"


def format_labels(labels: list[str]) -> str:
    """`["S21", "S22", "S23", "S17"]` → `[S21]–[S23], [S17]`: runs of consecutive labels collapsed."""
    numbers = [int(label.removeprefix("S")) for label in labels]
    runs: list[list[int]] = []
    for n in numbers:
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return ", ".join(
        f"[S{r[0]}]–[S{r[-1]}]" if len(r) > 1 else f"[S{r[0]}]" for r in runs
    )


def print_result(result: Any, out: TextIO) -> None:
    for c in result.state.calls:
        args = ", ".join(_short(v, 40) for v in c.input.values() if v is not None)
        labels = (c.outcome.data or {}).get("labels")
        if labels:
            got = format_labels(list(labels))
        else:
            got = _short(c.outcome.text.splitlines()[0] if c.outcome.text else "")
        out.write(f"  {c.name}({args}) → {got}\n")
    out.write(f"{result.answer}\n")
    state = result.state
    out.write(f"  ({result.stop} · {state.steps} model calls · ${state.usd:.4f})\n")


def run_chat(
    session: Any,
    stream_in: TextIO = sys.stdin,
    out: TextIO = sys.stdout,
    *,
    run: Callable[[Awaitable[Any]], Any] = asyncio.run,
) -> int:
    """The chat; `run` runs one request to its end (the session's runner in `main`)."""
    out.write(f"team: {session.team} · session {session.session_id} · {HELP}\n")
    while True:
        out.write("> ")
        out.flush()
        try:
            line = stream_in.readline()
        except (EOFError, KeyboardInterrupt):
            line = ""
        if not line:  # EOF
            out.write("\n")
            break
        line = line.strip()
        if not line:
            continue
        command = parse_command(line)
        if command is None:
            try:
                print_result(run(session.ask(line)), out)
            except (
                KeyboardInterrupt
            ):  # Ctrl-C while the model works ends the chat cleanly
                out.write("\n")
                break
            except Exception as error:  # noqa: BLE001 - one failed request never ends the chat
                out.write(f"error: {type(error).__name__}: {error}\n")
            continue
        name, _ = command
        if name == "quit":
            break
        if name == "new":
            session.new()
            out.write(f"new session {session.session_id}\n")
        elif name == "forget":
            key = command[1]
            done = session.forget(key) if key else False
            out.write(f"forgot {key}\n" if done else f"no fact {key!r} to forget\n")
        elif name == "up":
            out.write(session.feedback_up() + "\n")
        elif name == "down":
            out.write(session.feedback_down(command[1]) + "\n")
        elif name == "reject":
            bp, _, reason = command[1].partition(" ")
            if not bp or not reason.strip():
                out.write("usage: /reject <best practice id> <reason>\n")
            else:
                out.write(session.reject(bp, reason.strip()) + "\n")
        elif name in COMMANDS:
            out.write(f"/{name}: {LATER}\n")
        else:
            out.write(f"unknown command /{name}; commands: {HELP}\n")
    session.close()
    return 0


def _build_session(args: argparse.Namespace, out: TextIO, mcp: Any, team: str):
    from src.agent.config import load_agent_config
    from src.agent.faults import parse_faults
    from src.agent.llm import ToolUseLLM
    from src.agent.search_tool import build_agent_index
    from src.agent.session import AgentSession
    from src.agent.store import Store
    from src.agent.tracing import Tracer, make_langfuse
    from src.rag.config import load_config

    cfg = load_agent_config()
    if (
        cfg.autonomy == "queue"
    ):  # its approvals live in the service; the chat asks [y/N]
        raise SystemExit(
            "autonomy queue is the service's (make serve): set confirm, read_only or auto "
            "in config/agent.yaml"
        )
    rag_cfg = load_config()
    store = Store(cfg.db_path, busy_timeout_s=cfg.limits.tool_timeout_s)
    tracer = Tracer(
        cfg.traces_dir / f"{datetime.now():%Y-%m-%d}.jsonl", langfuse=make_langfuse()
    )
    confirm = (lambda *_: False) if args.yes_never else console_confirm(sys.stdin, out)
    return AgentSession(
        cfg,
        llm=ToolUseLLM(cfg.model, cfg.effort, cfg.max_tokens_per_call),
        # off in the chat by default, so a real review never retrieves the planted chunk (§10)
        index=build_agent_index(rag_cfg, overlay=args.overlay),
        store=store,
        tracer=tracer,
        team=team,
        confirm=confirm,
        faults=parse_faults(args.faults or os.environ.get("FAULTS", "")),
        rag_cfg=rag_cfg,
        mcp=mcp,
    )


def _findings(resolve: int | None, out: TextIO) -> int:
    from src.agent.config import load_agent_config
    from src.agent.store import Store

    cfg = load_agent_config()
    store = Store(cfg.db_path)
    if resolve is not None:
        ok = store.resolve_finding(resolve, datetime.now().date())
        out.write(
            f"finding {resolve}: {'resolved' if ok else 'no open finding with this id'}\n"
        )
        return 0 if ok else 1
    rows = store.findings()
    if not rows:
        out.write("the findings registry is empty\n")
    out.writelines(
        f"#{f.id} {f.status:8s} {f.architecture_id} {f.best_practice} "
        f"[{f.severity} · {f.pillar}] opened {f.opened_at}"
        f"{f' resolved {f.resolved_at}' if f.resolved_at else ''}"
        f"{f' reopened ×{f.reopened_count}' if f.reopened_count else ''}: {f.summary}\n"
        for f in rows
    )
    return 0


def _interrupt(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def runner_call(runner: asyncio.Runner) -> Callable[[Awaitable[Any]], Any]:
    """Run one coroutine on the session's runner; after Ctrl-C its task is cancelled, not left.

    With our own SIGINT handler a Ctrl-C may arrive while the loop waits, outside the task: the task
    would stay pending on the loop and go on at the next request. It is cancelled here first.
    """

    def run(coro: Awaitable[Any]) -> Any:
        loop = runner.get_loop()
        task = loop.create_task(coro)
        try:
            return loop.run_until_complete(task)
        except KeyboardInterrupt:
            if not task.done():
                task.cancel()
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
            raise

    return run


def main(argv: list[str] | None = None) -> int:
    from src.agent.store import SchemaVersionError

    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, _interrupt)
    try:
        return _main(argv)
    except SchemaVersionError as error:  # one line, and the file is left as it was
        sys.stderr.write(f"{error}\n")
        return 1
    except (
        KeyboardInterrupt
    ):  # Ctrl-C while the MCP server starts or during --ask: no traceback
        sys.stderr.write("\ninterrupted\n")
        return 130


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ask", help="one question, then exit (make agent-ask Q=…)")
    p.add_argument("--yes-never", action="store_true", help="answer no to every [y/N]")
    p.add_argument("--faults", help="FAULTS spec, e.g. 503:search_corpus")
    p.add_argument(
        "--findings", action="store_true", help="print the findings registry"
    )
    p.add_argument("--resolve", type=int, help="mark one finding resolved")
    p.add_argument(
        "--overlay",
        action="store_true",
        help="add the adversarial chunk (OVERLAY=adversarial)",
    )
    args = p.parse_args(argv)
    out = sys.stdout
    if args.findings or args.resolve is not None:
        return _findings(args.resolve, out)
    from dotenv import load_dotenv

    from src.agent.mcp_client import McpTools

    # `.env` first: ANTHROPIC_API_KEY, the Langfuse keys, and TEAM when it is set there. TEAM is
    # read once, so the MCP server and the session cannot run as different teams (patch 25.1).
    load_dotenv()
    team = os.environ.get("TEAM", "data-platform")
    with asyncio.Runner() as runner:
        run = runner_call(runner)
        mcp = McpTools(team)
        try:
            run(mcp.start())
        except (
            RuntimeError
        ) as error:  # one clear line, not a traceback (Review Focus 2)
            sys.stderr.write(f"{error}\n")
            return 1
        try:
            session = _build_session(args, out, mcp, team)
            if args.ask:
                result = run(session.ask(args.ask))
                print_result(result, out)
                session.close()
                # a dead API is a failure for `make agent-ask`; a limit is an answer of its own
                return 1 if result.stop == "error" else 0
            return run_chat(session, sys.stdin, out, run=run)
        finally:
            run(mcp.close())


if __name__ == "__main__":
    sys.exit(main())
