"""Unit tests for services/indexing/main.py

Fully offline -- no Docker, no live Manticore, no live Postgres. Manticore
responses are faked; the agent layer is stubbed inside the reloaded `ai_agents`
module. This suite exists because indexing was the only Python service without
one: the integration suite exercised it end-to-end, which is not the same as
pinning its behaviour.

Test coverage map against requirements (docs/requirements.md):
  FR-18  Index validated records into the search engine  -> TestIndexEndpoint
  FR-19  Stable document identity across re-indexing      -> TestDocumentShape
  FR-20  Searchable immediately after indexing            -> TestIndexEndpoint
  NFR-13 Graceful partial-failure handling                -> TestIndexEndpoint
  AI Layer 2 (docs/ai_agent_integration.md)               -> TestSmartTriggerIsAdvisory,
                                                             TestFailureDiagnosis
"""

import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

VALID_RECORD = {
    "declaration_id": "DEC-2026-0001",
    "patent_number": "EP3991201B1",
    "declarant_company": "Nokia Technologies Oy",
    "standard_project": "3GPP",
    "specification_number": "TS 38.331",
    "specification_series": 38,
    "technology_generation": "5G",
    "licensing_terms": "FRAND",
    "status": "active",
    "is_overdeclaration": False,
    "patent_title": "RRC Re-establishment for 5G NR Handover",
    "inventors": ["Mikko Virtanen"],
    "cpc_codes": ["H04W36/00"],
}


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = text

    def json(self):
        return self._json


