"""AI_Search: explain and tune a multi-signal composite ranking.

The fallback here is not a placeholder -- it is the same weighted formula the
model is asked to reason about, computed deterministically. Losing the LLM costs
the natural-language explanation, not the ranking itself.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..shared.llm import (
    execute_with_fallback,
    human_prompt,
    normalize_unit_interval,
    structured_chain,
)

AGENT_NAME = "SmartRankingAgent"
TIMEOUT_MS = 15000


class SmartRankingCandidate(BaseModel):
    id: str
    patent_number: str
    vector_similarity: float
    declaration_date: str
    essentiality_confidence: float
    licensing_terms: str


class RankingWeights(BaseModel):
    similarity: float = 0.5
    recency: float = 0.3
    essentiality: float = 0.2


class SmartRankingInput(BaseModel):
    candidates: list[SmartRankingCandidate]
    weights: RankingWeights = Field(default_factory=RankingWeights)


class RankedCandidate(BaseModel):
    id: str
    patent_number: str
    composite_score: float
    ranking_explanation: str


class RankedCandidates(BaseModel):
    ranked_candidates: list[RankedCandidate]


class SmartRankingOutput(BaseModel):
    ranked_candidates: list[RankedCandidate]
    fallback_used: bool = False


PROMPT = human_prompt(
    "Tune and explain composite ranking scores for these candidates using weights "
    "(similarity: {w_similarity}, recency: {w_recency}, essentiality: "
    "{w_essentiality}):\n\n{candidates}\n\nReturn ranked_candidates sorted by "
    "composite_score descending with transparent scoring explanation."
)


def deterministic_score(candidate: SmartRankingCandidate, weights: RankingWeights) -> float:
    """The weighted formula the LLM is asked to reason about, computed exactly."""
    try:
        year = int(candidate.declaration_date[:4])
    except (ValueError, IndexError):
        year = 2015
    recency_norm = min(max((year - 2000) / 25, 0), 1)
    score = (
        candidate.vector_similarity * weights.similarity
        + recency_norm * weights.recency
        + candidate.essentiality_confidence * weights.essentiality
    )
    return round(score, 4)


async def run_smart_ranking_agent(payload: dict | SmartRankingInput) -> SmartRankingOutput:
    agent_input = SmartRankingInput.model_validate(payload)

    fallback = SmartRankingOutput(
        ranked_candidates=sorted(
            (
                RankedCandidate(
                    id=candidate.id,
                    patent_number=candidate.patent_number,
                    composite_score=deterministic_score(candidate, agent_input.weights),
                    ranking_explanation=(
                        "Deterministic multi-signal weighted calculation "
                        "(AI explanation fallback)."
                    ),
                )
                for candidate in agent_input.candidates
            ),
            key=lambda item: item.composite_score,
            reverse=True,
        ),
        fallback_used=True,
    )

    async def call() -> SmartRankingOutput:
        if not agent_input.candidates:
            return SmartRankingOutput(ranked_candidates=[], fallback_used=False)

        candidates_prompt = "\n".join(
            f"ID: {c.id} | Patent: {c.patent_number} | Sim: {c.vector_similarity} | "
            f"Date: {c.declaration_date} | EssConf: {c.essentiality_confidence} | "
            f"Terms: {c.licensing_terms}"
            for c in agent_input.candidates
        )

        result: RankedCandidates = await structured_chain(
            PROMPT, RankedCandidates, TIMEOUT_MS
        ).ainvoke(
            {
                "w_similarity": agent_input.weights.similarity,
                "w_recency": agent_input.weights.recency,
                "w_essentiality": agent_input.weights.essentiality,
                "candidates": candidates_prompt,
            }
        )

        # Same two guards as the semantic-search agent: ids are re-checked
        # against the candidates actually sent, and the score is coerced into
        # 0..1 rather than trusted. Sorting is re-applied because "sorted by
        # composite_score descending" is a prompt instruction, not a guarantee.
        known = {candidate.id: candidate for candidate in agent_input.candidates}
        ranked = [
            RankedCandidate(
                id=item.id,
                patent_number=known[item.id].patent_number,
                composite_score=normalize_unit_interval(item.composite_score),
                ranking_explanation=item.ranking_explanation,
            )
            for item in result.ranked_candidates
            if item.id in known
        ]
        if not ranked:
            raise ValueError("model returned no ranked candidate matching the input set")
        ranked.sort(key=lambda item: item.composite_score, reverse=True)

        return SmartRankingOutput(ranked_candidates=ranked, fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
