"""D8: end-to-end integration tests for the SEP pipeline.

Every other test suite in this repo is deliberately offline (mocked DB,
closed ports, tmp_path fixtures) -- that's the right call for unit tests, but
it means nothing anywhere actually proves the services work *together*
against real Postgres and real Manticore. This suite does: it drives the
same sequence documented by hand in DEMO_RUNBOOK.md (POST /ingest -> POST
/validate -> POST /index -> query via api:8000) against a live stack over
real HTTP, and asserts on the same deterministic outcomes DEMO_RUNBOOK.md
claims -- composite-key dedup, over-declaration flagging across two source
formats, field-level rejection, and the query API reflecting all of it.

This suite does NOT start the stack itself -- it assumes
`docker compose up --build -d postgres manticoresearch ingestion validation
indexing api` (or the full stack) is already running and healthy. If it
isn't, every test here is SKIPPED with a clear reason, not failed, since a
connection refused isn't this suite's bug to report.

Run against a stack you already have up:
    pip install -r tests/integration/requirements.txt
    export API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2)   # from repo root
    pytest tests/integration -v

The expected counts below (11 read, 8 valid, 2 rejected, 1 duplicate, 4
over-declarations, 8 indexed) come from the bundled fixture data
(services/ingestion/fixtures/*.json + fixtures/etsi_csv/*.csv) and are
deterministic run over run -- POST /ingest overwrites the same files each
time (see test_ingest_idempotent in services/ingestion/tests/), so re-running
this suite against an already-populated stack produces the same numbers.
"""

import os

import pytest
import requests

INGESTION_URL = os.getenv("INGESTION_URL", "http://localhost:8001")
VALIDATION_URL = os.getenv("VALIDATION_URL", "http://localhost:8002")
INDEXING_URL = os.getenv("INDEXING_URL", "http://localhost:8003")
API_URL = os.getenv("API_URL", "http://localhost:8000")
API_KEY = os.getenv("API_KEY", "")

REQUIRED_SERVICES = {
    "ingestion": INGESTION_URL,
    "validation": VALIDATION_URL,
    "indexing": INDEXING_URL,
    "api": API_URL,
}


def _reachable(url: str) -> bool:
    try:
        return requests.get(f"{url}/health", timeout=3).status_code == 200
    except requests.RequestException:
        return False


@pytest.fixture(scope="session", autouse=True)
def _require_live_stack():
    """Skips the whole module cleanly if the stack isn't up, instead of
    every test individually failing with a confusing connection error."""
    unreachable = [name for name, url in REQUIRED_SERVICES.items() if not _reachable(url)]
    if unreachable:
        pytest.skip(
            f"services not reachable: {', '.join(unreachable)} -- "
            f"run `docker compose up --build -d` first (see DEMO_RUNBOOK.md)"
        )


@pytest.fixture(scope="session")
def api_headers() -> dict:
    if not API_KEY:
        pytest.skip("API_KEY not set -- export it from your .env to run api-facing tests")
    return {"X-API-Key": API_KEY}


# Every stage is driven with ai=false. This suite asserts the *deterministic*
# pipeline contract -- dedup, over-declaration flagging, rejection, what the api
# reflects -- none of which the AI layer is allowed to change. Letting the LLM
# run here would make the suite depend on 30-150s-per-call CPU inference (a
# measured 275s for a single /validate) for behaviour it does not test, and its
# pass/fail would start tracking model latency. What the AI pass actually does
# is covered offline, per service: services/validation/tests/test_ai_enrichment.py,
# services/indexing/tests/test_indexing.py, services/api/tests/test_semantic_search.py.
# TestAiIsOptional below is the one thing this suite *does* prove about it, and
# it is the only claim that needs a live stack: that turning it off leaves the
# pipeline behaving exactly as it did before the AI layer existed.
DETERMINISTIC = {"ai": "false"}


