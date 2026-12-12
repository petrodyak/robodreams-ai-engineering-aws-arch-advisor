"""A conversation over the API (step 41, spec D48, design `2026-12-08-hw4-conversation-design.md`).

- **The token** (`new_token`) is bound to the HW 3 session of the conversation's first turn, in the
  team's database (`Store.add_conversation`). It is a capability: whoever holds it and a key of the
  same team continues the conversation. It never goes into a trace, a log line or a metric; those
  keep the session number (design §5.1).
- **`Taken`**: the conversations with a request in progress, in this process (one API process,
  ADR-0018). A second request of the same conversation is 409 `conversation_busy`: two runs that
  resume one session would interleave its history and labels. A session id is a row of one team's
  database (ADR-0017), so the key is the team and the session.
- **`verified`**: the architectures the conversation read, each checked against the registry with
  the call `approve` uses, before a follow-up resumes them (design §5.4). A read that no longer
  holds is deleted, so `record_finding` asks for the architecture to be read again.
- **The request's steps**, called by `src/api/runs.py`: `resolve` and `hold` at the admission (in
  the order of §5.4), `resumed` before the run, `bind` after it. A first turn answered from the
  cache has no run: `seeded` writes what the run would have left (`seed`), then binds (§5.3).
- **The history holds what the client got.** The HW 3 session stores every exchange it runs, a
  failed model call's partial answer too, with the exception's text in it. A follow-up that ends
  without its answer (a 503, a 500, a cancel after its run) takes its exchange back
  (`forget_turn`): it never counts toward the cap, and the next turn's model never reads it. An answer served with a failed call is
  stored with the exception's text replaced, as in the response (`store_answer`).
"""

import logging
import secrets
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

from src.agent.session import Resume
from src.agent.store import Store
from src.api.approvals import current_hash
from src.api.errors import ApiError
from src.api.guardrails.pii import Masker, last_masks

if TYPE_CHECKING:  # runs.py imports this module
    from src.api.runs import Admission, Resources, TeamRuntime

log = logging.getLogger("src.api")


def new_token() -> str:
    """16 characters of `[A-Za-z0-9_-]`, 96 random bits (Petro's choice over a UUID)."""
    return secrets.token_urlsafe(12)


@dataclass
class Conversation:
    """The conversation of one request, on its admission."""

    session_id: int | None  # None: a first turn, its session does not exist yet
    # set when the conversation is bound or resolved; out of the repr, so a printed admission
    # never shows it (§5.1)
    token: str | None = field(default=None, repr=False)
    # the team's store, once the session is known (resolved, or bound after a first turn's run)
    store: Store | None = field(default=None, repr=False, compare=False)


class Taken:
    """Conversations with a request in progress, by (team, session id) (ADR-0017, ADR-0018)."""

    def __init__(self) -> None:
        self._held: set[tuple[str, int]] = set()

    def take(self, team: str, session_id: int) -> bool:
        """True when it was free and is now held; no await, so two requests cannot both win."""
        key = (team, session_id)
        if key in self._held:
            return False
        self._held.add(key)
        return True

    def free(self, team: str, session_id: int) -> None:
        self._held.discard((team, session_id))


async def verified(
    runtime: "TeamRuntime", session_id: int, *, timeout: float
) -> dict[str, str]:
    """The session's architecture reads whose hash is still the registry's, in the order read.

    A read whose architecture changed or is gone is deleted: the architecture counts as not read
    (design §5.4), never as read on a version that may be old (anti-goal 4). The first time the
    registry does not answer, the check stops and that read and every read after it count as not
    read: a hung registry costs one timeout, not one per architecture.
    """
    store = runtime.store
    kept: dict[str, str] = {}
    reads = list(store.architectures(session_id).items())
    for done, (architecture_id, stored) in enumerate(reads):
        try:
            current = await current_hash(runtime, architecture_id, timeout=timeout)
        except ApiError:  # `busy`: the registry did not answer
            unchecked = [a for a, _hash in reads[done:]]
            log.warning(
                "session %d: the registry did not answer; %d architecture(s) count as not read",
                session_id,
                len(unchecked),
            )
            for architecture in unchecked:
                store.forget_architecture(session_id, architecture)
            break
        if current != stored:
            store.forget_architecture(session_id, architecture_id)
            continue
        kept[architecture_id] = stored
    return kept


# a request's steps (design §5.4) ----------------------------------------------------------------


async def resolve(adm: "Admission", res: "Resources", token: str, typed: str) -> Store:
    """The token to its session in the caller's team (404), and the question's masks renumbered.

    Returns the team's store. The token is on the admission only: never in the trace (§5.1).
    """
    store = (await res.teams.get(adm.caller.team)).store
    # purged first, an expired conversation is unknown here instead of a failed resume; the
    # session it resumes does not purge again (src/agent/session.py), so midnight cannot
    # delete it between here and the run
    store.purge_sessions(date.today())
    session_id = store.conversation_session(token)
    if session_id is None:
        # one answer for an unknown token, another team's, a purged or a rebuilt one (§5.1)
        raise ApiError(
            404,
            "conversation_not_found",
            "no such conversation; start a new one with new_conversation",
        )
    adm.conversation = Conversation(session_id, token, store=store)
    if sum(adm.masker.counts.values()):
        last = last_masks(m.text for m in store.history(session_id))
        if last:
            # `<EMAIL_1>` of an earlier turn names another value: new masks come after it. The
            # trace keeps the question as the model gets it
            masker = Masker(last=last)
            # the prefix of an architecture after the mask, as `admit` writes it (40.25)
            adm.masker, adm.question = masker, adm.scoped(masker.mask(typed))
            adm.trace.set_question(adm.question)
    return store


