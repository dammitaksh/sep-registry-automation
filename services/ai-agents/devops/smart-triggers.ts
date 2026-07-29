import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const SmartTriggersInputSchema = z.object({
  batch_id: z.string(),
  records_modified_count: z.number(),
  fields_changed: z.array(z.string()),
  total_index_size: z.number(),
});

export const SmartTriggersOutputSchema = z.object({
  decision: z.enum(["full_reindex", "incremental", "skip"]),
  rationale: z.string(),
  fallback_used: z.boolean().default(false),
});

export type SmartTriggersInput = z.infer<typeof SmartTriggersInputSchema>;
export type SmartTriggersOutput = z.infer<typeof SmartTriggersOutputSchema>;

export async function runSmartTriggersAgent(input: SmartTriggersInput): Promise<SmartTriggersOutput> {
  const validatedInput = SmartTriggersInputSchema.parse(input);
  const fallback: SmartTriggersOutput = {
    decision: "incremental",
    rationale: "AI trigger service unavailable or timed out; defaulting to safe incremental update.",
    fallback_used: true,
  };

  return executeWithFallback<SmartTriggersOutput>(
    "SmartTriggersAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: SmartTriggersOutputSchema.omit({ fallback_used: true }),
        prompt: `Decide whether batch ${validatedInput.batch_id} warrants a full_reindex, incremental update, or skip.\nRecords modified: ${validatedInput.records_modified_count}\nFields changed: ${validatedInput.fields_changed.join(", ")}\nTotal index size: ${validatedInput.total_index_size}\n\nExplain your rationale based on diff size and field criticality.`,
      });
      return SmartTriggersOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    10000,
    validatedInput
  );
}
