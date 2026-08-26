"""AI_DevOps: plain-language root-cause reading of a failed pipeline stage."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from ..shared.llm import execute_with_fallback, human_prompt, structured_chain

AGENT_NAME = "FailureAnalysisAgent"
TIMEOUT_MS = 15000


class FailureAnalysisInput(BaseModel):
    run_id: str
    failed_stage: str
    error_logs: str


class FailureAnalysisResult(BaseModel):
    root_cause_summary: str
    suggested_stage_to_rerun: Literal[
        "ingestion", "validation", "enrichment", "indexing", "none"
    ]
    actionable_advice: str


class FailureAnalysisOutput(FailureAnalysisResult):
    # Pinned true on every path, model output included: this agent recommends a
    # re-run, it never authorises one.
    requires_human_confirmation: bool = True
    fallback_used: bool = False


PROMPT = human_prompt(
    "Analyze these CI/CD container error logs for pipeline run {run_id} at stage "
    "{failed_stage}:\n\n{error_logs}\n\nSummarize the root cause in plain language, "
    "suggest which pipeline stage to re-run, and provide actionable remediation "
    "advice. Do not let it auto-retry anything -- recommendation only."
)


async def run_failure_analysis_agent(
    payload: dict | FailureAnalysisInput,
) -> FailureAnalysisOutput:
    agent_input = FailureAnalysisInput.model_validate(payload)
    fallback = FailureAnalysisOutput(
        root_cause_summary="Automated AI log analysis failed or timed out.",
        suggested_stage_to_rerun="none",
        actionable_advice="Please inspect CI/CD or container logs manually in ELK/Grafana.",
        requires_human_confirmation=True,
        fallback_used=True,
    )

    async def call() -> FailureAnalysisOutput:
        result: FailureAnalysisResult = await structured_chain(
            PROMPT, FailureAnalysisResult, TIMEOUT_MS
        ).ainvoke(
            {
                "run_id": agent_input.run_id,
                "failed_stage": agent_input.failed_stage,
                "error_logs": agent_input.error_logs,
            }
        )
        return FailureAnalysisOutput(
            **result.model_dump(), requires_human_confirmation=True, fallback_used=False
        )

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
