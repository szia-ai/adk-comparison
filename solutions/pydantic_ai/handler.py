"""TurnHandler bridging the shared adapter to the long-lived call graph.

One asyncio task per session runs the whole graph; each HTTP turn feeds the
inbox and drains exactly one reply (plus a Final marker when the call ended).
"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from data import store
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from solutions.pydantic_ai.graph import Greeting, build_graph
from solutions.pydantic_ai.hooks import init_agents
from solutions.pydantic_ai.state import TURN_TIMEOUT_S, CallDeps, CallState, Final, Say, TurnChannel

MAX_LIVE_SESSIONS = 256
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."


@dataclass
class _SessionEntry:
    state: CallState
    deps: CallDeps
    task: asyncio.Task
    terminal: bool = False
    error: BaseException | None = field(default=None)


class PydanticAiHandler:
    """Runs Riley on pydantic-ai + pydantic-graph behind the shared adapter."""

    slug = "pydantic-ai"
    # Structured outputs mean one delta per turn — first token equals the full
    # reply, so TTFT is flagged degenerate (see deviations.md).
    streaming_native = False

    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: OrderedDict[str, _SessionEntry] = OrderedDict()
        self.graph = build_graph()

    async def start(self) -> None:
        init_agents(self.config)

    async def stop(self) -> None:
        tasks = [entry.task for entry in self.sessions.values() if not entry.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.sessions.clear()

    async def _run_graph(self, entry: _SessionEntry) -> None:
        try:
            await self.graph.run(state=entry.state, deps=entry.deps, inputs=Greeting())
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # surface crashes to the waiting turn
            entry.error = exc
            await entry.deps.channel.outbox.put(
                Say("I'm sorry, something went wrong on our side. A colleague will follow up.")
            )
            await entry.deps.channel.outbox.put(Final("human_followup"))

    async def _ensure_session(self, request: TurnRequest) -> _SessionEntry:
        entry = self.sessions.get(request.session_id)
        if entry is not None:
            self.sessions.move_to_end(request.session_id)
            return entry
        debtor_name = await asyncio.to_thread(store.get_debtor_name, request.debtor_id)
        state = CallState(debtor_id=request.debtor_id, session_id=request.session_id)
        deps = CallDeps(
            state=state,
            channel=TurnChannel(),
            debtor_name=debtor_name,
        )
        entry = _SessionEntry(state=state, deps=deps, task=None)  # type: ignore[arg-type]
        entry.task = asyncio.create_task(
            self._run_graph(entry), name=f"riley-graph-{request.session_id}"
        )
        self.sessions[request.session_id] = entry
        while len(self.sessions) > MAX_LIVE_SESSIONS:
            _, evicted = self.sessions.popitem(last=False)
            if not evicted.task.done():
                evicted.task.cancel()
        return entry

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        entry = await self._ensure_session(request)
        if entry.terminal:
            yield CALL_ENDED_LINE
            return

        await entry.deps.channel.inbox.put(request.user_text)
        item = await asyncio.wait_for(entry.deps.channel.outbox.get(), timeout=TURN_TIMEOUT_S)
        if isinstance(item, Say):
            yield item.text
        # A call-ending node pushes Final synchronously right after its Say.
        final = self._drain_final(entry)
        if final is not None:
            entry.terminal = True
            yield TurnDone(outcome=final.outcome)
        if entry.error is not None:
            raise RuntimeError(f"graph crashed: {entry.error!r}") from entry.error

    @staticmethod
    def _drain_final(entry: _SessionEntry) -> Final | None:
        try:
            item = entry.deps.channel.outbox.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if isinstance(item, Final):
            return item
        raise RuntimeError(f"protocol violation: unexpected extra channel item {item!r}")
