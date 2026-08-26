"""Call all nine agents in sequence and tally live-vs-fallback responses.

Mode selection:

  DEFAULT   live run against the configured Ollama host. Responses with
            fallback_used=false are genuine model output.
  --offline deliberately points Ollama at a closed port to exercise the
            degradation path. Every response WILL be a canned fallback -- this
            mode proves resilience, never model capability.

Runs the agents in-process (no server, no container needed) so it works both
inside the stack and on a bare checkout with Ollama on localhost.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

OFFLINE = "--offline" in sys.argv

if OFFLINE:
    os.environ["FALLBACK_TIMEOUT_MS"] = "300"
    os.environ["OLLAMA_HOST"] = "http://127.0.0.1:1/api"
else:
    os.environ.setdefault("OLLAMA_HOST", "http://localhost:11434/api")
    # CPU inference measured at 30-150s per generation agent on the demo box.
    os.environ.setdefault("FALLBACK_TIMEOUT_MS", "150000")
os.environ.setdefault("AUDIT_LOG_PATH", "./ai_agents_audit.log")

from agents.devops.data_drift import run_data_drift_agent  # noqa: E402
from agents.devops.failure_analysis import run_failure_analysis_agent  # noqa: E402
from agents.devops.smart_triggers import run_smart_triggers_agent  # noqa: E402
from agents.enrichment.classification import run_classification_agent  # noqa: E402
from agents.enrichment.deduplication import run_deduplication_agent  # noqa: E402
from agents.enrichment.metadata_tagging import run_metadata_tagging_agent  # noqa: E402
from agents.enrichment.over_declaration import run_over_declaration_agent  # noqa: E402
from agents.search.semantic_search import run_semantic_search_agent  # noqa: E402
from agents.search.smart_ranking import run_smart_ranking_agent  # noqa: E402

live_count = 0
fallback_count = 0
error_count = 0


async def call_agent(layer: str, name: str, agent, payload: dict) -> None:
    global live_count, fallback_count, error_count

    print("-" * 73)
    print(f"LAYER: {layer} | AGENT {name}")
    print("-" * 73)
    print(f"Input:\n{json.dumps(payload, indent=2)}")

    started = time.time()
    try:
        result = await agent(payload)
        data = result.model_dump(mode="json")
    except Exception as exc:  # noqa: BLE001 - a demo reports failures, it doesn't hide them
        error_count += 1
        print(f"Agent call failed: {exc}\n")
        return

    duration_ms = int((time.time() - started) * 1000)
    if data.get("fallback_used") is True:
        fallback_count += 1
        verdict = "FALLBACK (not model output)"
    else:
        live_count += 1
        verdict = "LIVE MODEL OUTPUT"

    # A 768-float embedding is noise in a console demo; report its shape instead.
    embedding = data.pop("query_embedding", None)
    if embedding:
        data["query_embedding_dimensions"] = len(embedding)

    print(f"\nResponse [{duration_ms}ms] -> {verdict}:")
    print(f"{json.dumps(data, indent=2)}\n")


async def run_demo() -> int:
    print("=" * 73)
    print("SEP PIPELINE AI AGENT LAYER - LANGCHAIN AGENT DEMO")
    print("=" * 73)
    print(f"Mode           : {'OFFLINE (fallback simulation)' if OFFLINE else 'LIVE (real Ollama inference)'}")
    print(f"Ollama host    : {os.environ['OLLAMA_HOST']}")
    print(f"Agent timeout  : {os.environ['FALLBACK_TIMEOUT_MS']}ms")
    print("=" * 73 + "\n")

    # ===== LAYER 1: AI_Enrichment (4 agents) =====
    await call_agent("AI_Enrichment", "classification", run_classification_agent, {
        "declaration_id": "DEC-2026-0001",
        "patent_title": "Radio Resource Control Connection Re-establishment for 5G NR Handover",
    })

    await call_agent("AI_Enrichment", "metadata-tagging", run_metadata_tagging_agent, {
        "declaration_id": "DEC-2026-0001",
        "raw_text": (
            "Radio Resource Control Connection Re-establishment for 5G NR Handover. A method "
            "for reducing interruption time during handover in a 5G New Radio network. Declared "
            "essential to 3GPP TS 38.331 Release 17. INPADOC family INPADOC-74829301."
        ),
    })

    await call_agent("AI_Enrichment", "over-declaration", run_over_declaration_agent, {
        "declaration_id": "DEC-2026-0004",
        "patent_number": "EP3991201B1",
        "specification_number": "TS 36.331",
        "claim_text": (
            "A user equipment comprising a transceiver configured to maintain a conditional "
            "handover configuration for a plurality of candidate target cells in a 5G New "
            "Radio network."
        ),
    })

    await call_agent("AI_Enrichment", "deduplication", run_deduplication_agent, {
        "targetRecord": {
            "declaration_id": "DEC-2026-0001",
            "patent_number": "EP3991201B1",
            "patent_title": "Radio Resource Control Connection Re-establishment for 5G NR Handover",
            "patent_abstract": "A method for reducing interruption time during handover in a 5G New Radio network.",
        },
        "candidateRecords": [
            {
                "declaration_id": "DEC-2026-0004",
                "patent_number": "EP3991201B1",
                "patent_title": "Radio Resource Control Connection Re-establishment for 5G NR Handover",
                "patent_abstract": "A method for reducing interruption time during handover in a 5G New Radio network.",
            },
            {
                "declaration_id": "DEC-2026-0002",
                "patent_number": "EP3512345A1",
                "patent_title": "Uplink Power Control Signalling for LTE Carrier Aggregation",
                "patent_abstract": "Techniques for controlling uplink transmit power across multiple component carriers.",
            },
        ],
        "threshold": 0.85,
    })

    # ===== LAYER 2: AI_DevOps (3 agents) =====
    await call_agent("AI_DevOps", "smart-triggers", run_smart_triggers_agent, {
        "batch_id": "BATCH-ETL-9042",
        "records_modified_count": 125,
        "fields_changed": ["licensing_terms", "technology_generation"],
        "total_index_size": 50000,
    })

    await call_agent("AI_DevOps", "failure-analysis", run_failure_analysis_agent, {
        "run_id": "RUN-ERR-404",
        "failed_stage": "validation",
        "error_logs": (
            "ValidationError: patent_number: '' is not a recognised patent number (expected a "
            "jurisdiction prefix such as EP/US/CN followed by digits) in DEC-2026-0005."
        ),
    })

    await call_agent("AI_DevOps", "data-drift", run_data_drift_agent, {
        "batch_id": "BATCH-ETL-9042",
        "current_stats": {
            "record_volume": 5200,
            "null_rate_percentage": 31.0,
            "declarant_distribution_hash": "a3f9c21e77b4",
        },
        "baseline_stats": {"mean_volume": 5000, "std_dev_volume": 120, "mean_null_rate": 4.0},
        "threshold_z_score": 2.0,
    })

    # ===== LAYER 3: AI_Search (2 agents) =====
    await call_agent("AI_Search", "semantic-search", run_semantic_search_agent, {
        "query": "5G handover latency reduction",
        "candidate_records": [
            {
                "id": "DEC-2026-0001",
                "patent_number": "EP3991201B1",
                "title": "Radio Resource Control Connection Re-establishment for 5G NR Handover",
                "abstract": "A method for reducing interruption time during handover in a 5G New Radio network.",
            },
            {
                "id": "DEC-2026-0002",
                "patent_number": "EP3512345A1",
                "title": "Uplink Power Control Signalling for LTE Carrier Aggregation",
                "abstract": "Techniques for controlling uplink transmit power across multiple component carriers.",
            },
        ],
    })

    await call_agent("AI_Search", "smart-ranking", run_smart_ranking_agent, {
        "candidates": [
            {
                "id": "DEC-2026-0002",
                "patent_number": "EP3512345A1",
                "vector_similarity": 0.62,
                "declaration_date": "2023-09-30",
                "essentiality_confidence": 0.55,
                "licensing_terms": "FRAND",
            },
            {
                "id": "DEC-2026-0001",
                "patent_number": "EP3991201B1",
                "vector_similarity": 0.91,
                "declaration_date": "2024-03-14",
                "essentiality_confidence": 0.88,
                "licensing_terms": "FRAND",
            },
        ],
        "weights": {"similarity": 0.5, "recency": 0.3, "essentiality": 0.2},
    })

    return summarize()


def summarize() -> int:
    total = live_count + fallback_count + error_count
    print("=" * 73)
    print(f"DEMO SUMMARY ({total} agent calls)")
    print(f"  Live model output : {live_count}")
    print(f"  Fallback returned : {fallback_count}")
    print(f"  Errors            : {error_count}")
    print("=" * 73)
    if OFFLINE:
        print("Offline mode: every fallback above is EXPECTED. This run proves graceful")
        print("degradation only -- it does NOT demonstrate model capability.")
    elif fallback_count > 0:
        print(f"WARNING: {fallback_count} agent(s) fell back despite live mode. Ollama may be")
        print("unreachable, the model may be missing, or inference exceeded the timeout.")
    elif error_count == 0:
        print("All agents returned genuine model output (fallback_used=false).")
    print("=" * 73 + "\n")
    return 1 if error_count > 0 else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run_demo()))
