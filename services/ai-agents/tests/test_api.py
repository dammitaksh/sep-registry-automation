"""HTTP contract of the agent service, exercised through the real FastAPI app.

Complements test_fallback.py: that one asserts what an agent returns, this one
asserts what a *caller* sees -- status codes, response shape, and the promise
that a dead model is still an HTTP 200.
"""

import pytest
from fastapi.testclient import TestClient

import main
from agents.search.semantic_search import normalize_score
from agents.search.smart_ranking import (
    RankingWeights,
    SmartRankingCandidate,
    deterministic_score,
)


@pytest.fixture
def client():
    # lifespan is not entered, so the boot smoke test never runs here.
    return TestClient(main.app)


def test_health_reports_service_identity(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"
    assert response.json()["service"] == "sep-ai-agents"


def test_config_reports_what_agents_are_wired_to(client):
    payload = client.get("/config").json()
    assert payload["framework"] == "langchain"
    assert payload["generation_model"]
    assert payload["embedding_model"]
    # The /api suffix is stripped for the Python client but reported as configured.
    assert payload["ollama_host"].endswith("/api")
    assert not payload["ollama_base_url"].endswith("/api")


@pytest.mark.parametrize(
    "endpoint,payload",
    [
        ("/enrichment/classification", {"declaration_id": "DEC-1", "patent_title": "5G"}),
        ("/enrichment/metadata-tagging", {"declaration_id": "DEC-1", "raw_text": "3GPP"}),
        (
            "/enrichment/over-declaration",
            {
                "declaration_id": "DEC-1",
                "patent_number": "EP1",
                "specification_number": "TS 38.331",
                "claim_text": "A method...",
            },
        ),
        (
            "/enrichment/deduplication",
            {
                "targetRecord": {"declaration_id": "DEC-1", "patent_number": "EP1"},
                "candidateRecords": [],
            },
        ),
        (
            "/devops/smart-triggers",
            {
                "batch_id": "B1",
                "records_modified_count": 1,
                "fields_changed": ["status"],
                "total_index_size": 10,
            },
        ),
        (
            "/devops/failure-analysis",
            {"run_id": "R1", "failed_stage": "validation", "error_logs": "boom"},
        ),
        (
            "/devops/data-drift",
            {
                "batch_id": "B1",
                "current_stats": {
                    "record_volume": 1,
                    "null_rate_percentage": 0.0,
                    "declarant_distribution_hash": "x",
                },
                "baseline_stats": {
                    "mean_volume": 1,
                    "std_dev_volume": 1,
                    "mean_null_rate": 0.0,
                },
            },
        ),
        ("/search/semantic-search", {"query": "5G handover", "candidate_records": []}),
        ("/search/smart-ranking", {"candidates": []}),
    ],
)
def test_agent_endpoint_degrades_to_200_with_ollama_down(client, endpoint, payload):
    """No agent may surface an LLM outage as a 5xx to its caller."""
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200, response.text
    assert "fallback_used" in response.json()


def test_bad_input_is_a_400_not_a_fallback(client):
    """Malformed input is the caller's bug -- it must not be masked as degradation."""
    response = client.post("/enrichment/classification", json={"patent_title": "no id"})
    assert response.status_code == 400
    assert "error" in response.json()


def test_empty_candidate_list_is_a_real_answer_not_a_fallback(client):
    """Nothing to rank is a legitimate result, reachable without touching a model."""
    response = client.post("/search/smart-ranking", json={"candidates": []})
    assert response.status_code == 200
    assert response.json() == {"ranked_candidates": [], "fallback_used": False}


@pytest.mark.parametrize(
    "raw,expected",
    [
        (0.95, 0.95),   # already in contract
        (8.0, 0.8),     # 0-10 scale
        (85.0, 0.85),   # percentage scale
        (-3.0, 0.0),    # clamped
        (1000.0, 1.0),  # clamped
        (float("nan"), 0.0),
        (float("inf"), 0.0),
    ],
)
def test_normalize_score_coerces_model_scales_into_contract(raw, expected):
    assert normalize_score(raw) == expected


def test_deterministic_ranking_matches_documented_weights():
    candidate = SmartRankingCandidate(
        id="1",
        patent_number="EP999",
        vector_similarity=0.9,
        declaration_date="2025-01-01",
        essentiality_confidence=0.8,
        licensing_terms="FRAND",
    )
    weights = RankingWeights()
    # 0.9*0.5 + ((2025-2000)/25 = 1.0)*0.3 + 0.8*0.2
    assert deterministic_score(candidate, weights) == pytest.approx(0.91)


def test_deterministic_ranking_survives_an_unparseable_date():
    candidate = SmartRankingCandidate(
        id="1",
        patent_number="EP999",
        vector_similarity=0.0,
        declaration_date="not-a-date",
        essentiality_confidence=0.0,
        licensing_terms="FRAND",
    )
    # Falls back to the documented 2015 default rather than raising: (2015-2000)/25*0.3
    assert deterministic_score(candidate, RankingWeights()) == pytest.approx(0.18)
