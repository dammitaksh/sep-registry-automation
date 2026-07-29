import { embedMany } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const DedupRecordSchema = z.object({
  declaration_id: z.string(),
  patent_number: z.string(),
  patent_title: z.string().optional(),
  patent_abstract: z.string().optional(),
});

export const DedupInputSchema = z.object({
  targetRecord: DedupRecordSchema,
  candidateRecords: z.array(DedupRecordSchema),
  threshold: z.number().default(0.85),
});

export const DedupOutputSchema = z.object({
  matches: z.array(
    z.object({
      candidate_id: z.string(),
      similarity_score: z.number(),
      requires_human_review: z.boolean(),
    })
  ),
  fallback_used: z.boolean().default(false),
});

export type DedupInput = z.infer<typeof DedupInputSchema>;
export type DedupOutput = z.infer<typeof DedupOutputSchema>;

function cosineSimilarity(vecA: number[], vecB: number[]): number {
  let dotProduct = 0;
  let normA = 0;
  let normB = 0;
  for (let i = 0; i < vecA.length; i++) {
    dotProduct += vecA[i] * vecB[i];
    normA += vecA[i] * vecA[i];
    normB += vecB[i] * vecB[i];
  }
  if (normA === 0 || normB === 0) return 0;
  return dotProduct / (Math.sqrt(normA) * Math.sqrt(normB));
}

export async function runDeduplicationAgent(input: DedupInput): Promise<DedupOutput> {
  const validatedInput = DedupInputSchema.parse(input);
  const fallback: DedupOutput = { matches: [], fallback_used: true };

  return executeWithFallback<DedupOutput>(
    "DeduplicationAgent",
    async () => {
      if (validatedInput.candidateRecords.length === 0) {
        return { matches: [], fallback_used: false };
      }

      const getRecordText = (r: z.infer<typeof DedupRecordSchema>) =>
        `${r.patent_number} ${r.patent_title || ""} ${r.patent_abstract || ""}`.trim();

      const texts = [
        getRecordText(validatedInput.targetRecord),
        ...validatedInput.candidateRecords.map(getRecordText),
      ];

      const { embeddings } = await embedMany({
        model: ollama.textEmbeddingModel(Models.embedding),
        values: texts,
      });

      const targetEmbedding = embeddings[0];
      const matches: DedupOutput["matches"] = [];

      for (let i = 0; i < validatedInput.candidateRecords.length; i++) {
        const candidate = validatedInput.candidateRecords[i];
        const candEmbedding = embeddings[i + 1];
        const score = cosineSimilarity(targetEmbedding, candEmbedding);

        if (score >= validatedInput.threshold) {
          matches.push({
            candidate_id: candidate.declaration_id,
            similarity_score: Number(score.toFixed(4)),
            requires_human_review: true,
          });
        }
      }

      return DedupOutputSchema.parse({ matches, fallback_used: false });
    },
    fallback,
    10000,
    validatedInput
  );
}
