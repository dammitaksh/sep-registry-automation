"""AI agent layer fallback validation (simulating Ollama unreachable).

Direct port of the TypeScript vitest suite this service replaced, plus the
coverage that suite never had: that the fallback is actually audited, and that
`fallback_used` is a promise about provenance, not decoration.
"""

import json

from agents.devops.data_drift import run_data_drift_agent
from agents.devops.failure_analysis import run_failure_analysis_agent
from agents.devops.smart_triggers import run_smart_triggers_agent
from agents.enrichment.classification import run_classification_agent
from agents.enrichment.deduplication import run_deduplication_agent
from agents.enrichment.metadata_tagging import run_metadata_tagging_agent
from agents.enrichment.over_declaration import run_over_declaration_agent
from agents.search.semantic_search import run_semantic_search_agent
from agents.search.smart_ranking import run_smart_ranking_agent


async def test_deduplication_agent_returns_safe_fallback():
    result = await run_deduplication_agent({
        "targetRecord": {"declaration_id": "DEC-1", "patent_number": "EP123"},
        "candidateRecords": [{"declaration_id": "DEC-2", "patent_number": "EP124"}],
    })
    assert result.fallback_used is True
    assert result.matches == []


async def test_metadata_tagging_agent_returns_safe_fallback():
    result = await run_metadata_tagging_agent({
        "declaration_id": "DEC-1",
        "raw_text": "3GPP TS 38.331 5G NR RRC protocol specification declaration.",
    })
    assert result.fallback_used is True
    assert result.standard_project == "Unknown"
    assert result.confidence == 0


async def test_over_declaration_agent_returns_safe_fallback():
    result = await run_over_declaration_agent({
        "declaration_id": "DEC-1",
        "patent_number": "EP123",
        "specification_number": "38.331",
        "claim_text": "A method of wireless communications comprising sending a preamble...",
    })
    assert result.fallback_used is True
    assert result.is_overdeclaration_suspected is False


async def test_classification_agent_returns_safe_fallback():
    result = await run_classification_agent({
        "declaration_id": "DEC-1",
        "patent_title": "5G radio access network method",
    })
    assert result.fallback_used is True
    assert result.standard_project == "3GPP"
    assert result.licensing_terms == "FRAND"


async def test_smart_triggers_agent_returns_safe_fallback():
    result = await run_smart_triggers_agent({
        "batch_id": "BATCH-001",
        "records_modified_count": 50,
        "fields_changed": ["licensing_terms"],
        "total_index_size": 10000,
    })
    assert result.fallback_used is True
    assert result.decision == "incremental"


async def test_failure_analysis_agent_returns_safe_fallback():
    result = await run_failure_analysis_agent({
        "run_id": "RUN-101",
        "failed_stage": "ingestion",
        "error_logs": "ConnectionRefusedError: Failed to connect to database host.",
    })
    assert result.fallback_used is True
    assert result.suggested_stage_to_rerun == "none"
    assert result.requires_human_confirmation is True


async def test_data_drift_agent_returns_safe_fallback():
    result = await run_data_drift_agent({
        "batch_id": "BATCH-002",
        "current_stats": {
            "record_volume": 500,
            "null_rate_percentage": 2.5,
            "declarant_distribution_hash": "abc",
        },
        "baseline_stats": {
            "mean_volume": 480,
            "std_dev_volume": 20,
            "mean_null_rate": 2.0,
        },
    })
    assert result.fallback_used is True
    assert result.drift_detected is False


async def test_semantic_search_agent_returns_safe_fallback():
    result = await run_semantic_search_agent({
        "query": "wireless handover 5G",
        "candidate_records": [
            {
                "id": "1",
                "patent_number": "EP999",
                "title": "Handover method",
                "abstract": "Abstract text",
            }
        ],
    })
    assert result.fallback_used is True
    assert len(result.reranked_results) == 1
    assert result.reranked_results[0].relevance_score == 1.0


async def test_smart_ranking_agent_returns_safe_fallback():
    result = await run_smart_ranking_agent({
        "candidates": [
            {
                "id": "1",
                "patent_number": "EP999",
                "vector_similarity": 0.9,
                "declaration_date": "2022-01-01",
                "essentiality_confidence": 0.8,
                "licensing_terms": "FRAND",
            }
        ]
    })
    assert result.fallback_used is True
    assert len(result.ranked_candidates) == 1
    assert result.ranked_candidates[0].composite_score > 0


async def test_every_fallback_is_audited(offline_ollama):
    """A silent fallback is the failure mode this log exists to prevent."""
    await run_classification_agent({"declaration_id": "DEC-1", "patent_title": "5G method"})

    entries = [
        json.loads(line)
        for line in offline_ollama.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(entries) == 1
    assert entries[0]["event"] == "AI_FALLBACK"
    assert entries[0]["level"] == "WARN"
    assert entries[0]["agent"] == "ClassificationAgent"
    assert entries[0]["reason"]
    # The input that triggered it has to be recoverable from the log alone.
    assert entries[0]["payload"]["declaration_id"] == "DEC-1"
