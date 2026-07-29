import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const FailureAnalysisInputSchema = z.object({
  run_id: z.string(),
  failed_stage: z.string(),
  error_logs: z.string(),
});

export const FailureAnalysisOutputSchema = z.object({
  root_cause_summary: z.string(),
  suggested_stage_to_rerun: z.enum(["ingestion", "validation", "enrichment", "indexing", "none"]),
  actionable_advice: z.string(),
  requires_human_confirmation: z.boolean().default(true),
  fallback_used: z.boolean().default(false),
});

export type FailureAnalysisInput = z.infer<typeof FailureAnalysisInputSchema>;
export type FailureAnalysisOutput = z.infer<typeof FailureAnalysisOutputSchema>;

export async function runFailureAnalysisAgent(input: FailureAnalysisInput): Promise<FailureAnalysisOutput> {
  const validatedInput = FailureAnalysisInputSchema.parse(input);
  const fallback: FailureAnalysisOutput = {
    root_cause_summary: "Automated AI log analysis failed or timed out.",
    suggested_stage_to_rerun: "none",
    actionable_advice: "Please inspect CI/CD or container logs manually in ELK/Grafana.",
    requires_human_confirmation: true,
    fallback_used: true,
  };

  return executeWithFallback<FailureAnalysisOutput>(
    "FailureAnalysisAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: FailureAnalysisOutputSchema.omit({ fallback_used: true }),
        prompt: `Analyze these CI/CD container error logs for pipeline run ${validatedInput.run_id} at stage '${validatedInput.failed_stage}':\n\n${validatedInput.error_logs}\n\nSummarize the root cause in plain language, suggest which pipeline stage to re-run, and provide actionable remediation advice. Do not let it auto-retry anything — recommendation only.`,
      });
      return FailureAnalysisOutputSchema.parse({ ...object, requires_human_confirmation: true, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