def _build_client(
    processed_dir: Path,
    log_file: Path,
    ai_url: str = "",
) -> tuple[TestClient, types.ModuleType, types.ModuleType]:
    env = {
        "PROCESSED_DATA_PATH": str(processed_dir),
        "AUDIT_LOG_PATH": str(log_file),
        "MANTICORE_URL": "http://manticoresearch:9308",
        "INDEX_NAME": "sep_records",
        "DATABASE_URL": "",
        "PIPELINE_VERSION": "test-0.0.1",
        "AI_AGENTS_URL": ai_url,
        "AI_AGENTS_ENABLED": "true",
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


@pytest.fixture()
def processed_dir(tmp_path: Path) -> Path:
    d = tmp_path / "processed"
    d.mkdir()
    return d


@pytest.fixture()
def log_file(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "indexing_audit.log"


def _write(processed_dir: Path, record: dict) -> None:
    (processed_dir / f"{record['declaration_id']}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 1. Document shape and identity -- FR-18, FR-19
# ---------------------------------------------------------------------------

class TestDocumentShape:
    def test_doc_id_is_stable_across_calls(self, processed_dir, log_file):
        _client, m, _ai = _build_client(processed_dir, log_file)
        assert m.doc_id("DEC-2026-0001") == m.doc_id("DEC-2026-0001")

    def test_doc_id_differs_per_declaration(self, processed_dir, log_file):
        _client, m, _ai = _build_client(processed_dir, log_file)
        assert m.doc_id("DEC-2026-0001") != m.doc_id("DEC-2026-0002")

    def test_lists_are_flattened_and_booleans_become_ints(self, processed_dir, log_file):
        """Manticore's column types have no arrays and no booleans."""
        _client, m, _ai = _build_client(processed_dir, log_file)
        doc = m.to_document({**VALID_RECORD, "is_overdeclaration": True})
        assert doc["inventors"] == "Mikko Virtanen"
        assert doc["cpc_codes"] == "H04W36/00"
        assert doc["is_overdeclaration"] == 1

    def test_missing_fields_become_empty_not_none(self, processed_dir, log_file):
        """A None in a Manticore document is a 400; every column gets a value."""
        _client, m, _ai = _build_client(processed_dir, log_file)
        doc = m.to_document({"declaration_id": "DEC-1"})
        assert doc["patent_title"] == ""
        assert doc["specification_series"] == 0
        assert None not in doc.values()


# ---------------------------------------------------------------------------
# 2. The /index endpoint -- FR-18, FR-20, NFR-13
# ---------------------------------------------------------------------------

class TestIndexEndpoint:
    def test_empty_processed_zone_is_a_400_naming_the_previous_stage(
        self, processed_dir, log_file
    ):
        client, _m, _ai = _build_client(processed_dir, log_file)
        response = client.post("/index")
        assert response.status_code == 400
        assert "run validation first" in response.json()["detail"]

    def test_each_processed_record_is_replaced_into_the_index(
        self, processed_dir, log_file, mocker
    ):
        client, m, _ai = _build_client(processed_dir, log_file)
        _write(processed_dir, VALID_RECORD)
        _write(processed_dir, {**VALID_RECORD, "declaration_id": "DEC-2026-0002"})
        post = mocker.patch.object(m.requests, "post", return_value=FakeResponse(200))

        body = client.post("/index").json()

        assert body["records_indexed"] == 2
        assert body["records_failed"] == 0
        assert sorted(body["indexed_ids"]) == ["DEC-2026-0001", "DEC-2026-0002"]
        # FR-20: a RAMCHUNK flush follows the writes, so hits are immediately searchable.
        assert any("FLUSH RAMCHUNK" in str(call) for call in post.call_args_list)

    def test_one_rejected_document_does_not_take_the_batch_with_it(
        self, processed_dir, log_file, mocker
    ):
        """NFR-13: a per-document failure is reported, not raised."""
        client, m, _ai = _build_client(processed_dir, log_file)
        _write(processed_dir, VALID_RECORD)
        _write(processed_dir, {**VALID_RECORD, "declaration_id": "DEC-2026-0002"})

        calls = {"n": 0}

        def flaky(url, **kwargs):
            # First call is ensure_index (CREATE TABLE), then one per document.
            calls["n"] += 1
            if calls["n"] == 3:
                return FakeResponse(400, text="rejected by index")
            return FakeResponse(200)

        mocker.patch.object(m.requests, "post", side_effect=flaky)
        body = client.post("/index").json()

        assert body["records_indexed"] == 1
        assert body["records_failed"] == 1
        assert body["failures"][0]["error"] == "rejected by index"

    def test_unreachable_manticore_is_a_503_that_names_the_cause(
        self, processed_dir, log_file, mocker
    ):
        client, m, _ai = _build_client(processed_dir, log_file)
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(
            m.requests, "post", side_effect=m.requests.RequestException("connection refused")
        )
        response = client.post("/index")
        assert response.status_code == 503
        assert "Manticore unavailable" in str(response.json()["detail"])


# ---------------------------------------------------------------------------
# 3. AI Layer 2 -- advisory only (docs/ai_agent_integration.md)
# ---------------------------------------------------------------------------

class _StubAgents:
    def __init__(self, routes: dict[str, dict], healthy: bool = True):
        self.routes = routes
        self.healthy = healthy
        self.calls: list[str] = []

    def get(self, url: str, timeout: float = 0):  # noqa: ARG002
        return FakeResponse(200 if self.healthy else 503)

    def post(self, url: str, json: dict, timeout: float = 0):  # noqa: A002, ARG002
        path = url.split("8004", 1)[-1]
        self.calls.append(path)
        if path not in self.routes:
            return FakeResponse(404)
        return FakeResponse(200, self.routes[path])


class TestSmartTriggerIsAdvisory:
    def test_no_agent_call_when_the_layer_is_not_configured(
        self, processed_dir, log_file, mocker
    ):
        client, m, _ai = _build_client(processed_dir, log_file, ai_url="")
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(m.requests, "post", return_value=FakeResponse(200))
        assert client.post("/index").json()["ai_trigger"] is None

    def test_a_skip_decision_still_indexes_every_record(
        self, processed_dir, log_file, mocker
    ):
        """The decision is a rationale attached to the run, never control over it.

        Honouring `skip` would let a 3B model silently drop a batch a human
        asked to index -- so the record count must be identical either way.
        """
        client, m, ai_module = _build_client(
            processed_dir, log_file, ai_url="http://ai-agents:8004"
        )
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(m.requests, "post", return_value=FakeResponse(200))
        stub = _StubAgents({
            "/devops/smart-triggers": {
                "decision": "skip",
                "rationale": "Diff is trivial.",
                "fallback_used": False,
            }
        })
        with patch.object(ai_module, "requests", stub):
            body = client.post("/index").json()

        assert body["records_indexed"] == 1
        assert body["ai_trigger"]["decision"] == "skip"
        assert body["ai_trigger"]["advisory_only"] is True

    def test_a_full_reindex_decision_does_not_truncate_anything(
        self, processed_dir, log_file, mocker
    ):
        client, m, ai_module = _build_client(
            processed_dir, log_file, ai_url="http://ai-agents:8004"
        )
        _write(processed_dir, VALID_RECORD)
        post = mocker.patch.object(m.requests, "post", return_value=FakeResponse(200))
        stub = _StubAgents({
            "/devops/smart-triggers": {
                "decision": "full_reindex",
                "rationale": "Critical fields changed.",
                "fallback_used": False,
            }
        })
        with patch.object(ai_module, "requests", stub):
            client.post("/index")

        issued = " ".join(str(call) for call in post.call_args_list).upper()
        assert "TRUNCATE" not in issued
        assert "DROP TABLE" not in issued

    def test_the_decision_is_audited(self, processed_dir, log_file, mocker):
        client, m, ai_module = _build_client(
            processed_dir, log_file, ai_url="http://ai-agents:8004"
        )
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(m.requests, "post", return_value=FakeResponse(200))
        stub = _StubAgents({
            "/devops/smart-triggers": {
                "decision": "incremental",
                "rationale": "Small diff.",
                "fallback_used": False,
            }
        })
        with patch.object(ai_module, "requests", stub):
            client.post("/index")

        assert "ai_index_decision" in log_file.read_text(encoding="utf-8")


class TestFailureDiagnosis:
    def test_a_manticore_outage_carries_the_agent_reading_with_it(
        self, processed_dir, log_file, mocker
    ):
        client, m, ai_module = _build_client(
            processed_dir, log_file, ai_url="http://ai-agents:8004"
        )
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(
            m.requests, "post", side_effect=m.requests.RequestException("connection refused")
        )
        stub = _StubAgents({
            "/devops/smart-triggers": {
                "decision": "incremental", "rationale": "x", "fallback_used": False,
            },
            "/devops/failure-analysis": {
                "root_cause_summary": "Manticore is not accepting connections.",
                "suggested_stage_to_rerun": "indexing",
                "actionable_advice": "Check the manticoresearch container.",
                "requires_human_confirmation": True,
                "fallback_used": False,
            },
        })
        with patch.object(ai_module, "requests", stub):
            response = client.post("/index")

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert "Manticore unavailable" in detail["error"]
        assert detail["ai_diagnosis"]["suggested_stage_to_rerun"] == "indexing"
        # Advice never becomes action.
        assert detail["ai_diagnosis"]["requires_human_confirmation"] is True

    def test_the_outage_is_still_a_503_when_the_agent_layer_is_also_down(
        self, processed_dir, log_file, mocker
    ):
        client, m, ai_module = _build_client(
            processed_dir, log_file, ai_url="http://ai-agents:8004"
        )
        _write(processed_dir, VALID_RECORD)
        mocker.patch.object(
            m.requests, "post", side_effect=m.requests.RequestException("connection refused")
        )
        with patch.object(ai_module, "requests", _StubAgents({}, healthy=False)):
            response = client.post("/index")

        assert response.status_code == 503
        assert "Manticore unavailable" in str(response.json()["detail"])
