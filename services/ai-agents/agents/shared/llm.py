"""Shared LangChain wiring for every SEP agent.

One place owns the model clients, the timeout race, the deterministic fallback
contract, and the fallback audit log. Every agent in this service is a LangChain
Runnable built here -- a `ChatPromptTemplate | ChatOllama.with_structured_output(...)`
chain for the generation agents, `OllamaEmbeddings` for the vector agents -- so
model selection, host resolution, and degradation behaviour can never drift
between agents.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from langchain_ollama import ChatOllama, OllamaEmbeddings

T = TypeVar("T")

# Model selection by role. Overridable so a demo box can trade quality for
# latency without a rebuild; qwen2.5:3b is the CPU-friendly default.
GENERATION_MODEL = os.getenv("OLLAMA_GENERATION_MODEL", "qwen2.5:3b")
EMBEDDING_MODEL = os.getenv("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")

DEFAULT_TIMEOUT_MS = 8000


def ollama_host() -> str:
    """Raw OLLAMA_HOST as configured, including any historical /api suffix."""
    return os.getenv("OLLAMA_HOST", "http://localhost:11434/api")


def ollama_base_url() -> str:
    """Base URL in the form the ollama Python client expects.

    OLLAMA_HOST has carried an `/api` suffix since the TypeScript era, because
    ollama-ai-provider appended paths to it verbatim. The `ollama` Python client
    underneath langchain-ollama appends `/api/...` itself, so the suffix has to
    come off here or every request lands on `/api/api/chat` (404). Stripping it
    at read time keeps every existing .env and compose file valid unchanged.
    """
    host = ollama_host().rstrip("/")
    if host.endswith("/api"):
        host = host[: -len("/api")]
    return host or "http://localhost:11434"


def fallback_timeout_ms(agent_timeout_ms: int | None = None) -> int:
    """Effective per-call budget. An explicit env value wins over the agent's own."""
    env_value = os.getenv("FALLBACK_TIMEOUT_MS")
    if env_value:
        try:
            parsed = int(float(env_value))
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return agent_timeout_ms or DEFAULT_TIMEOUT_MS


def generation_model(timeout_ms: int | None = None) -> ChatOllama:
    """Chat model for the structured-output agents.

    Built per call rather than cached at import so OLLAMA_HOST and
    FALLBACK_TIMEOUT_MS are re-read every time -- the offline demo mode and the
    fallback test suite both repoint the host mid-process. The model *names*
    are import-time constants: those are deployment config, and nothing needs
    to swap models under a running process.

    temperature=0 because every one of these agents is an extraction or
    classification task with a single defensible answer, not a creative one.
    """
    return ChatOllama(
        model=GENERATION_MODEL,
        base_url=ollama_base_url(),
        temperature=0,
        # Never let the HTTP client outlive the agent's own timeout race.
        client_kwargs={"timeout": fallback_timeout_ms(timeout_ms) / 1000},
        validate_model_on_init=False,
    )


def embedding_model(timeout_ms: int | None = None) -> OllamaEmbeddings:
    return OllamaEmbeddings(
        model=EMBEDDING_MODEL,
        base_url=ollama_base_url(),
        client_kwargs={"timeout": fallback_timeout_ms(timeout_ms) / 1000},
        validate_model_on_init=False,
    )


SYSTEM_PROMPT = (
    "You are a Standard Essential Patent (SEP) data analyst. Answer only from the "
    "record text you are given, never from assumption, and always emit output that "
    "conforms exactly to the requested schema."
)


def structured_chain(
    prompt: ChatPromptTemplate,
    schema: type,
    timeout_ms: int | None = None,
) -> Runnable:
    """Compose a prompt template with a schema-constrained model into one chain.

    `method="json_schema"` is the LangChain equivalent of the TypeScript layer's
    `structuredOutputs: true`: Ollama compiles the JSON schema to a GBNF grammar
    and constrains decoding to it. Without it the model is merely *asked* for
    JSON and then validated, which a 3B model fails often enough to make the
    fallback path the common case rather than the exceptional one.

    Record text always arrives as prompt *variables*, never spliced into the
    template string -- a patent abstract containing braces would otherwise be
    re-parsed as a template placeholder and raise before the model is reached.
    """
    return prompt | generation_model(timeout_ms).with_structured_output(
        schema, method="json_schema"
    )


def human_prompt(template: str) -> ChatPromptTemplate:
    """Standard system + human prompt pair used by every generation agent."""
    return ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", template)]
    )


def normalize_unit_interval(raw: float | None) -> float:
    """Coerce a model-supplied 0..1 score into the 0..1 contract.

    Small models routinely answer on a 0-10 or 0-100 scale no matter what the
    prompt says, and Ollama's JSON-schema-to-GBNF compiler drops numeric bounds
    when it builds the grammar -- so a `ge=0, le=1` field constraint is not
    enforced during decoding, it only fires at parse time and throws away an
    otherwise correct answer (observed live: confidence=95 meaning 95%).
    Rescale here instead, then clamp, so the bound is enforced where it can
    actually be honoured rather than where it can only reject.
    """
    if raw is None:
        return 0.0
    value = float(raw)
    if not math.isfinite(value):
        return 0.0
    if 1 < value <= 10:
        value = value / 10
    elif 10 < value <= 100:
        value = value / 100
    return min(1.0, max(0.0, round(value, 3)))


def log_audit_fallback(agent_name: str, reason: str, payload: Any) -> None:
    """Append one fallback event as JSON lines. Never raises."""
    log_path = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/ai_agents_audit.log"))
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": "WARN",
            "event": "AI_FALLBACK",
            "agent": agent_name,
            "reason": reason,
            "payload": _jsonable(payload),
        }
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"[AuditLog Error] Failed to write to {log_path}: {exc}", flush=True)


def _jsonable(value: Any) -> Any:
    """Best-effort JSON projection of an agent input (Pydantic model or plain)."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


async def execute_with_fallback(
    agent_name: str,
    fn: Callable[[], Awaitable[T]],
    fallback_value: T,
    timeout_ms: int | None = None,
    input_payload: Any = None,
) -> T:
    """Race one agent call against its timeout; degrade instead of failing.

    A stuck or missing LLM must never look like a broken service, so every
    failure mode -- timeout, connection refused, malformed model output that
    fails schema validation -- collapses to the same outcome: the agent's
    deterministic fallback, audited, returned with HTTP 200.
    """
    effective_timeout = fallback_timeout_ms(timeout_ms)
    try:
        return await asyncio.wait_for(fn(), timeout=effective_timeout / 1000)
    except asyncio.TimeoutError:
        reason = f"Agent [{agent_name}] timed out after {effective_timeout}ms"
        print(f"[{agent_name}] Fallback triggered: {reason}", flush=True)
        log_audit_fallback(agent_name, reason, input_payload)
        return fallback_value
    except Exception as exc:  # noqa: BLE001 - degradation is the whole point
        reason = str(exc) or exc.__class__.__name__
        print(f"[{agent_name}] Fallback triggered: {reason}", flush=True)
        log_audit_fallback(agent_name, reason, input_payload)
        return fallback_value
