"""StateGraph wiring for the langgraph solution."""

from langgraph.graph import START, StateGraph

from solutions.langgraph import nodes
from solutions.langgraph.state import RileyState


def build_graph(checkpointer):
    """Compile the call graph with the given checkpointer (turn durability).

    All routing happens through `Command(goto=...)` returns; the only static
    edge is the entry.
    """
    builder = StateGraph(RileyState)
    builder.add_node("opener", nodes.opener)
    builder.add_node("await_debtor", nodes.await_debtor)
    builder.add_node("router", nodes.router)
    builder.add_node("greeting", nodes.greeting)
    builder.add_node("verification", nodes.verification)
    builder.add_node("negotiation", nodes.negotiation)
    builder.add_node("closing", nodes.closing)
    builder.add_edge(START, "opener")
    return builder.compile(checkpointer=checkpointer)
