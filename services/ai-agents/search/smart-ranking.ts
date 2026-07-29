import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const SmartRankingCandidateSchema = z.object({
  id: z.string(),
  patent_number: z.string(),
  vector_similarity: z.number(),
  declaration_date: z.string(),
  essentiality_confidence: z.number(),
  licensing_terms: z.string(),
});

export const SmartRankingInputSchema = z.object({
  candidates: z.array(SmartRankingCandidateSchema),
  weights: z
    .object({
      similarity: z.number().default(0.5),
      recency: z.number().default(0.3),
      essentiality: z.number().default(0.2),
    })
    .default({ similarity: 0.5, recency: 0.3, essentiality: 0.2 }),
});

export const SmartRankingOutputSchema = z.object({
  ranked_candidates: z.array(
    z.object({
      id: z.string(),
      patent_number: z.string(),
      composite_score: z.number(),
      ranking_explanation: z.string(),
    })
  ),
  fallback_used: z.boolean().default(false),
});

export type SmartRankingInput = z.infer<typeof SmartRankingInputSchema>;
export type SmartRankingOutput = z.infer<typeof SmartRankingOutputSchema>;

export async function runSmartRankingAgent(input: SmartRankingInput): Promise<SmartRankingOutput> {
  const validatedInput = SmartRankingInputSchema.parse(input);

  const fallback: SmartRankingOutput = {
    ranked_candidates: validatedInput.candidates
      .map((c) => {
        const year = parseInt(c.declaration_date.substring(0, 4), 10) || 2015;
        const recencyNorm = Math.min(Math.max((year - 2000) / 25, 0), 1);
        const score =
          c.vector_similarity * validatedInput.weights.similarity +
          recencyNorm * validatedInput.weights.recency +
          c.essentiality_confidence * validatedInput.weights.essentiality;
        return {
          id: c.id,
          patent_number: c.patent_number,
          composite_score: Number(score.toFixed(4)),
          ranking_explanation: "Deterministic multi-signal weighted calculation (AI explanation fallback).",
        };
      })
      .sort((a, b) => b.composite_score - a.composite_score),
    fallback_used: true,
  };

  return executeWithFallback<SmartRankingOutput>(
    "SmartRankingAgent",
    async () => {
      if (validatedInput.candidates.length === 0) {
        return { ranked_candidates: [], fallback_used: false };
      }

      const candidatesPrompt = validatedInput.candidates
        .map(
          (c) =>
            `ID: ${c.id} | Patent: ${c.patent_number} | Sim: ${c.vector_similarity} | Date: ${c.declaration_date} | EssConf: ${c.essentiality_confidence} | Terms: ${c.licensing_terms}`
        )
        .join("\n");

      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: z.object({
          ranked_candidates: z.array(
            z.object({
              id: z.string(),
              patent_number: z.string(),
              composite_score: z.number().min(0).max(1),
              ranking_explanation: z.string(),
            })
          ),
        }),
        prompt: `Tune and explain composite ranking scores for these candidates using weights (similarity: ${validatedInput.weights.similarity}, recency: ${validatedInput.weights.recency}, essentiality: ${validatedInput.weights.essentiality}):\n\n${candidatesPrompt}\n\nReturn ranked_candidates sorted by composite_score descending with transparent scoring explanation.`,
      });

      return SmartRankingOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
