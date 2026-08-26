"""AI_DevOps: compare a batch's statistical profile against the rolling baseline."""

from __future__ import annotations

from pydantic import BaseModel

from ..shared.llm import execute_with_fallback, human_prompt, structured_chain

AGENT_NAME = "DataDriftAgent"
TIMEOUT_MS = 15000


class CurrentStats(BaseModel):
    record_volume: int
    null_rate_percentage: float
    declarant_distribution_hash: str


class BaselineStats(BaseModel):
    mean_volume: float
    std_dev_volume: float
    mean_null_rate: float


class DataDriftInput(BaseModel):
    batch_id: str
    current_stats: CurrentStats
    baseline_stats: BaselineStats
    threshold_z_score: float = 2.0


class DataDriftResult(BaseModel):
    drift_detected: bool
    drift_score: float
    flagged_metrics: list[str]
    analysis_summary: str


class DataDriftOutput(DataDriftResult):
    fallback_used: bool = False


PROMPT = human_prompt(
    "Compare batch {batch_id} statistical profile against the rolling baseline.\n"
    "Current: volume={record_volume}, null_rate={null_rate_percentage}%\n"
    "Baseline: mean_volume={mean_volume}, std_dev={std_dev_volume}, "
    "mean_null_rate={mean_null_rate}%\nThreshold z-score: {threshold_z_score}\n\n"
    "Determine if significant data drift occurred and explain flagged metrics."
)


async def run_data_drift_agent(payload: dict | DataDriftInput) -> DataDriftOutput:
    agent_input = DataDriftInput.model_validate(payload)
    fallback = DataDriftOutput(
        drift_detected=False,
        drift_score=0,
        flagged_metrics=[],
        analysis_summary="Drift analysis skipped due to AI service timeout or error.",
        fallback_used=True,
    )

    async def call() -> DataDriftOutput:
        result: DataDriftResult = await structured_chain(
            PROMPT, DataDriftResult, TIMEOUT_MS
        ).ainvoke(
            {
                "batch_id": agent_input.batch_id,
                "record_volume": agent_input.current_stats.record_volume,
                "null_rate_percentage": agent_input.current_stats.null_rate_percentage,
                "mean_volume": agent_input.baseline_stats.mean_volume,
                "std_dev_volume": agent_input.baseline_stats.std_dev_volume,
                "mean_null_rate": agent_input.baseline_stats.mean_null_rate,
                "threshold_z_score": agent_input.threshold_z_score,
            }
        )
        return DataDriftOutput(**result.model_dump(), fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
