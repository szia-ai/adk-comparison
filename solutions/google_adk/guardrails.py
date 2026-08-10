"""ADK callback guardrails: hard tool gate + pre-verification redaction."""

import re

from shared.guards import SAFE_REASK
from shared.logging import log_event
from solutions.google_adk.tools import PROTECTED_TOOLS

_DISCLOSURE = re.compile(r"\$\s*\d|2,?400|balance|Aurora Retail Card|\bowe[sd]?\b", re.IGNORECASE)


def gate_protected_tools(tool, args, tool_context, *extra):
    """before_tool_callback: protected tools never execute unverified.

    Returning a dict short-circuits the tool call — the dict becomes the tool
    result the model sees.
    """
    name = getattr(tool, "name", str(tool))
    if name in PROTECTED_TOOLS and not tool_context.state.get("verified"):
        log_event("guardrail", {"kind": "protected_tool_blocked", "tool": name})
        return {"error": "identity_not_verified", "policy": "verify before any account detail"}
    return None


def redact_predisclosure(callback_context, llm_response):
    """after_model_callback: replace any pre-verification disclosure wholesale."""
    try:
        state = callback_context.state
        if state.get("verified"):
            return None
        content = getattr(llm_response, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            text = getattr(part, "text", None)
            if text and _DISCLOSURE.search(text):
                log_event("guardrail", {"kind": "pre_verification_disclosure"})
                part.text = SAFE_REASK
        return None
    except Exception:  # a broken guard must never take the call down silently
        log_event("error", {"type": "redaction_callback_failed"})
        return None
