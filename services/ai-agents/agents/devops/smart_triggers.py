"""AI_DevOps: decide whether a batch warrants a full reindex, incremental, or skip."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from ..shared.llm import execute_with_fallback, human_prompt, structured_chain

AGENT_NAME = "SmartTriggersAgent"
TIMEOUT_MS = 10000


class SmartTriggersInput(BaseModel):
    batch_id: str
    records_modified_count: int
    fields_changed: list[str]
    total_index_size: int


class SmartTriggersResult(BaseModel):
    decision: Literal["full_reindex", "incremental", "skip"]
    rationale: str


class SmartTriggersOutput(SmartTriggersResult):
    fallback_used: bool = False


PROMPT = human_prompt(
    "Decide whether batch {batch_id} warrants a full_reindex, incremental update, "
    "or skip.\nRecords modified: {records_modified_count}\nFields changed: "
    "{fields_changed}\nTotal index size: {total_index_size}\n\nExplain your "
    "rationale based on diff size and field criticality."
)


async def run_smart_triggers_agent(payload: dict | SmartTriggersInput) -> SmartTriggersOutput:
    agent_input = SmartTriggersInput.model_validate(payload)
    fallback = SmartTriggersOutput(
        decision="incremental",
        rationale=(
            "AI trigger service unavailable or timed out; "
            "defaulting to safe incremental update."
        ),
        fallback_used=True,
    )

    async def call() -> SmartTriggersOutput:
        result: SmartTriggersResult = await structured_chain(
            PROMPT, SmartTriggersResult, TIMEOUT_MS
        ).ainvoke(
            {
                "batch_id": agent_input.batch_id,
                "records_modified_count": agent_input.records_modified_count,
                "fields_changed": ", ".join(agent_input.fields_changed),
                "total_index_size": agent_input.total_index_size,
            }
        )
        return SmartTriggersOutput(**result.model_dump(), fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
