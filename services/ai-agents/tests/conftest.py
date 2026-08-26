"""Every test in this package runs offline, against a deliberately dead Ollama.

That is the point: this suite proves the degradation contract (fallback shape,
fallback_used flag, HTTP status, audit trail), never model quality. A test that
needed a live model would be an integration test, not this.
"""

import os

import pytest

# Keep agent audit writes out of /app/data/logs (and off the developer's disk
# in any shared location) -- redirected per-session to a temp file.
_UNREACHABLE_OLLAMA = "http://127.0.0.1:1/api"


@pytest.fixture(autouse=True)
def offline_ollama(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", _UNREACHABLE_OLLAMA)
    # 500ms so the suite finishes in seconds rather than minutes.
    monkeypatch.setenv("FALLBACK_TIMEOUT_MS", "500")
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "ai_agents_audit.log"))
    monkeypatch.setenv("SKIP_SMOKE_TEST", "true")
    yield tmp_path / "ai_agents_audit.log"
