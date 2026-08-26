"""Unit tests for the AI enrichment pass in services/validation/main.py.

Offline like the rest of the suite: the agent layer is never contacted. Every
test either leaves AI_AGENTS_URL unset (feature off) or stubs `requests` inside
the reloaded `ai_agents` module, so these prove the *integration contract* --
what validation does with an agent's answer -- not model behaviour, which is
services/ai-agents/tests/'s job.

The contract under test (docs/ai_agent_integration.md Layer 1, as implemented):
  - deterministic output is never overwritten by a model
  - advisory findings never mutate a record or drop one
  - an unreachable, disabled, or slow agent layer changes nothing at all
"""

import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from .conftest import JSON_SHAPED_RECORD


def _build_ai_client(
    raw_dir: Path,
    processed_dir: Path,
    log_file: Path,
    schema_path: Path,
    ai_url: str = "http://ai-agents:8004",
    ai_enabled: str = "true",
) -> tuple[TestClient, types.ModuleType, types.ModuleType]:
    """Reload main + ai_agents with AI enrichment configured on."""
    env = {
        "RAW_DATA_PATH": str(raw_dir),
        "PROCESSED_DATA_PATH": str(processed_dir),
        "AUDIT_LOG_PATH": str(log_file),
        "SCHEMA_PATH": str(schema_path),
        "DATABASE_URL": "",
        "PIPELINE_VERSION": "test-0.0.1",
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

        return TestClient(m.app), m, ai_module


class _StubResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class _StubAgents:
    """Stand-in for the agent layer: records calls, replies from a route table."""

    def __init__(self, routes: dict[str, dict], healthy: bool = True):
        self.routes = routes
        self.healthy = healthy
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, timeout: float = 0):  # noqa: ARG002
        return _StubResponse({}, 200 if self.healthy else 503)

    def post(self, url: str, json: dict, timeout: float = 0):  # noqa: A002, ARG002
        path = url.split("8004", 1)[-1]
        self.calls.append((path, json))
        if path not in self.routes:
            return _StubResponse({}, 404)
        return _StubResponse(self.routes[path])

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]


@pytest.fixture()
def ai_client(raw_dir, processed_dir, log_file, schema_path):
    return _build_ai_client(raw_dir, processed_dir, log_file, schema_path)


def _write(raw_dir: Path, record: dict) -> None:
    (raw_dir / f"{record['declaration_id']}.json").write_text(json.dumps(record), encoding="utf-8")


def _record_without(*fields: str, **overrides) -> dict:
    record = {**JSON_SHAPED_RECORD, **overrides}
    for field in fields:
        record.pop(field, None)
    return record


# ---------------------------------------------------------------------------
# 1. The feature is off unless it is explicitly configured on
# ---------------------------------------------------------------------------

class TestEnrichmentIsOptional:
    def test_no_url_configured_means_no_enrichment(
        self, raw_dir, processed_dir, log_file, schema_path
    ):
        client, _m, _ai = _build_ai_client(
            raw_dir, processed_dir, log_file, schema_path, ai_url=""
        )
        _write(raw_dir, JSON_SHAPED_RECORD)
        body = client.post("/validate").json()
        assert body["ai_enrichment"] == {
            "enabled": False,
            "reachable": False,
            "records_enriched": 0,
            "fields_filled": 0,
            "agent_calls": 0,
            "fallback_responses": 0,
            "overdeclaration_suspected": [],
            "near_duplicates": [],
        }
        assert body["records_valid"] == 1

    def test_flag_off_means_no_enrichment(
        self, raw_dir, processed_dir, log_file, schema_path
    ):
        client, _m, _ai = _build_ai_client(
            raw_dir, processed_dir, log_file, schema_path, ai_enabled="false"
        )
        _write(raw_dir, JSON_SHAPED_RECORD)
        assert client.post("/validate").json()["ai_enrichment"]["enabled"] is False

    def test_query_param_forces_a_deterministic_run(self, ai_client, raw_dir):
        client, _m, ai_module = ai_client
        stub = _StubAgents({})
        _write(raw_dir, JSON_SHAPED_RECORD)
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate?ai=false").json()
        assert body["ai_enrichment"]["skipped_by_request"] is True
        assert stub.calls == []

    def test_unreachable_agents_skip_the_pass_without_failing_the_run(
        self, ai_client, raw_dir, log_file
    ):
        client, _m, ai_module = ai_client
        stub = _StubAgents({}, healthy=False)
        _write(raw_dir, JSON_SHAPED_RECORD)
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate").json()

        assert body["status"] == "success"
        assert body["records_valid"] == 1
        assert body["ai_enrichment"] == {
            "enabled": True,
            "reachable": False,
            "records_enriched": 0,
            "fields_filled": 0,
            "agent_calls": 0,
            "fallback_responses": 0,
            "overdeclaration_suspected": [],
            "near_duplicates": [],
        }
        # Only the probe was attempted -- not one call per record.
        assert stub.paths() == []
        assert "ai_enrichment_skipped" in log_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. Gap-filling only -- the rules always win
