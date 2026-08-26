"""AI_Enrichment: essentiality / over-declaration assessment from claim language."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..shared.llm import (
    execute_with_fallback,
    human_prompt,
    normalize_unit_interval,
    structured_chain,
)

AGENT_NAME = "OverDeclarationAgent"
TIMEOUT_MS = 15000


class OverDeclarationInput(BaseModel):
    declaration_id: str
    patent_number: str
    specification_number: str
    claim_text: str


class OverDeclarationResult(BaseModel):
    """Model-facing schema. `confidence_score` is unbounded here for the same
    reason as MetadataTaggingResult.confidence -- see that docstring."""

    is_overdeclaration_suspected: bool
    confidence_score: float
    triggering_claim_snippet: str
    reasoning: str


class OverDeclarationOutput(OverDeclarationResult):
    confidence_score: float = Field(ge=0, le=1)
    fallback_used: bool = False


PROMPT = human_prompt(
    "Analyze whether patent {patent_number} declared against standard specification "
    "{specification_number} exhibits signs of over-declaration based on this claim "
    "language:\n\n{claim_text}\n\nAssess if the claims actually cover essential "
    "technical features of the specification."
)


async def run_over_declaration_agent(
    payload: dict | OverDeclarationInput,
) -> OverDeclarationOutput:
    agent_input = OverDeclarationInput.model_validate(payload)
    fallback = OverDeclarationOutput(
        is_overdeclaration_suspected=False,
        confidence_score=0,
        triggering_claim_snippet="N/A (fallback)",
        reasoning="AI service timed out or failed; skipping essentiality over-declaration check.",
        fallback_used=True,
    )

    async def call() -> OverDeclarationOutput:
        result: OverDeclarationResult = await structured_chain(
            PROMPT, OverDeclarationResult, TIMEOUT_MS
        ).ainvoke(
            {
                "patent_number": agent_input.patent_number,
                "specification_number": agent_input.specification_number,
                "claim_text": agent_input.claim_text,
            }
        )
        assessed = result.model_dump()
        assessed["confidence_score"] = normalize_unit_interval(assessed["confidence_score"])
        return OverDeclarationOutput(**assessed, fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
