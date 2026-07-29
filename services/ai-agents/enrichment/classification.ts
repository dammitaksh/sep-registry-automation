import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const ClassificationInputSchema = z.object({
  declaration_id: z.string(),
  patent_title: z.string().optional(),
  patent_abstract: z.string().optional(),
  specification_number: z.string().optional(),
});

export const ClassificationOutputSchema = z.object({
  standard_project: z.enum(["3GPP", "DECT", "oneM2M", "CYBER"]),
  technology_generation: z.enum(["2G", "3G", "4G", "5G", "Unknown"]).default("Unknown"),
  licensing_terms: z.enum(["FRAND", "FRAND-RF", "Other", "Unknown"]).default("FRAND"),
  fallback_used: z.boolean().default(false),
});

export type ClassificationInput = z.infer<typeof ClassificationInputSchema>;
export type ClassificationOutput = z.infer<typeof ClassificationOutputSchema>;

export async function runClassificationAgent(input: ClassificationInput): Promise<ClassificationOutput> {
  const validatedInput = ClassificationInputSchema.parse(input);
  const fallback: ClassificationOutput = {
    standard_project: "3GPP",
    technology_generation: "Unknown",
    licensing_terms: "FRAND",
    fallback_used: true,
  };

  return executeWithFallback<ClassificationOutput>(
    "ClassificationAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: ClassificationOutputSchema.omit({ fallback_used: true }),
        prompt: `Classify this SEP patent record into the exact canonical categories from docs/data_schema.md.\nTitle: ${validatedInput.patent_title || "N/A"}\nAbstract: ${validatedInput.patent_abstract || "N/A"}\nSpecification: ${validatedInput.specification_number || "N/A"}\n\nAllowed standard_project: 3GPP, DECT, oneM2M, CYBER.\nAllowed technology_generation: 2G, 3G, 4G, 5G, Unknown.\nAllowed licensing_terms: FRAND, FRAND-RF, Other, Unknown.`,
      });
      return ClassificationOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
