"""SEP Pipeline - AI Agent Layer (FastAPI + LangChain + Ollama).

Nine agents in three layers, each one a LangChain chain over a local Ollama
model. Every endpoint has the identical shape and the identical contract:

    validate input (Pydantic, 400 on bad input)
      -> race the LangChain chain against a timeout
        -> on success  : model output,  fallback_used=false
        -> on any error: deterministic fallback, fallback_used=true, HTTP 200

A stuck or missing LLM must never look like a broken service, so the only 4xx an
agent returns is for input this service refused to accept.
"""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from agents.devops.data_drift import run_data_drift_agent
from agents.devops.failure_analysis import run_failure_analysis_agent
from agents.devops.smart_triggers import run_smart_triggers_agent
from agents.enrichment.classification import run_classification_agent
from agents.enrichment.deduplication import run_deduplication_agent
from agents.enrichment.metadata_tagging import run_metadata_tagging_agent
from agents.enrichment.over_declaration import run_over_declaration_agent
from agents.search.semantic_search import run_semantic_search_agent
from agents.search.smart_ranking import run_smart_ranking_agent
from agents.shared.llm import (
    EMBEDDING_MODEL,
    GENERATION_MODEL,
    fallback_timeout_ms,
    ollama_base_url,
    ollama_host,
)

PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")


async def run_ollama_smoke_test() -> None:
    """Fail fast at boot if the models this service needs were never pulled.

    Redundant with compose's ollama-init on purpose: a container that started
    against an empty model store would serve nothing but fallbacks and look
    perfectly healthy while doing it.
    """
    if os.getenv("SKIP_SMOKE_TEST") == "true":
        return

    tags_url = f"{ollama_base_url()}/api/tags"
    print(f"[SEP AI Agents Smoke Test] Verifying Ollama at {tags_url}...", flush=True)

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(tags_url)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[FATAL STARTUP ERROR] Failed to connect to Ollama at {tags_url}.", flush=True)
        print(
            f"Root Cause: Network unreachable or Ollama is down. Details: {exc}\n",
            flush=True,
        )
        sys.exit(1)

    if response.status_code >= 400:
        print(
            f"\n[FATAL STARTUP ERROR] Ollama responded with HTTP "
            f"{response.status_code} at {tags_url}.\n",
            flush=True,
        )
        sys.exit(1)

    available = [model.get("name", "") for model in response.json().get("models", [])]
    print(f"[SEP AI Agents Smoke Test] Ollama OK. Available models: {available}", flush=True)

    missing = [
        required
        for required in (GENERATION_MODEL, EMBEDDING_MODEL)
        if not any(required.split(":")[0].lower() in name.lower() for name in available)
    ]
    if missing:
        print(
            f"\n[FATAL STARTUP ERROR] Required Ollama models missing: {', '.join(missing)}",
            flush=True,
        )
        print(f"Available models in storage: {', '.join(available) or 'NONE'}", flush=True)
        print(
            "Fix: docker compose exec ollama ollama pull <model_name>\n",
            flush=True,
        )
        sys.exit(1)

    print("[SEP AI Agents Smoke Test] SUCCESS: all required models present.", flush=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await run_ollama_smoke_test()
    yield


app = FastAPI(title="SEP AI Agent Layer", version=PIPELINE_VERSION, lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "sep-ai-agents",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/config")
def config() -> dict:
    """What the agents are actually wired to.

    Lets a demo prove a response came from real inference rather than a
    fallback, without reading container logs.
    """
    return {
        "ollama_host": ollama_host(),
        "ollama_base_url": ollama_base_url(),
        "generation_model": GENERATION_MODEL,
        "embedding_model": EMBEDDING_MODEL,
        "fallback_timeout_ms": fallback_timeout_ms(),
        "framework": "langchain",
    }


async def dispatch(
    request: Request, agent: Callable[[Any], Awaitable[BaseModel]]
) -> JSONResponse:
    """Shared route body: bad input is a 400, everything else degrades to 200."""
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001 - malformed body, not an agent failure
        return JSONResponse({"error": f"invalid JSON body: {exc}", "fallback_used": True}, 400)

    try:
        result = await agent(payload)
    except ValidationError as exc:
        return JSONResponse({"error": exc.errors(include_url=False), "fallback_used": True}, 400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc), "fallback_used": True}, 400)

    return JSONResponse(result.model_dump(mode="json"))


# ==========================================
# LAYER 1: AI_Enrichment
# ==========================================
@app.post("/enrichment/deduplication")
async def enrichment_deduplication(request: Request) -> JSONResponse:
    return await dispatch(request, run_deduplication_agent)


@app.post("/enrichment/metadata-tagging")
async def enrichment_metadata_tagging(request: Request) -> JSONResponse:
    return await dispatch(request, run_metadata_tagging_agent)


@app.post("/enrichment/over-declaration")
async def enrichment_over_declaration(request: Request) -> JSONResponse:
    return await dispatch(request, run_over_declaration_agent)


@app.post("/enrichment/classification")
async def enrichment_classification(request: Request) -> JSONResponse:
    return await dispatch(request, run_classification_agent)


# ==========================================
# LAYER 2: AI_DevOps
# ==========================================
@app.post("/devops/smart-triggers")
async def devops_smart_triggers(request: Request) -> JSONResponse:
    return await dispatch(request, run_smart_triggers_agent)


@app.post("/devops/failure-analysis")
async def devops_failure_analysis(request: Request) -> JSONResponse:
    return await dispatch(request, run_failure_analysis_agent)


@app.post("/devops/data-drift")
async def devops_data_drift(request: Request) -> JSONResponse:
    return await dispatch(request, run_data_drift_agent)


# ==========================================
# LAYER 3: AI_Search
# ==========================================
@app.post("/search/semantic-search")
async def search_semantic_search(request: Request) -> JSONResponse:
    return await dispatch(request, run_semantic_search_agent)


@app.post("/search/smart-ranking")
async def search_smart_ranking(request: Request) -> JSONResponse:
    return await dispatch(request, run_smart_ranking_agent)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8004"))
    print(f"[SEP AI Agents] Starting FastAPI agent layer on port {port}...", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=port)
