"""Unit tests for GET /search/semantic -- the AI-backed search path.

Offline like the rest of the api suite: Manticore is faked, and the agent layer
is stubbed inside the reloaded `ai_agents` module. What these prove is the
integration contract (docs/ai_agent_integration.md Layer 3):

  - retrieval is always Manticore's; the LLM only reorders a shortlist
  - an id the retrieval set never contained can never reach a caller
  - a disabled, unreachable, or fallen-back agent still returns real results
"""

import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from .test_api import FakeResponse, TEST_API_KEY

MANTICORE_ROWS = [
    {
        "declaration_id": "DEC-2026-0001",
        "patent_number": "EP3991201B1",
        "patent_title": "RRC Re-establishment for 5G NR Handover",
        "score": 2000,
    },
    {
        "declaration_id": "DEC-2026-0002",
        "patent_number": "EP3512345A1",
        "patent_title": "Uplink Power Control for LTE Carrier Aggregation",
        "score": 1500,
    },
]


def _build_ai_client(
    ai_url: str = "http://ai-agents:8004",
    ai_enabled: str = "true",
) -> tuple[TestClient, types.ModuleType, types.ModuleType]:
    env = {
        "DATABASE_URL": "",
        "MANTICORE_URL": "http://manticoresearch:9308",
        "INDEX_NAME": "sep_records",
        "PIPELINE_VERSION": "test-0.0.1",
        "API_KEY": TEST_API_KEY,
        "AI_AGENTS_URL": ai_url,
        "AI_AGENTS_ENABLED": ai_enabled,
    }
    with patch.dict(os.environ, env):
        sys.modules.pop("main", None)
        sys.modules.pop("ai_agents", None)
        service_root = str(Path(__file__).parent.parent)
        if service_root not in sys.path:
            sys.path.insert(0, service_root)
        import ai_agents as ai_module  # noqa: PLC0415
        import main as m  # noqa: PLC0415

        client = TestClient(m.app, headers={"X-API-Key": TEST_API_KEY})
        return client, m, ai_module


class _StubAgents:
    def __init__(self, routes: dict[str, dict], healthy: bool = True):
        self.routes = routes
        self.healthy = healthy
        self.calls: list[str] = []

    def get(self, url: str, timeout: float = 0):  # noqa: ARG002
        return FakeResponse(200 if self.healthy else 503, {})

    def post(self, url: str, json: dict, timeout: float = 0):  # noqa: A002, ARG002
        path = url.split("8004", 1)[-1]
        self.calls.append(path)
        if path not in self.routes:
            return FakeResponse(404, {})
        return FakeResponse(200, self.routes[path])


@pytest.fixture()
def manticore_hits(mocker):
    """Every test here retrieves the same two rows from Manticore."""
    def _apply(module):
        mocker.patch.object(
            module.requests,
            "post",
            return_value=FakeResponse(200, [{"data": list(MANTICORE_ROWS)}]),
        )
    return _apply


RERANKED_REVERSED = {
    "reranked_results": [
        {
            "id": "DEC-2026-0002",
            "patent_number": "EP3512345A1",
            "relevance_score": 0.91,
            "rationale": "Closer semantic match to the query intent.",
        },
        {
            "id": "DEC-2026-0001",
            "patent_number": "EP3991201B1",
            "relevance_score": 0.42,
            "rationale": "Related but off-topic.",
        },
    ],
    "fallback_used": False,
}


class TestSemanticSearchRequiresAuth:
    def test_no_key_is_401(self):
        client, _m, _ai = _build_ai_client()
        client.headers.pop("X-API-Key")
        assert client.get("/search/semantic?q=5G").status_code == 401


