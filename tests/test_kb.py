"""Offline tests for the shared vector KB (data/kb.py) and the retrieval knob."""

import json

import numpy as np
import pytest

from data import kb, store


@pytest.fixture
def fake_cache(tmp_path, monkeypatch):
    """A valid embedding cache with orthogonal unit vectors (deterministic)."""
    entries = store.load_objection_entries()
    dim = 16
    vectors = []
    for position in range(len(entries)):
        vec = [0.0] * dim
        vec[position] = 1.0
        vectors.append(vec)
    path = tmp_path / "objection_embeddings.json"
    path.write_text(
        json.dumps(
            {
                "model": kb.EMBEDDING_MODEL,
                "fingerprint": kb.objections_fingerprint(),
                "indices": [index for index, _, _ in entries],
                "vectors": vectors,
            }
        )
    )
    monkeypatch.setattr(kb, "EMBEDDING_CACHE_PATH", path)
    return path


def test_committed_cache_is_fresh_when_present():
    """CI guard: if the committed cache exists it must match objections.md."""
    if not kb.EMBEDDING_CACHE_PATH.exists():
        pytest.skip("embedding cache not generated yet (scripts/build_kb.py local)")
    matrix = kb.load_entry_embeddings()
    assert matrix.shape[0] == 10


def test_vector_search_ranks_matching_entry_first(fake_cache, monkeypatch):
    entries = store.load_objection_entries()
    target_position = 6  # entry index 7 ("what happens if I don't pay")

    def fake_embed(texts):
        vec = [0.0] * 16
        vec[target_position] = 1.0
        return [vec]

    monkeypatch.setattr(kb, "embed_texts", fake_embed)
    hits = kb.search_objections_vector("what happens if I don't pay?", top_k=2)
    assert hits[0].index == entries[target_position][0]
    assert hits[0].score == pytest.approx(1.0)


def test_keyword_mode_never_embeds(monkeypatch, fake_cache):
    monkeypatch.setenv("KB_RETRIEVAL", "keyword")

    def boom(texts):  # pragma: no cover
        raise AssertionError("keyword mode must not embed")

    monkeypatch.setattr(kb, "embed_texts", boom)
    hits, label = kb.search_objections_shared("stop calling me", 2)
    assert label == "keyword"
    assert hits[0].index == 4


def test_vector_mode_uses_embeddings(monkeypatch, fake_cache):
    monkeypatch.setenv("KB_RETRIEVAL", "vector")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    calls = []

    def fake_embed(texts):
        calls.append(texts)
        vec = [0.0] * 16
        vec[3] = 1.0
        return [vec]

    monkeypatch.setattr(kb, "embed_texts", fake_embed)
    hits, label = kb.search_objections_shared("stop calling me", 2)
    assert label == "shared-vector"
    assert calls, "vector mode must call the embedding seam"
    assert hits[0].index == 4  # position 3 == entry index 4


def test_api_error_degrades_shared_search(monkeypatch, fake_cache):
    """Live embedding failures (network, 429, bad key) must not kill a turn."""
    from openai import OpenAIError

    monkeypatch.setenv("KB_RETRIEVAL", "vector")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    def broken_embed(texts):
        raise OpenAIError("simulated outage")

    monkeypatch.setattr(kb, "embed_texts", broken_embed)
    hits, label = kb.search_objections_shared("stop calling me", 2)
    assert label == "keyword"  # degraded visibly, not crashed
    assert hits[0].index == 4


def test_missing_key_forces_keyword(monkeypatch):
    monkeypatch.setenv("KB_RETRIEVAL", "vector")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert kb.resolve_retrieval_mode() == "keyword"


def test_invalid_mode_rejected(monkeypatch):
    monkeypatch.setenv("KB_RETRIEVAL", "hybrid")
    with pytest.raises(ValueError, match="KB_RETRIEVAL"):
        kb.resolve_retrieval_mode()


def test_stale_cache_fails_loudly(fake_cache, monkeypatch):
    tampered = json.loads(fake_cache.read_text())
    tampered["fingerprint"] = "deadbeef"
    fake_cache.write_text(json.dumps(tampered))
    with pytest.raises(ValueError, match="build_kb"):
        kb.load_entry_embeddings()


def test_missing_cache_degrades_shared_search(monkeypatch, tmp_path):
    monkeypatch.setenv("KB_RETRIEVAL", "vector")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(kb, "EMBEDDING_CACHE_PATH", tmp_path / "absent.json")
    hits, label = kb.search_objections_shared("stop calling me", 2)
    assert label == "keyword"  # degraded visibly, not crashed
    assert hits[0].index == 4


def test_cache_roundtrip_via_writer(monkeypatch, tmp_path):
    monkeypatch.setattr(kb, "EMBEDDING_CACHE_PATH", tmp_path / "cache.json")
    monkeypatch.setattr(
        kb, "embed_texts", lambda texts: [[float(i)] * 4 for i in range(len(texts))]
    )
    kb.write_entry_embeddings()
    matrix = kb.load_entry_embeddings()
    assert isinstance(matrix, np.ndarray) and matrix.shape == (10, 4)
