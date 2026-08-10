"""Shared pytest fixtures. All unit tests run offline — no API keys needed."""

from pathlib import Path

import pytest

from shared.config import Config


@pytest.fixture(autouse=True)
def kb_keyword_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all offline tests on the deterministic keyword KB path."""
    monkeypatch.setenv("KB_RETRIEVAL", "keyword")


@pytest.fixture
def store_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh, seeded store database isolated to this test."""
    from shared.fixtures import init_store

    db_path = tmp_path / "riley-test.db"
    monkeypatch.setenv("STORE_DB_PATH", str(db_path))
    init_store(db_path)
    return db_path


@pytest.fixture
def test_config(tmp_path: Path) -> Config:
    """A Config pointing logs and store at the test's tmp dir."""
    return Config(
        openai_api_key="test-key",
        default_model="gpt-5.4-mini",
        default_reasoning="low",
        fallback_model="gpt-5.4",
        judge_model="gpt-5.4",
        temperature=None,
        max_tokens=1024,
        kb_retrieval="keyword",
        telemetry_enabled=False,
        otel_endpoint="http://localhost:4318",
        log_dir=tmp_path / "logs",
        store_db_path=tmp_path / "riley-test.db",
        anthropic_api_key=None,
        google_api_key=None,
        n8n_chat_webhook_url=None,
        n8n_chat_auth_user=None,
        n8n_chat_auth_password=None,
        dify_api_base=None,
        dify_api_key=None,
        langflow_api_base=None,
        langflow_api_key=None,
        langflow_flow_id=None,
        falcon_webhook_url=None,
        falcon_token=None,
        falcon_debtor_id="alex-1",
        logfire_token=None,
        langsmith_api_key=None,
    )
