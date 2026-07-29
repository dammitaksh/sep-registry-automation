import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const OverDeclarationInputSchema = z.object({
  declaration_id: z.string(),
  patent_number: z.string(),
  specification_number: z.string(),
  claim_text: z.string(),
});

export const OverDeclarationOutputSchema = z.object({
  is_overdeclaration_suspected: z.boolean(),
  confidence_score: z.number().min(0).max(1),
  triggering_claim_snippet: z.string(),
  reasoning: z.string(),
  fallback_used: z.boolean().default(false),
});

export type OverDeclarationInput = z.infer<typeof OverDeclarationInputSchema>;
export type OverDeclarationOutput = z.infer<typeof OverDeclarationOutputSchema>;

export async function runOverDeclarationAgent(input: OverDeclarationInput): Promise<OverDeclarationOutput> {
  const validatedInput = OverDeclarationInputSchema.parse(input);
  const fallback: OverDeclarationOutput = {
    is_overdeclaration_suspected: false,
    confidence_score: 0,
    triggering_claim_snippet: "N/A (fallback)",
    reasoning: "AI service timed out or failed; skipping essentiality over-declaration check.",
    fallback_used: true,
  };

  return executeWithFallback<OverDeclarationOutput>(
    "OverDeclarationAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: OverDeclarationOutputSchema.omit({ fallback_used: true }),
        prompt: `Analyze whether patent ${validatedInput.patent_number} declared against standard specification ${validatedInput.specification_number} exhibits signs of over-declaration based on this claim language:\n\n${validatedInput.claim_text}\n\nAssess if the claims actually cover essential technical features of the specification.`,
      });
      return OverDeclarationOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
