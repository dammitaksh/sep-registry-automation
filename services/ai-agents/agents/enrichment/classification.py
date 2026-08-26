"""AI_Enrichment: canonical-category classification for a SEP declaration."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ..shared.llm import execute_with_fallback, human_prompt, structured_chain

AGENT_NAME = "ClassificationAgent"
TIMEOUT_MS = 15000


class ClassificationInput(BaseModel):
    declaration_id: str
    patent_title: str | None = None
    patent_abstract: str | None = None
    specification_number: str | None = None


class ClassificationResult(BaseModel):
    """The model-facing half of the contract -- the enums the LLM must pick from."""

    standard_project: Literal["3GPP", "DECT", "oneM2M", "CYBER"]
    technology_generation: Literal["2G", "3G", "4G", "5G", "Unknown"] = "Unknown"
    licensing_terms: Literal["FRAND", "FRAND-RF", "Other", "Unknown"] = "FRAND"


class ClassificationOutput(ClassificationResult):
    fallback_used: bool = False


PROMPT = human_prompt(
    "Classify this SEP patent record into the exact canonical categories from "
    "docs/data_schema.md.\n"
    "Title: {patent_title}\n"
    "Abstract: {patent_abstract}\n"
    "Specification: {specification_number}\n\n"
    "Allowed standard_project: 3GPP, DECT, oneM2M, CYBER.\n"
    "Allowed technology_generation: 2G, 3G, 4G, 5G, Unknown.\n"
    "Allowed licensing_terms: FRAND, FRAND-RF, Other, Unknown."
)


async def run_classification_agent(payload: dict | ClassificationInput) -> ClassificationOutput:
    agent_input = ClassificationInput.model_validate(payload)
    fallback = ClassificationOutput(
        standard_project="3GPP",
        technology_generation="Unknown",
        licensing_terms="FRAND",
        fallback_used=True,
    )

    async def call() -> ClassificationOutput:
        result: ClassificationResult = await structured_chain(
            PROMPT, ClassificationResult, TIMEOUT_MS
        ).ainvoke(
            {
                "patent_title": agent_input.patent_title or "N/A",
                "patent_abstract": agent_input.patent_abstract or "N/A",
                "specification_number": agent_input.specification_number or "N/A",
            }
        )
        return ClassificationOutput(**result.model_dump(), fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
