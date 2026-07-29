import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const MetadataTaggingInputSchema = z.object({
  declaration_id: z.string(),
  raw_text: z.string(),
});

export const MetadataTaggingOutputSchema = z.object({
  standard_project: z.string(),
  release_version: z.string().optional(),
  technology_area: z.string(),
  patent_family_id: z.string().optional(),
  confidence: z.number().min(0).max(1),
  fallback_used: z.boolean().default(false),
});

export type MetadataTaggingInput = z.infer<typeof MetadataTaggingInputSchema>;
export type MetadataTaggingOutput = z.infer<typeof MetadataTaggingOutputSchema>;

export async function runMetadataTaggingAgent(input: MetadataTaggingInput): Promise<MetadataTaggingOutput> {
  const validatedInput = MetadataTaggingInputSchema.parse(input);
  const fallback: MetadataTaggingOutput = {
    standard_project: "Unknown",
    technology_area: "Unclassified",
    confidence: 0,
    fallback_used: true,
  };

  return executeWithFallback<MetadataTaggingOutput>(
    "MetadataTaggingAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: MetadataTaggingOutputSchema.omit({ fallback_used: true }),
        prompt: `Extract standard project (e.g. 3GPP, DECT), release version, technology area, and patent family ID from this patent declaration text:\n\n${validatedInput.raw_text}`,
      });
      return MetadataTaggingOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
