"""AI_Search: embed a natural-language query, then LLM re-rank a candidate shortlist.

The only agent that uses both models: `nomic-embed-text` for the query vector and
the chat model to re-rank. Re-ranking is always confined to the shortlist handed
in by Manticore -- the LLM never sees, and never scores, the full index.
"""

from __future__ import annotations

import math

from pydantic import BaseModel

from ..shared.llm import (
    embedding_model,
    execute_with_fallback,
    human_prompt,
    normalize_unit_interval,
    structured_chain,
)

AGENT_NAME = "SemanticSearchAgent"
TIMEOUT_MS = 15000


class SemanticSearchCandidate(BaseModel):
    id: str
    patent_number: str
    title: str
    abstract: str
    score: float | None = None


class SemanticSearchInput(BaseModel):
    query: str
    candidate_records: list[SemanticSearchCandidate] = []
    top_k: int = 5


class RerankedResult(BaseModel):
    id: str
    patent_number: str
    relevance_score: float
    rationale: str


class RerankedResults(BaseModel):
    """Model-facing schema.

    `relevance_score` deliberately carries no ge/le bound. Ollama compiles the
    JSON schema to a GBNF grammar, which cannot express numeric ranges --
    supplying them makes the model emit an empty array instead of results. The
    range is enforced after generation by normalize_score() instead.
    """

    reranked_results: list[RerankedResult]


class SemanticSearchOutput(BaseModel):
    query_embedding: list[float] | None = None
    reranked_results: list[RerankedResult]
    fallback_used: bool = False


PROMPT = human_prompt(
    'Re-rank these retrieved candidate SEP patents for the query "{query}". Assess '
    "semantic relevance of each candidate:\n\n{candidates}\n\nReturn the top {top_k} "
    "results ordered by relevance_score descending, each with a brief rationale. "
    "relevance_score MUST be a decimal between 0.0 and 1.0, where 1.0 is a perfect "
    "match (for example 0.95, 0.4). Do not use a 0-10 or percentage scale."
)


# The 0..1 coercion every scoring agent shares. Re-exported under the name this
# module has always used so callers and tests keep one obvious import site.
normalize_score = normalize_unit_interval


async def run_semantic_search_agent(
    payload: dict | SemanticSearchInput,
) -> SemanticSearchOutput:
    agent_input = SemanticSearchInput.model_validate(payload)

    fallback = SemanticSearchOutput(
        reranked_results=[
            RerankedResult(
                id=candidate.id,
                patent_number=candidate.patent_number,
                relevance_score=round(1.0 - index * 0.1, 2),
                rationale="LLM re-ranking unavailable; preserved original search index order.",
            )
            for index, candidate in enumerate(agent_input.candidate_records[: agent_input.top_k])
        ],
        fallback_used=True,
    )

    async def call() -> SemanticSearchOutput:
        # 1. Embed the natural-language query. A failure here is survivable --
        #    text re-ranking still works without the vector, so it is caught
        #    locally rather than dropped into the whole-agent fallback.
        query_embedding: list[float] | None = None
        try:
            query_embedding = await embedding_model(TIMEOUT_MS).aembed_query(agent_input.query)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[{AGENT_NAME}] Embedding query failed, proceeding with text re-ranking: {exc}",
                flush=True,
            )

        if not agent_input.candidate_records:
            return SemanticSearchOutput(
                query_embedding=query_embedding, reranked_results=[], fallback_used=False
            )

        # 2. Re-rank the shortlist only, never the full index.
        shortlist = agent_input.candidate_records[: agent_input.top_k * 2]
        candidates_prompt = "\n---\n".join(
            f"ID: {c.id} | Patent: {c.patent_number} | Title: {c.title} | Abstract: {c.abstract}"
            for c in shortlist
        )

        result: RerankedResults = await structured_chain(
            PROMPT, RerankedResults, TIMEOUT_MS
        ).ainvoke(
            {
                "query": agent_input.query,
                "candidates": candidates_prompt,
                "top_k": agent_input.top_k,
            }
        )

        # Drop anything the model invented. Observed live: qwen2.5:3b returned a
        # third result (DEC-2026-0003) for a two-candidate shortlist. A search
        # agent that can conjure a declaration_id would surface a patent that
        # does not exist as a registry hit, so IDs are re-checked against the
        # shortlist that was actually sent.
        known = {candidate.id: candidate for candidate in shortlist}
        reranked = [
            RerankedResult(
                id=item.id,
                patent_number=known[item.id].patent_number,
                relevance_score=normalize_score(item.relevance_score),
                rationale=item.rationale,
            )
            for item in result.reranked_results
            if item.id in known
        ]
        hallucinated = len(result.reranked_results) - len(reranked)
        if hallucinated:
            print(
                f"[{AGENT_NAME}] Dropped {hallucinated} re-ranked result(s) "
                "whose id was not in the candidate shortlist.",
                flush=True,
            )
        if not reranked:
            # Nothing usable came back for a non-empty shortlist. Raising here
            # hands the caller the deterministic original-order fallback (and
            # audits it) rather than an empty result that looks authoritative.
            raise ValueError("model returned no re-ranked result matching the shortlist")

        reranked.sort(key=lambda item: item.relevance_score, reverse=True)

        return SemanticSearchOutput(
            query_embedding=query_embedding,
            reranked_results=reranked[: agent_input.top_k],
            fallback_used=False,
        )

    return await execute_with_fallback(AGENT_NAME, call, fallback, TIMEOUT_MS, agent_input)
