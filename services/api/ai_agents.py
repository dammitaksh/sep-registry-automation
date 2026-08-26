"""Best-effort client for the AI agent layer (services/ai-agents, port 8004).

Deliberately duplicated verbatim into each Python service rather than shared:
every service builds from its own Docker context with its own requirements.txt,
which is also why audit() and record_run() are duplicated across the services.
Keep the four copies identical -- change one, change all.

The contract this file exists to enforce: **the AI layer can never fail a
pipeline stage.** Every call here is wrapped, timed out, audited, and returns
None on any problem. A caller that gets None carries on exactly as it did
before the AI layer existed. That is the same posture as ingestion's optional S3
archival (FR-03) -- an additional signal, never a dependency.
"""

from __future__ import annotations

import os

import requests

AI_AGENTS_URL = os.getenv("AI_AGENTS_URL", "").rstrip("/")
# Per-call ceiling. Generous because CPU inference of a 3B model is measured in
# tens of seconds, but bounded because a stage must still finish if Ollama hangs.
AI_TIMEOUT_SECONDS = float(os.getenv("AI_AGENTS_TIMEOUT_SECONDS", "180"))
AI_PROBE_TIMEOUT_SECONDS = float(os.getenv("AI_AGENTS_PROBE_TIMEOUT_SECONDS", "3"))


def _truthy(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# Deployment config, read once at import like AI_AGENTS_URL above -- both are
# set in docker-compose.yml and neither is meant to change under a running
# process. Per-request opt-out is a query parameter, not an env var.
AI_AGENTS_ENABLED = _truthy(os.getenv("AI_AGENTS_ENABLED"), True)


def ai_enabled() -> bool:
    """AI calls run only when a URL is configured and the flag allows it."""
    return bool(AI_AGENTS_URL) and AI_AGENTS_ENABLED


def agents_reachable() -> bool:
    """One cheap liveness probe per stage run.

    Without this, a stage running while the ai-agents container is down would
    make one doomed HTTP call per record. Probe once, then skip the whole
    enrichment pass -- that is what keeps CI (which starts the pipeline without
    ollama or ai-agents) fast and quiet.
    """
    if not ai_enabled():
        return False
    try:
        response = requests.get(f"{AI_AGENTS_URL}/health", timeout=AI_PROBE_TIMEOUT_SECONDS)
        return response.status_code == 200
    except requests.RequestException:
        return False


def call_agent(path: str, payload: dict, timeout: float | None = None) -> dict | None:
    """POST one agent call. Returns the parsed body, or None if anything went wrong.

    None means "no AI signal available for this record" -- never an error to
    propagate. The agent service itself already degrades internally (a dead
    model still answers 200 with fallback_used=true), so a None here means the
    service was unreachable, refused the input, or exceeded this timeout.
    """
    if not ai_enabled():
        return None
    try:
        response = requests.post(
            f"{AI_AGENTS_URL}{path}",
            json=payload,
            timeout=timeout or AI_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            return None
        return response.json()
    except (requests.RequestException, ValueError):
        return None