# ---------------------------------------------------------------------------

class TestGapFillingOnly:
    def test_derived_generation_is_never_sent_to_a_model(self, ai_client, raw_dir):
        """TS 38.331 derives 5G deterministically, so classification must not run."""
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/classification": {
                "standard_project": "DECT",
                "technology_generation": "2G",
                "licensing_terms": "Other",
                "fallback_used": False,
            }
        })
        _write(raw_dir, JSON_SHAPED_RECORD)
        with patch.object(ai_module, "requests", stub):
            client.post("/validate")

        assert "/enrichment/classification" not in stub.paths()

    def test_classification_fills_a_generation_the_rules_could_not_derive(
        self, ai_client, raw_dir, processed_dir
    ):
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/classification": {
                "standard_project": "3GPP",
                "technology_generation": "5G",
                "licensing_terms": "FRAND",
                "fallback_used": False,
            }
        })
        # No specification_number -> SERIES_TO_GENERATION has nothing to work with.
        _write(raw_dir, _record_without("specification_number", "release_version"))
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate").json()

        assert "/enrichment/classification" in stub.paths()
        assert body["ai_enrichment"]["fields_filled"] >= 1
        written = json.loads((processed_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert written["technology_generation"] == "5G"
        # An AI-touched record is marked as such rather than passing for normalized.
        assert written["normalization_status"] == "ai-enriched"

    def test_a_fallback_response_fills_nothing(self, ai_client, raw_dir, processed_dir):
        """fallback_used=true is a canned default, not an answer -- never persist it."""
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/classification": {
                "standard_project": "3GPP",
                "technology_generation": "Unknown",
                "licensing_terms": "FRAND",
                "fallback_used": True,
            }
        })
        _write(raw_dir, _record_without("specification_number", "release_version"))
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate").json()

        assert body["ai_enrichment"]["fallback_responses"] >= 1
        assert body["ai_enrichment"]["fields_filled"] == 0
        written = json.loads((processed_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert written["technology_generation"] is None
        assert written["normalization_status"] != "ai-enriched"

    def test_metadata_tagging_fills_only_the_missing_release(
        self, ai_client, raw_dir, processed_dir
    ):
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/metadata-tagging": {
                "standard_project": "3GPP",
                "release_version": "Release 17",
                "technology_area": "5G NR",
                "patent_family_id": "SHOULD-NOT-OVERWRITE",
                "confidence": 0.9,
                "fallback_used": False,
            }
        })
        _write(raw_dir, _record_without("release_version"))
        with patch.object(ai_module, "requests", stub):
            client.post("/validate")

        written = json.loads((processed_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert written["release_version"] == "Release 17"
        # patent_family_id was already present in the source record.
        assert written["patent_family_id"] == "INPADOC-74829301"

    def test_patent_family_id_is_never_written_from_a_model(
        self, ai_client, raw_dir, processed_dir
    ):
        """It is an EPO INPADOC id -- a foreign key into a database the model
        has never seen. Observed live, asked for one, the model answered with
        the specification number instead. A wrong-but-plausible external
        identifier is worse than a null one."""
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/metadata-tagging": {
                "standard_project": "3GPP",
                "release_version": "Release 16",
                "technology_area": "5G NR",
                "patent_family_id": "TS 38.321",
                "confidence": 0.9,
                "fallback_used": False,
            }
        })
        _write(raw_dir, _record_without("release_version", "patent_family_id"))
        with patch.object(ai_module, "requests", stub):
            client.post("/validate")

        written = json.loads((processed_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert written["release_version"] == "Release 16"
        assert written["patent_family_id"] is None


# ---------------------------------------------------------------------------
# 3. Advisory findings stay advisory
# ---------------------------------------------------------------------------

class TestAdvisoryFindingsNeverMutateRecords:
    def test_suspected_overdeclaration_is_reported_not_persisted(
        self, ai_client, raw_dir, processed_dir, log_file
    ):
        """A 3B model must not be able to mark a patent over-declared in the registry."""
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/over-declaration": {
                "is_overdeclaration_suspected": True,
                "confidence_score": 0.77,
                "triggering_claim_snippet": "a transceiver configured to",
                "reasoning": "Claim language is broader than the cited specification.",
                "fallback_used": False,
            }
        })
        _write(raw_dir, {**JSON_SHAPED_RECORD, "patent_abstract": "A method for handover."})
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate").json()

        suspected = body["ai_enrichment"]["overdeclaration_suspected"]
        assert len(suspected) == 1
        assert suspected[0]["declaration_id"] == "DEC-2026-0001"
        assert suspected[0]["already_flagged_by_rules"] is False

        # The deterministic column is untouched: one record cannot be a
        # multi-series over-declaration, and no model may say otherwise.
        assert body["overdeclarations_flagged"] == 0
        written = json.loads((processed_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert written["is_overdeclaration"] is False
        assert "ai_overdeclaration_suspected" in log_file.read_text(encoding="utf-8")

    def test_near_duplicates_are_reported_not_dropped(self, ai_client, raw_dir, log_file):
        """Semantic near-duplicates go to a human; only the exact pass may drop."""
        client, _m, ai_module = ai_client
        stub = _StubAgents({
            "/enrichment/deduplication": {
                "matches": [
                    {
                        "candidate_id": "DEC-2026-0002",
                        "similarity_score": 0.97,
                        "requires_human_review": True,
                    }
                ],
                "fallback_used": False,
            }
        })
        _write(raw_dir, JSON_SHAPED_RECORD)
        _write(raw_dir, {
            **JSON_SHAPED_RECORD,
            "declaration_id": "DEC-2026-0002",
            "patent_number": "US11470532B2",
            "specification_number": "TS 38.300",
        })
        with patch.object(ai_module, "requests", stub):
            body = client.post("/validate").json()

        # Both records survive -- the finding is advice, not an action.
        assert body["records_valid"] == 2
        assert body["records_skipped_as_duplicate"] == 0
        findings = body["ai_enrichment"]["near_duplicates"]
        assert len(findings) == 1
        assert findings[0]["near_duplicate_of"] == "DEC-2026-0002"
        assert findings[0]["requires_human_review"] is True
        assert "ai_near_duplicate_detected" in log_file.read_text(encoding="utf-8")

    def test_a_reciprocal_match_is_reported_once(self, ai_client, raw_dir):
        """A near-duplicate pair is symmetric; a reviewer should see one row, not two."""
        client, _m, ai_module = ai_client

        class _Reciprocal(_StubAgents):
            def post(self, url: str, json: dict, timeout: float = 0):  # noqa: A002, ARG002
                path = url.split("8004", 1)[-1]
                self.calls.append((path, json))
                if path != "/enrichment/deduplication":
                    return _StubResponse({}, 404)
                # Whoever is the target, the other one always matches back.
                other = json["candidateRecords"][0]["declaration_id"]
                return _StubResponse({
                    "matches": [{
                        "candidate_id": other,
                        "similarity_score": 0.99,
                        "requires_human_review": True,
                    }],
                    "fallback_used": False,
                })

        _write(raw_dir, JSON_SHAPED_RECORD)
        _write(raw_dir, {
            **JSON_SHAPED_RECORD,
            "declaration_id": "DEC-2026-0002",
            "patent_number": "US11470532B2",
            "specification_number": "TS 38.300",
        })
        with patch.object(ai_module, "requests", _Reciprocal({})):
            findings = client.post("/validate").json()["ai_enrichment"]["near_duplicates"]

        assert len(findings) == 1
