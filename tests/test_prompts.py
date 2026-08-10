"""Prompt base integrity: versions in sync, composition identical everywhere."""

import pytest

from shared.prompts import PROMPT_NAMES, build_system_prompt, load_prompt, prompt_version


def test_all_prompts_load_and_share_one_version():
    version = prompt_version()
    for name in PROMPT_NAMES:
        prompt = load_prompt(name)
        assert prompt.version == version
        assert prompt.text and "PROMPT_VERSION" not in prompt.text


def test_unknown_prompt_name_lists_valid_names():
    with pytest.raises(ValueError, match="system_base"):
        load_prompt("nonexistent")


def test_state_prompt_composition():
    prompt = build_system_prompt("VERIFICATION")
    assert "verify_identity" in prompt.text
    assert "Never disclose any debt detail" in prompt.text  # guardrails included
    assert "You are Riley" in prompt.text  # base included
    assert "NEGOTIATION playbook" not in prompt.text  # other playbooks excluded


def test_single_agent_composition_contains_all_playbooks():
    prompt = build_system_prompt(None)
    for marker in (
        "GREETING playbook",
        "VERIFICATION playbook",
        "NEGOTIATION playbook",
        "CLOSING playbook",
        "Single-agent state discipline",
    ):
        assert marker in prompt.text


def test_unknown_state_rejected():
    with pytest.raises(ValueError, match="Unknown state"):
        build_system_prompt("HAGGLING")


def test_negotiation_playbook_states_canonical_numbers():
    text = load_prompt("state_negotiation").text
    for needle in ("10%", "$800", "$400", "30 days", "120 days", "6 negotiation"):
        assert needle in text, f"negotiation playbook missing {needle!r}"
