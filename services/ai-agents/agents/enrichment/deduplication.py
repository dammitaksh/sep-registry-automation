"""AI_Enrichment: embedding-based near-duplicate detection.

The only enrichment agent that never calls the chat model -- it embeds the
target and its candidates with `nomic-embed-text` and compares cosine
similarity. That makes it the cheapest agent in the service and the one whose
output is reproducible: same records in, same scores out.
"""

from __future__ import annotations

import math

from pydantic import BaseModel

from ..shared.llm import embedding_model, execute_with_fallback

AGENT_NAME = "DeduplicationAgent"
TIMEOUT_MS = 10000


class DedupRecord(BaseModel):
    declaration_id: str
    patent_number: str
    patent_title: str | None = None
    patent_abstract: str | None = None

    def as_text(self) -> str:
        parts = [self.patent_number, self.patent_title or "", self.patent_abstract or ""]
        return " ".join(parts).strip()


class DedupInput(BaseModel):
    # camelCase here is the published wire contract, not a style slip.
    targetRecord: DedupRecord  # noqa: N815
    candidateRecords: list[DedupRecord]  # noqa: N815
    threshold: float = 0.85


class DedupMatch(BaseModel):
    candidate_id: str
    similarity_score: float
    requires_human_review: bool


class DedupOutput(BaseModel):
    matches: list[DedupMatch]
    fallback_used: bool = False


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


async def run_deduplication_agent(payload: dict | DedupInput) -> DedupOutput:
    agent_input = DedupInput.model_validate(payload)
    fallback = DedupOutput(matches=[], fallback_used=True)

    async def call() -> DedupOutput:
        if not agent_input.candidateRecords:
            return DedupOutput(matches=[], fallback_used=False)

        texts = [agent_input.targetRecord.as_text()]
        texts.extend(candidate.as_text() for candidate in agent_input.candidateRecords)
        embeddings = await embedding_model(TIMEOUT_MS).aembed_documents(texts)

        target_embedding = embeddings[0]
        matches: list[DedupMatch] = []
        for candidate, candidate_embedding in zip(agent_input.candidateRecords, embeddings[1:]):
            score = cosine_similarity(target_embedding, candidate_embedding)
            if score >= agent_input.threshold:
                matches.append(
                    DedupMatch(
                        candidate_id=candidate.declaration_id,
                        similarity_score=round(score, 4),
                        # Never auto-merge: a near-duplicate is a human decision.
                        # The exact composite-key pass inside validation is the
                        # only dedup allowed to drop a record on its own.
                        requires_human_review=True,
                    )
                )

        return DedupOutput(matches=matches, fallback_used=False)

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
