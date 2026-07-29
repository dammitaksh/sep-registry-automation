import { embed, generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const SemanticSearchCandidateSchema = z.object({
  id: z.string(),
  patent_number: z.string(),
  title: z.string(),
  abstract: z.string(),
  score: z.number().optional(),
});

export const SemanticSearchInputSchema = z.object({
  query: z.string(),
  candidate_records: z.array(SemanticSearchCandidateSchema).default([]),
  top_k: z.number().default(5),
});

export const SemanticSearchOutputSchema = z.object({
  query_embedding: z.array(z.number()).optional(),
  reranked_results: z.array(
    z.object({
      id: z.string(),
      patent_number: z.string(),
      relevance_score: z.number(),
      rationale: z.string(),
    })
  ),
  fallback_used: z.boolean().default(false),
});

export type SemanticSearchInput = z.infer<typeof SemanticSearchInputSchema>;
export type SemanticSearchOutput = z.infer<typeof SemanticSearchOutputSchema>;

export async function runSemanticSearchAgent(input: SemanticSearchInput): Promise<SemanticSearchOutput> {
  const validatedInput = SemanticSearchInputSchema.parse(input);

  const fallback: SemanticSearchOutput = {
    reranked_results: validatedInput.candidate_records.slice(0, validatedInput.top_k).map((c, idx) => ({
      id: c.id,
      patent_number: c.patent_number,
      relevance_score: Number((1.0 - idx * 0.1).toFixed(2)),
      rationale: "LLM re-ranking unavailable; preserved original search index order.",
    })),
    fallback_used: true,
  };

  return executeWithFallback<SemanticSearchOutput>(
    "SemanticSearchAgent",
    async () => {
      // 1. Embed the natural-language query using nomic-embed-text
      let query_embedding: number[] | undefined;
      try {
        const res = await embed({
          model: ollama.textEmbeddingModel(Models.embedding),
          value: validatedInput.query,
        });
        query_embedding = res.embedding;
      } catch (e) {
        console.warn("[SemanticSearchAgent] Embedding query failed, proceeding with text re-ranking:", e);
      }

      if (validatedInput.candidate_records.length === 0) {
        return { query_embedding, reranked_results: [], fallback_used: false };
      }

      // 2. Re-rank using the LLM ONLY on the candidate shortlist (never full index)
      const shortlist = validatedInput.candidate_records.slice(0, validatedInput.top_k * 2);
      const candidatesPrompt = shortlist
        .map((c) => `ID: ${c.id} | Patent: ${c.patent_number} | Title: ${c.title} | Abstract: ${c.abstract}`)
        .join("\n---\n");

      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: z.object({
          reranked_results: z.array(
            z.object({
              id: z.string(),
              patent_number: z.string(),
              relevance_score: z.number().min(0).max(1),
              rationale: z.string(),
            })
          ),
        }),
        prompt: `Re-rank these retrieved candidate SEP patents for the query "${validatedInput.query}". Assess semantic relevance of each candidate:\n\n${candidatesPrompt}\n\nReturn top ${validatedInput.top_k} results ordered by relevance_score descending with brief rationale.`,
      });

      return SemanticSearchOutputSchema.parse({
        query_embedding,
        reranked_results: object.reranked_results.slice(0, validatedInput.top_k),
        fallback_used: false,
      });
    },
    fallback,
    15000,
    validatedInput
  );
}
