"""Config loading: every knob read, malformed values fail loudly."""

import pytest

from shared.config import SOLUTION_PORTS, SOLUTION_RUNTIME, load_config, voice_port


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    for key in (
        "DEFAULT_MODEL",
        "DEFAULT_REASONING",
        "FALLBACK_MODEL",
        "JUDGE_MODEL",
        "DEFAULT_TEMPERATURE",
        "DEFAULT_MAX_TOKENS",
        "KB_RETRIEVAL",
        "DIFY_API_BASE",
        "DIFY_API_KEY",
    ):
        monkeypatch.setenv(key, "")
    return monkeypatch


def test_missing_openai_key_fails(clean_env):
    clean_env.setenv("OPENAI_API_KEY", "")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        load_config()


def test_defaults(clean_env):
    config = load_config()
    assert config.default_model == "gpt-5.4-mini"
    assert config.default_reasoning == "low"
    assert config.temperature is None  # empty means "don't send", not 0.0
    assert config.max_tokens == 1024


def test_temperature_zero_is_not_none(clean_env):
    clean_env.setenv("DEFAULT_TEMPERATURE", "0")
    assert load_config().temperature == 0.0


def test_invalid_reasoning_rejected(clean_env):
    clean_env.setenv("DEFAULT_REASONING", "turbo")
    with pytest.raises(ValueError, match="DEFAULT_REASONING"):
        load_config()


def test_temperature_out_of_range_rejected(clean_env):
    clean_env.setenv("DEFAULT_TEMPERATURE", "3.5")
    with pytest.raises(ValueError, match="DEFAULT_TEMPERATURE"):
        load_config()


def test_require_names_missing_env_keys(clean_env):
    with pytest.raises(ValueError, match="DIFY_API_BASE"):
        load_config(require=("dify_api_base", "dify_api_key"))


def test_kb_retrieval_knob(clean_env):
    assert load_config().kb_retrieval == "vector"  # default
    clean_env.setenv("KB_RETRIEVAL", "keyword")
    assert load_config().kb_retrieval == "keyword"
    clean_env.setenv("KB_RETRIEVAL", "hybrid")
    with pytest.raises(ValueError, match="KB_RETRIEVAL"):
        load_config()


def test_model_override_read(clean_env):
    clean_env.setenv("DEFAULT_MODEL", "gpt-5.4-nano")
    assert load_config().default_model == "gpt-5.4-nano"


def test_port_map_matches_claude_md():
    assert SOLUTION_PORTS["pydantic-ai"] == 8101
    assert SOLUTION_PORTS["falcon"] == 8112
    assert len(SOLUTION_PORTS) == 12
    assert SOLUTION_RUNTIME["haystack"] == "embedded"
    assert SOLUTION_RUNTIME["n8n"] == "proxied"


def test_voice_port_offset():
    assert voice_port("openai-agents") == 8204
    with pytest.raises(ValueError, match="Unknown solution"):
        voice_port("zapier")
