"""TurnHandler: interrupt/resume turn protocol behind the shared adapter.

thread_id == session_id; the AsyncSqliteSaver checkpointer makes every paused
graph resumable. Token deltas stream only from the negotiation agent; scripted
turns arrive whole via the interrupt payload.
"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

from langchain_core.messages import AIMessageChunk, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from data import store
from shared.adapter import TurnDone, TurnRequest
from shared.config import Config
from shared.guards import StreamGuard, guard_reply
from solutions.langgraph.graph_build import build_graph
from solutions.langgraph.nodes import init_runtime

MAX_TRACKED_SESSIONS = 512
CALL_ENDED_LINE = "This call has already ended. Thank you — goodbye."
_CHECKPOINT_DB = Path(__file__).resolve().parent / "checkpoints.sqlite"


@dataclass
class _SessionMirror:
    """Tiny adapter-side mirror; the graph state is the real store."""

    verified: bool = False
    terminal: bool = False


class LangGraphHandler:
    """Runs Riley on LangGraph behind the shared adapter."""

    slug = "langgraph"
    streaming_native = True

    def __init__(self, config: Config) -> None:
        self.config = config
        self.graph = None
        self.sessions: OrderedDict[str, _SessionMirror] = OrderedDict()
        self._stack = AsyncExitStack()

    async def start(self) -> None:
        init_runtime(self.config)
        saver = await self._stack.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(_CHECKPOINT_DB))
        )
        self.graph = build_graph(saver)

    async def stop(self) -> None:
        await self._stack.aclose()
        self.sessions.clear()

    def _mirror(self, session_id: str) -> _SessionMirror:
        mirror = self.sessions.get(session_id)
        if mirror is None:
            mirror = _SessionMirror()
            self.sessions[session_id] = mirror
            while len(self.sessions) > MAX_TRACKED_SESSIONS:
                self.sessions.popitem(last=False)
        else:
            self.sessions.move_to_end(session_id)
        return mirror

    async def handle_turn(self, request: TurnRequest) -> AsyncIterator[str | TurnDone]:
        mirror = self._mirror(request.session_id)
        if mirror.terminal:
            yield CALL_ENDED_LINE
            return

        config = {
            "configurable": {"thread_id": request.session_id},
            "metadata": {
                "riley.session_id": request.session_id,
                "riley.turn_id": request.turn_id,
            },
        }
        if request.is_new_session:
            debtor_name = await asyncio.to_thread(store.get_debtor_name, request.debtor_id)
            graph_input = {
                "messages": [HumanMessage(request.user_text)],
                "phase": "GREETING",
                "debtor_id": request.debtor_id,
                "session_id": request.session_id,
                "debtor_name": debtor_name,
                "verified": False,
                "verify_attempts": 0,
                "negotiation_turns": 0,
                "unclear_greetings": 0,
                "outcome": None,
                "flags": [],
                "reply": "",
            }
        else:
            graph_input = Command(resume=request.user_text)

        guard = StreamGuard(verified=mirror.verified)
        streamed_any = False
        interrupt_value: str | None = None
        merged: dict = {}

        async for mode, payload in self.graph.astream(
            graph_input, config=config, stream_mode=["messages", "updates"]
        ):
            if mode == "messages":
                chunk, metadata = payload
                # The create_agent subgraph reports its own internal node
                # names, so match "negotiation" anywhere in the namespace
                # path; if naming drifts, no tokens stream and the guarded
                # whole-reply fallback below still delivers the turn.
                namespace = str(metadata.get("checkpoint_ns", "")) + str(
                    metadata.get("langgraph_node", "")
                )
                if (
                    isinstance(chunk, AIMessageChunk)
                    and chunk.content
                    and not getattr(chunk, "tool_call_chunks", None)
                    and "negotiation" in namespace
                ):
                    text = chunk.content if isinstance(chunk.content, str) else str(chunk.content)
                    out = guard.scan(text)
                    if out is not None:
                        streamed_any = True
                        yield out
            elif mode == "updates":
                for node, update in payload.items():
                    if node == "__interrupt__":
                        interrupt_value = update[0].value if update else None
                    elif isinstance(update, dict):
                        merged.update(update)

        mirror.verified = bool(merged.get("verified", mirror.verified))

        verified_now = bool(merged.get("verified", mirror.verified))
        if interrupt_value is not None:
            if not streamed_any and interrupt_value:
                yield guard_reply(str(interrupt_value), verified=verified_now)
            return

        # No interrupt → the graph ran to END this turn.
        reply = merged.get("reply", "")
        if not streamed_any and reply:
            yield guard_reply(reply, verified=verified_now)
        outcome = merged.get("outcome")
        mirror.terminal = True
        yield TurnDone(outcome=str(outcome) if outcome else None)