class TestSemanticSearchDegradesGracefully:
    def test_disabled_agents_return_plain_manticore_order(self, manticore_hits):
        client, m, _ai = _build_ai_client(ai_url="")
        manticore_hits(m)
        body = client.get("/search/semantic?q=5G+handover").json()

        assert body["ai"] == {"enabled": False, "reranked": False, "ranked": False}
        assert [row["declaration_id"] for row in body["results"]] == [
            "DEC-2026-0001",
            "DEC-2026-0002",
        ]

    def test_unreachable_agents_return_plain_manticore_order(self, manticore_hits):
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({}, healthy=False)
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G+handover").json()

        assert body["ai"]["reranked"] is False
        assert len(body["results"]) == 2
        assert stub.calls == []

    def test_a_fallback_rerank_is_reported_and_not_applied(self, manticore_hits):
        """fallback_used means "index order restated" -- do not present it as AI ranking."""
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({
            "/search/semantic-search": {
                "reranked_results": [
                    {
                        "id": "DEC-2026-0002",
                        "patent_number": "EP3512345A1",
                        "relevance_score": 1.0,
                        "rationale": "LLM re-ranking unavailable; preserved original order.",
                    }
                ],
                "fallback_used": True,
            }
        })
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G+handover&top_k=2").json()

        assert body["ai"]["reranked"] is False
        assert body["ai"]["fallback_used"] is True
        assert [row["declaration_id"] for row in body["results"]] == [
            "DEC-2026-0001",
            "DEC-2026-0002",
        ]
        assert "relevance_score" not in body["results"][0]


class TestSemanticSearchAppliesAgentOutput:
    def test_rerank_reorders_the_manticore_results(self, manticore_hits):
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({"/search/semantic-search": RERANKED_REVERSED})
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G+handover&top_k=2").json()

        assert body["ai"]["reranked"] is True
        assert [row["declaration_id"] for row in body["results"]] == [
            "DEC-2026-0002",
            "DEC-2026-0001",
        ]
        # The rows are still Manticore's rows, now carrying the agent's verdict.
        assert body["results"][0]["patent_title"].startswith("Uplink Power Control")
        assert body["results"][0]["relevance_score"] == 0.91
        assert body["results"][0]["relevance_rationale"]

    def test_an_id_manticore_never_returned_cannot_reach_the_caller(self, manticore_hits):
        """A hallucinated declaration_id would be a registry hit for a patent
        that was never retrieved. The agent filters these too; this is the
        second gate, at the boundary where results become an API response."""
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({
            "/search/semantic-search": {
                "reranked_results": [
                    {
                        "id": "DEC-9999-9999",
                        "patent_number": "EP0000000A0",
                        "relevance_score": 0.99,
                        "rationale": "Invented.",
                    },
                    {
                        "id": "DEC-2026-0001",
                        "patent_number": "EP3991201B1",
                        "relevance_score": 0.8,
                        "rationale": "Real.",
                    },
                ],
                "fallback_used": False,
            }
        })
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G+handover").json()

        returned = [row["declaration_id"] for row in body["results"]]
        assert returned == ["DEC-2026-0001"]
        assert "DEC-9999-9999" not in str(body)

    def test_top_k_is_honoured_after_reranking(self, manticore_hits):
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({"/search/semantic-search": RERANKED_REVERSED})
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G&top_k=1").json()

        assert body["count"] == 1
        assert body["results"][0]["declaration_id"] == "DEC-2026-0002"

    def test_smart_ranking_is_off_unless_asked_for(self, manticore_hits):
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({"/search/semantic-search": RERANKED_REVERSED})
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G").json()

        assert "/search/smart-ranking" not in stub.calls
        assert body["ai"]["ranked"] is False

    def test_smart_ranking_reorders_by_composite_score_when_requested(self, manticore_hits):
        client, m, ai_module = _build_ai_client()
        manticore_hits(m)
        stub = _StubAgents({
            "/search/semantic-search": RERANKED_REVERSED,
            "/search/smart-ranking": {
                "ranked_candidates": [
                    {
                        "id": "DEC-2026-0001",
                        "patent_number": "EP3991201B1",
                        "composite_score": 0.88,
                        "ranking_explanation": "Recent and highly essential.",
                    },
                    {
                        "id": "DEC-2026-0002",
                        "patent_number": "EP3512345A1",
                        "composite_score": 0.51,
                        "ranking_explanation": "Older declaration.",
                    },
                ],
                "fallback_used": False,
            },
        })
        with patch.object(ai_module, "requests", stub):
            body = client.get("/search/semantic?q=5G&rank=true").json()

        assert "/search/smart-ranking" in stub.calls
        assert body["ai"]["ranked"] is True
        # Re-ranking put 0002 first; composite ranking puts 0001 back on top.
        assert [row["declaration_id"] for row in body["results"]] == [
            "DEC-2026-0001",
            "DEC-2026-0002",
        ]
        assert body["results"][0]["composite_score"] == 0.88
        assert body["results"][0]["ranking_explanation"]