def hold(adm: "Admission", res: "Resources", store: Store) -> None:
    """The turn cap (409 full), then the conversation is taken (409 busy) until `close`."""
    session_id = adm.conversation.session_id
    cap = res.settings.api.max_conversation_turns
    if store.exchanges(session_id) >= cap:
        raise ApiError(
            409,
            "conversation_full",
            f"the conversation has its {cap} exchanges; start a new one with new_conversation",
        )
    # no await between the check and the take (one process, ADR-0018): one request wins
    if not res.taken.take(adm.caller.team, session_id):
        raise ApiError(
            409,
            "conversation_busy",
            "another request of this conversation is still running; send this one after it",
        )
    adm._taken = res.taken


async def resumed(adm: "Admission", res: "Resources") -> Resume | None:
    """A follow-up's session with the architecture reads that still hold (design §5.4, §5.5)."""
    conversation = adm.conversation
    if conversation is None or conversation.session_id is None:
        return None
    runtime = await res.teams.get(adm.caller.team)
    reads = await verified(
        runtime,
        conversation.session_id,
        timeout=res.settings.agent.limits.tool_timeout_s,
    )
    return Resume(conversation.session_id, reads)


async def bind(adm: "Admission", res: "Resources", session_id: int) -> str | None:
    """The response's token: a first turn's new one, bound to the session it used or was given."""
    conversation = adm.conversation
    if conversation is None:
        return None
    if conversation.session_id is None:
        token = new_token()
        store = (await res.teams.get(adm.caller.team)).store
        store.add_conversation(token, session_id)
        conversation.session_id, conversation.token = session_id, token
        conversation.store = store
    return conversation.token


def forget_turn(adm: "Admission") -> None:
    """A follow-up that ends without its answer: the exchange its run stored is deleted.

    Only a follow-up that held its conversation (a first turn's session is bound to no token until
    its answer is served). The exchange is found by the request's trace id, so a request that
    stopped before its run stored one deletes nothing. Called while the request's own error
    propagates: a storage error is logged by its type, never raised over that error.
    """
    conversation = adm.conversation
    if adm._taken is None or conversation is None or conversation.store is None:
        return
    try:
        conversation.store.drop_exchange(conversation.session_id, adm.trace.trace_id)
    except Exception as drop_error:  # noqa: BLE001 - the request's own error goes on
        log.warning(
            "request %s: the failed turn stays in the conversation's history: %s",
            adm.trace.trace_id,
            type(drop_error).__name__,
        )


def store_answer(adm: "Admission", text: str) -> None:
    """The stored answer of a conversation's turn replaced by `text`: the exception's text
    replaced, as in the response (patch 40.3).

    Fails open, as `seeded`: the answer is already paid for and is served all the same.
    """
    conversation = adm.conversation
    if conversation is None or conversation.store is None:
        return
    try:
        conversation.store.set_answer(conversation.session_id, adm.trace.trace_id, text)
    except Exception as store_error:  # noqa: BLE001 - the answer is served all the same
        log.warning(
            "request %s: the conversation keeps the answer with the failed call's text: %s",
            adm.trace.trace_id,
            type(store_error).__name__,
        )


def seed(
    store: Store,
    team: str,
    *,
    question: str,
    answer: str,
    meta: dict,
    labels: dict[str, str],
    architectures: dict[str, str],
) -> int:
    """The session a cache hit leaves: a new session with the exchange, the labels and the
    architecture rows, as the run would have left them (design §5.3); returns its id."""
    session_id = store.new_session(team)
    store.add_exchange(session_id, question, answer, meta)
    if labels:
        store.add_labels(session_id, labels)
    # in the order read, so the one read last is still last
    for architecture_id, architecture_hash in architectures.items():
        store.note_architecture(session_id, architecture_id, architecture_hash)
    return session_id


async def seeded(adm: "Admission", res: "Resources") -> str | None:
    """A first turn answered from the cache: its session seeded, then a token bound to it.

    Without `new_conversation` a hit writes nothing (a request without a conversation is
    unchanged, D48).
    """
    conversation, cached = adm.conversation, adm.cached
    if conversation is None or conversation.session_id is not None:
        return None
    team = adm.caller.team
    store = (await res.teams.get(team)).store
    session_id = seed(
        store,
        team,
        question=adm.question,  # masked, as a run stores it (ADR-0019)
        answer=cached.answer,
        # the keys a run writes (src/agent/session.py `_after`); a cached run recorded nothing
        meta={
            "stop": cached.stop,
            "trace_id": adm.trace.trace_id,
            "partial": cached.partial,
            "architectures": sorted(adm.cached_architectures),
            "rejected": [],
            "recorded": [],
        },
        labels=adm.cached_labels,
        architectures=adm.cached_architectures,
    )
    # the trace keeps the session number (§5.1)
    adm.trace.line["session_id"] = session_id
    return await bind(adm, res, session_id)
