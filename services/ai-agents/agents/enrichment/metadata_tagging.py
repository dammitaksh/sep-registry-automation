"""AI_Enrichment: pull standard/release/technology metadata out of free text."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..shared.llm import (
    execute_with_fallback,
    human_prompt,
    normalize_unit_interval,
    structured_chain,
)

AGENT_NAME = "MetadataTaggingAgent"
TIMEOUT_MS = 15000


class MetadataTaggingInput(BaseModel):
    declaration_id: str
    raw_text: str


class MetadataTaggingResult(BaseModel):
    """Model-facing schema: `confidence` deliberately carries no ge/le bound.

    Ollama drops numeric bounds when compiling the schema to a GBNF grammar, so
    declaring them here does not constrain decoding -- it only rejects at parse
    time. Observed live, the model answers `confidence: 95` (percent) often
    enough that bounding this field turned good answers into fallbacks. The
    contract is enforced by normalize_unit_interval() below instead.
    """

    standard_project: str
    release_version: str | None = None
    technology_area: str
    patent_family_id: str | None = None
    confidence: float


class MetadataTaggingOutput(MetadataTaggingResult):
    confidence: float = Field(ge=0, le=1)
    fallback_used: bool = False


PROMPT = human_prompt(
    "Extract standard project (e.g. 3GPP, DECT), release version, technology area, "
    "and patent family ID from this patent declaration text:\n\n{raw_text}"
)


async def run_metadata_tagging_agent(
    payload: dict | MetadataTaggingInput,
) -> MetadataTaggingOutput:
    agent_input = MetadataTaggingInput.model_validate(payload)
    fallback = MetadataTaggingOutput(
        standard_project="Unknown",
        technology_area="Unclassified",
        confidence=0,
        fallback_used=True,
    )

    async def call() -> MetadataTaggingOutput:
        result: MetadataTaggingResult = await structured_chain(
            PROMPT, MetadataTaggingResult, TIMEOUT_MS
        ).ainvoke({"raw_text": agent_input.raw_text})
        tagged = result.model_dump()
        tagged["confidence"] = normalize_unit_interval(tagged["confidence"])
        return MetadataTaggingOutput(**tagged, fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
