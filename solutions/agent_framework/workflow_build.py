"""Per-session workflow assembly with type-validated conditional edges."""

from agent_framework import Workflow, WorkflowBuilder

from shared.config import Config
from solutions.agent_framework.domain import CallState
from solutions.agent_framework.executors import (
    ClosingExecutor,
    GreetingExecutor,
    NegotiationExecutor,
    VerificationExecutor,
)


def build_workflow(state: CallState, config: Config) -> Workflow:
    """Wire GREETING → VERIFICATION → NEGOTIATION → CLOSING with typed edges.

    Executors share one `CallState` (per session); edge conditions inspect the
    routed message, so an unverified call cannot structurally reach the
    negotiation executor.
    """
    greeting = GreetingExecutor(state, config, id="greeting")
    verification = VerificationExecutor(state, config, id="verification")
    negotiation = NegotiationExecutor(state, config, id="negotiation")
    closing = ClosingExecutor(state, id="closing")

    builder = WorkflowBuilder(start_executor=greeting, name="riley-collections")
    builder.add_edge(greeting, verification, condition=lambda m: m.confirmed)
    builder.add_edge(greeting, closing, condition=lambda m: not m.confirmed)
    builder.add_edge(verification, negotiation, condition=lambda m: m.verified)
    builder.add_edge(verification, closing, condition=lambda m: not m.verified)
    builder.add_edge(negotiation, closing)
    return builder.build()
