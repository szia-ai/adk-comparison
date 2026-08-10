"""Logger contract: required fields, validation, masking, flush-on-close."""

import json

import pytest

from shared.logging import EVENT_NAMES, JsonlLogger, bind_turn, log_event, unbind_turn

REQUIRED_FIELDS = {
    "ts",
    "solution",
    "runtime",
    "run_id",
    "session_id",
    "turn_id",
    "mode",
    "run_type",
    "model",
    "event",
    "payload",
}


def _make_logger(tmp_path) -> JsonlLogger:
    return JsonlLogger(
        solution="pydantic-ai",
        runtime="embedded",
        mode="text",
        model="gpt-5.4-mini",
        log_dir=tmp_path,
    )


def _read_lines(logger: JsonlLogger) -> list[dict]:
    return [json.loads(line) for line in logger.path.read_text().splitlines()]


def test_every_line_has_required_fields(tmp_path):
    logger = _make_logger(tmp_path)
    logger.emit("session_start", session_id="s1", payload={"a": 1})
    logger.emit("turn_start", session_id="s1", turn_id="t-0001")
    logger.close()
    lines = _read_lines(logger)
    assert len(lines) == 2
    for line in lines:
        assert REQUIRED_FIELDS <= set(line)
    assert lines[0]["turn_id"] is None
    assert lines[1]["turn_id"] == "t-0001"


def test_unknown_event_rejected(tmp_path):
    logger = _make_logger(tmp_path)
    with pytest.raises(ValueError, match="Unknown event"):
        logger.emit("model_called", session_id="s1")
    logger.close()


def test_payload_masked_unconditionally(tmp_path):
    logger = _make_logger(tmp_path)
    logger.emit(
        "tool_call",
        session_id="s1",
        turn_id="t-0001",
        payload={"args": {"dob": "1985-03-12", "account": "12344821"}},
    )
    logger.close()
    raw = logger.path.read_text()
    assert "1985-03-12" not in raw and "12344821" not in raw
    assert "1985-**-**" in raw and "***4821" in raw


def test_close_flushes_and_rejects_further_emits(tmp_path):
    logger = _make_logger(tmp_path)
    for i in range(200):
        logger.emit("model_call", session_id="s1", turn_id=f"t-{i:04d}")
    logger.close()
    assert len(_read_lines(logger)) == 200
    with pytest.raises(RuntimeError, match="closed"):
        logger.emit("model_call", session_id="s1")


async def test_aclose_flushes(tmp_path):
    logger = _make_logger(tmp_path)
    logger.emit("session_start", session_id="s1")
    await logger.aclose()
    assert len(_read_lines(logger)) == 1


def test_run_type_override(tmp_path):
    logger = _make_logger(tmp_path)
    logger.emit("turn_start", session_id="s1", turn_id="t-0001", run_type="uat")
    logger.close()
    assert _read_lines(logger)[0]["run_type"] == "uat"


def test_bound_turn_logging(tmp_path):
    logger = _make_logger(tmp_path)
    token = bind_turn(logger, session_id="s7", turn_id="t-0003", run_type="uat")
    log_event("state_transition", {"from": "GREETING", "to": "VERIFICATION"})
    unbind_turn(token)
    logger.close()
    line = _read_lines(logger)[0]
    assert line["session_id"] == "s7"
    assert line["turn_id"] == "t-0003"
    assert line["run_type"] == "uat"
    assert line["payload"]["to"] == "VERIFICATION"


def test_log_event_without_binding_raises(tmp_path):
    with pytest.raises(RuntimeError, match="bind_turn"):
        log_event("guardrail", {})


def test_event_names_match_claude_md_schema():
    assert EVENT_NAMES == {
        "session_start",
        "turn_start",
        "first_token",
        "model_call",
        "tool_call",
        "state_transition",
        "guardrail",
        "turn_end",
        "outcome",
        "error",
        "telemetry_link",  # additive: native-telemetry correlation ids
    }


def test_unbind_does_not_clobber_other_turns_fallback(tmp_path):
    from shared.logging import _thread_fallback, current_turn_binding

    logger = _make_logger(tmp_path)
    bound_a = bind_turn(logger, session_id="sA", turn_id="t-0001")
    bound_b = bind_turn(logger, session_id="sB", turn_id="t-0001")
    unbind_turn(bound_a)  # A ends while B is mid-flight
    assert _thread_fallback["current"] is bound_b.binding
    assert current_turn_binding() is bound_b.binding
    unbind_turn(bound_b)
    assert _thread_fallback["current"] is None
    # No resurrection of A: a stale binding here would leak dead-turn ids
    # into telemetry span stamping (and into any later test's context).
    assert current_turn_binding() is None
    logger.close()


def test_flush_returns_after_close(tmp_path):
    logger = _make_logger(tmp_path)
    logger.emit("session_start", session_id="s1")
    logger.close()
    logger.flush()  # must not hang