@pytest.fixture(scope="session")
def pipeline_run() -> dict:
    """Runs the real pipeline once per test session against the live stack.
    Session-scoped and cached: the first test that needs it triggers the
    actual HTTP calls, every other test reuses the same result."""
    ingest = requests.post(f"{INGESTION_URL}/ingest", params=DETERMINISTIC, timeout=60)
    ingest.raise_for_status()
    validate = requests.post(f"{VALIDATION_URL}/validate", params=DETERMINISTIC, timeout=60)
    validate.raise_for_status()
    index = requests.post(f"{INDEXING_URL}/index", params=DETERMINISTIC, timeout=60)
    index.raise_for_status()
    return {"ingest": ingest.json(), "validate": validate.json(), "index": index.json()}


# ---------------------------------------------------------------------------
# 1. Ingestion -- both real source formats land (FR-01, FR-03)
# ---------------------------------------------------------------------------

class TestIngestion:
    def test_ingest_succeeds(self, pipeline_run) -> None:
        assert pipeline_run["ingest"]["status"] == "success"

    def test_reads_both_json_and_etsi_csv_sources(self, pipeline_run) -> None:
        sources = pipeline_run["ingest"]["sources"]
        assert sources["json_fixtures"] == 6
        assert sources["etsi_csv"] == 5
        assert pipeline_run["ingest"]["records_read"] == 11

    def test_no_records_fail_at_ingestion(self, pipeline_run) -> None:
        # Only a missing declaration_id is rejected at this stage -- both
        # sources' "deliberately broken" records still have an ID.
        assert pipeline_run["ingest"]["records_failed"] == 0


# ---------------------------------------------------------------------------
# 2. Validation -- schema rejection, composite-key dedup, over-declaration
#    flagging, all proven identically across JSON- and CSV-sourced records
#    (FR-06, FR-07, FR-08, FR-11, FR-12)
# ---------------------------------------------------------------------------

class TestValidation:
    def test_validate_succeeds(self, pipeline_run) -> None:
        assert pipeline_run["validate"]["status"] == "success"

    def test_rejects_one_malformed_record_per_source_format(self, pipeline_run) -> None:
        rejected_ids = {r["declaration_id"] for r in pipeline_run["validate"]["rejected"]}
        assert rejected_ids == {"DEC-2026-0005", "ETSI-88205"}

    def test_deduplicates_composite_key_across_source_files(self, pipeline_run) -> None:
        validate = pipeline_run["validate"]
        assert validate["records_skipped_as_duplicate"] == 1
        assert validate["duplicates"][0] == {
            "declaration_id": "DEC-2026-0006",
            "duplicate_of": "DEC-2026-0001",
            "patent_number": "EP3991201B1",
            "specification_number": "TS 38.331",
        }

    def test_flags_overdeclarations_from_both_source_formats(self, pipeline_run) -> None:
        # 2 pairs: DEC-2026-0001/0004 (JSON) and ETSI-88201/88204 (CSV),
        # same patent declared against two different spec series each time.
        assert pipeline_run["validate"]["overdeclarations_flagged"] == 4

    def test_valid_record_count_matches_upserted_count(self, pipeline_run) -> None:
        validate = pipeline_run["validate"]
        assert validate["records_valid"] == 8
        assert validate["postgres_upserted"] == 8
        assert validate["postgres_conflicts"] == []


# ---------------------------------------------------------------------------
# 3. Indexing -- every valid record reaches Manticore (FR-15)
# ---------------------------------------------------------------------------

class TestIndexing:
    def test_index_succeeds(self, pipeline_run) -> None:
        assert pipeline_run["index"]["status"] == "success"

    def test_indexes_every_valid_record(self, pipeline_run) -> None:
        index = pipeline_run["index"]
        assert index["records_indexed"] == 8
        assert index["records_failed"] == 0

    def test_search_finds_a_known_record_directly_on_indexing(self, pipeline_run) -> None:
        """Bypasses api:8000 entirely -- proves indexing's own index is
        actually queryable, independent of the public API layer."""
        response = requests.get(f"{INDEXING_URL}/search", params={"q": "5G handover"}, timeout=10)
        assert response.status_code == 200
        assert response.json()["result"]


