"""Unit tests for the dashboard route and the /stats aggregate endpoint.

Fully offline, and reuses the fakes and the env-patching client builder from
test_api.py rather than growing a second copy of them.

What these tests are for:

  * The auth boundary. GET /ui must be reachable WITHOUT a key (it returns only
    markup -- a browser has to be able to load the page before the operator can
    type a key into it), while GET /stats must be gated exactly like every other
    data route. That asymmetry is deliberate and is the thing most likely to be
    "tidied up" into a security hole by a later change, so it is pinned here.

  * Wiring and degradation. That /stats assembles its sections, and that an
    unreachable Manticore degrades to documents=None instead of 500ing.

What they are NOT for: the correctness of the aggregate SQL. That needs a real
PostgreSQL with real rows and is covered by driving the live stack -- the fake
cursor here returns the same canned rows to every query by construction, so
asserting on the numbers would only be asserting on the fake.
"""

from .test_api import FakeConnection, FakeResponse, TEST_API_KEY, _build_client

# One row that can stand in for every query /stats issues: the totals row reads
# its own keys, the breakdowns read key/count, recent_runs reads run_id/stage.
CANNED_ROW = {
    "records": 8,
    "overdeclarations": 4,
    "companies": 6,
    "specifications": 7,
    "ai_enriched": 0,
    "last_updated": "2026-08-30T17:43:31",
    "total": 239,
    "key": "5G",
    "count": 4,
    "run_id": "ingest-abc123",
    "stage": "ingestion",
    "status": "success",
    "records_input": 11,
    "records_output": 11,
    "records_failed": 0,
    "started_at": "2026-08-30T17:43:00",
    "completed_at": "2026-08-30T17:43:31",
    "error_message": None,
}


# ---------------------------------------------------------------------------
# GET /ui -- the dashboard shell
# ---------------------------------------------------------------------------

class TestDashboardRoute:
    def test_ui_is_reachable_without_an_api_key(self) -> None:
        """The shell is markup, not data. Gating it would mean no browser could
        ever load the page to ask for a key in the first place."""
        client, _ = _build_client(attach_auth_header=False)
        response = client.get("/ui")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")

    def test_ui_trailing_slash_also_works(self) -> None:
        client, _ = _build_client(attach_auth_header=False)
        assert client.get("/ui/").status_code == 200

    def test_ui_is_reachable_even_when_api_key_is_unconfigured(self) -> None:
        """Data routes fail closed with 503 when API_KEY is unset. The shell
        must not -- otherwise a misconfigured deployment gives the operator a
        blank page with no way to see why."""
        client, _ = _build_client(api_key=None, attach_auth_header=False)
        assert client.get("/ui").status_code == 200

    def test_ui_ships_no_external_dependencies(self) -> None:
        """The stack is offline-capable; a dashboard that needs a CDN to render
        would quietly break that promise."""
        body = _build_client(attach_auth_header=False)[0].get("/ui").text
        for marker in ("src=\"http", "src='http", "href=\"http", "href='http"):
            assert marker not in body, f"dashboard pulls an external asset: {marker}"

    def test_ui_never_puts_the_key_in_a_url(self) -> None:
        """The key must travel as a header. A key in a query string leaks into
        server logs, browser history, and Referer headers."""
        body = _build_client(attach_auth_header=False)[0].get("/ui").text
        assert "X-API-Key" in body
        assert "api_key=" not in body and "apiKey=" not in body


# ---------------------------------------------------------------------------
# GET /stats -- NFR-07 applies here exactly as to every other data route
# ---------------------------------------------------------------------------

class TestStatsAuth:
    def test_stats_without_key_returns_401(self) -> None:
        client, _ = _build_client(attach_auth_header=False)
        assert client.get("/stats").status_code == 401

    def test_stats_with_wrong_key_returns_401(self) -> None:
        client, _ = _build_client(attach_auth_header=False)
        assert client.get("/stats", headers={"X-API-Key": "nope"}).status_code == 401

    def test_stats_returns_503_when_api_key_unconfigured(self) -> None:
        """Fails closed, not open -- same rule as /records."""
        client, _ = _build_client(api_key=None, attach_auth_header=False)
        response = client.get("/stats", headers={"X-API-Key": "anything"})
        assert response.status_code == 503

    def test_stats_rejects_an_out_of_range_top(self) -> None:
        client, _ = _build_client()
        assert client.get("/stats", params={"top": 9999}).status_code == 422
        assert client.get("/stats", params={"top": 0}).status_code == 422


class TestStatsPayload:
    def _client(self, mocker, manticore_ok: bool = True):
        client, module = _build_client(database_url="postgresql://x/y")
        mocker.patch.object(module.psycopg, "connect", return_value=FakeConnection([CANNED_ROW]))
        if manticore_ok:
            mocker.patch.object(
                module.requests, "post",
                return_value=FakeResponse(200, {"data": [{"total": 8}]}),
            )
        else:
            mocker.patch.object(
                module.requests, "post",
                side_effect=module.requests.RequestException("connection refused"),
            )
        return client

    def test_every_section_the_dashboard_reads_is_present(self, mocker) -> None:
        body = self._client(mocker).get("/stats").json()
        for section in (
            "totals", "by_generation", "by_licensing", "by_status", "by_company",
            "by_standard", "recent_runs", "audit_entries", "index", "ai",
            "pipeline_version", "generated_at",
        ):
            assert section in body, f"/stats is missing {section}"

    def test_index_document_count_is_reported(self, mocker) -> None:
        body = self._client(mocker).get("/stats").json()
        assert body["index"]["documents"] == 8
        assert body["index"]["name"] == "sep_records"

    def test_unreachable_manticore_degrades_instead_of_failing(self, mocker) -> None:
        """A dead search index must not take the whole dashboard down -- the
        registry figures come from Postgres and are still worth showing. Same
        posture as /health reporting backend state inside a 200 payload."""
        response = self._client(mocker, manticore_ok=False).get("/stats")
        assert response.status_code == 200
        assert response.json()["index"]["documents"] is None

    def test_ai_layer_state_is_reported_not_gated_on(self, mocker) -> None:
        """The dashboard shows the agent layer as live or dormant. It must be a
        reported field, never a reason for /stats to fail."""
        body = self._client(mocker).get("/stats").json()
        assert set(body["ai"]) == {"enabled", "reachable", "url"}

    def test_unreachable_database_returns_503_not_500(self, mocker) -> None:
        client, _ = _build_client(database_url="postgresql://user:pw@127.0.0.1:1/db")
        assert client.get("/stats").status_code == 503


# ---------------------------------------------------------------------------
# NFR-08 -- adding a dashboard must not have added a write path
# ---------------------------------------------------------------------------

class TestStillReadOnly:
    def test_no_route_accepts_a_mutating_method(self) -> None:
        _, module = _build_client()
        mutating = {"POST", "PUT", "PATCH", "DELETE"}
        offenders = [
            (route.path, sorted(set(route.methods) & mutating))
            for route in module.app.routes
            if getattr(route, "methods", None) and set(route.methods) & mutating
        ]
        assert not offenders, f"api gained a write route: {offenders}"