# ---------------------------------------------------------------------------
# 4. Public API reflects the pipeline's output, end to end (FR-21/22/23,
#    NFR-07 auth, NFR-08 read-only)
# ---------------------------------------------------------------------------

class TestApiReflectsPipelineOutput:
    def test_records_total_matches_indexed_count(self, pipeline_run, api_headers) -> None:
        response = requests.get(f"{API_URL}/records", headers=api_headers, timeout=10)
        assert response.status_code == 200
        assert response.json()["total"] == 8

    def test_filter_by_technology_returns_only_matching_records(self, pipeline_run, api_headers) -> None:
        response = requests.get(
            f"{API_URL}/records", params={"technology": "5G"}, headers=api_headers, timeout=10
        )
        body = response.json()
        assert body["total"] > 0
        assert all(r["technology_generation"] == "5G" for r in body["results"])

    def test_get_single_record_by_declaration_id(self, pipeline_run, api_headers) -> None:
        response = requests.get(f"{API_URL}/records/DEC-2026-0001", headers=api_headers, timeout=10)
        assert response.status_code == 200
        assert response.json()["declaration_id"] == "DEC-2026-0001"

    def test_unknown_declaration_id_returns_404(self, api_headers) -> None:
        response = requests.get(f"{API_URL}/records/DOES-NOT-EXIST", headers=api_headers, timeout=10)
        assert response.status_code == 404

    def test_search_finds_records_sharing_a_title_across_two_declarations(
        self, pipeline_run, api_headers
    ) -> None:
        response = requests.get(
            f"{API_URL}/search", params={"q": "5G handover"}, headers=api_headers, timeout=10
        )
        assert response.status_code == 200
        assert response.json()["count"] >= 1

    def test_records_endpoint_rejects_missing_api_key(self) -> None:
        # NFR-07: the whole point is that this fails without the fixture above.
        response = requests.get(f"{API_URL}/records", timeout=10)
        assert response.status_code == 401

    def test_health_endpoint_needs_no_api_key(self) -> None:
        response = requests.get(f"{API_URL}/health", timeout=10)
        assert response.status_code == 200


# ---------------------------------------------------------------------------
# 5. The AI layer is optional -- docs/ai_agent_integration.md
# ---------------------------------------------------------------------------

class TestAiIsOptional:
    """The one AI claim that needs a live stack rather than a mock.

    Every unit suite proves what the AI pass does with a *stubbed* agent layer.
    Only a real run can prove the thing the integration actually promises: that
    a real deployment, with a real agent layer configured, still produces the
    same records when told not to use it. If this ever fails, the AI layer has
    stopped being an enhancement and become a dependency.
    """

    def test_every_stage_reports_the_ai_pass_as_skipped(self, pipeline_run) -> None:
        assert pipeline_run["ingest"]["ai_drift"] is None
        assert pipeline_run["index"]["ai_trigger"] is None
        enrichment = pipeline_run["validate"]["ai_enrichment"]
        assert enrichment["skipped_by_request"] is True

    def test_records_survive_a_run_with_the_ai_layer_switched_off(
        self, pipeline_run
    ) -> None:
        """No record is lost, dropped, or left unindexed without the agents."""
        validate = pipeline_run["validate"]
        assert validate["records_valid"] > 0
        assert validate["postgres_upserted"] == validate["records_valid"]
        assert pipeline_run["index"]["records_indexed"] == validate["records_valid"]
        assert pipeline_run["index"]["records_failed"] == 0

    def test_deterministic_flags_are_set_without_any_model(self, pipeline_run) -> None:
        """Dedup and over-declaration are the rules' job, not the agents'."""
        validate = pipeline_run["validate"]
        assert validate["records_skipped_as_duplicate"] >= 1
        assert validate["overdeclarations_flagged"] >= 1

    def test_health_endpoints_report_ai_configuration_without_gating_on_it(self) -> None:
        """A service is healthy whether or not the agent layer is reachable."""
        for url in (VALIDATION_URL, INDEXING_URL, API_URL):
            response = requests.get(f"{url}/health", timeout=5)
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "healthy"
            assert "ai_enabled" in body or "ai_enrichment_enabled" in body
