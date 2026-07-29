import { generateObject } from "ai";
import { z } from "zod";
import { ollama, Models, executeWithFallback } from "../shared/ollama.js";

export const DataDriftInputSchema = z.object({
  batch_id: z.string(),
  current_stats: z.object({
    record_volume: z.number(),
    null_rate_percentage: z.number(),
    declarant_distribution_hash: z.string(),
  }),
  baseline_stats: z.object({
    mean_volume: z.number(),
    std_dev_volume: z.number(),
    mean_null_rate: z.number(),
  }),
  threshold_z_score: z.number().default(2.0),
});

export const DataDriftOutputSchema = z.object({
  drift_detected: z.boolean(),
  drift_score: z.number(),
  flagged_metrics: z.array(z.string()),
  analysis_summary: z.string(),
  fallback_used: z.boolean().default(false),
});

export type DataDriftInput = z.infer<typeof DataDriftInputSchema>;
export type DataDriftOutput = z.infer<typeof DataDriftOutputSchema>;

export async function runDataDriftAgent(input: DataDriftInput): Promise<DataDriftOutput> {
  const validatedInput = DataDriftInputSchema.parse(input);
  const fallback: DataDriftOutput = {
    drift_detected: false,
    drift_score: 0,
    flagged_metrics: [],
    analysis_summary: "Drift analysis skipped due to AI service timeout or error.",
    fallback_used: true,
  };

  return executeWithFallback<DataDriftOutput>(
    "DataDriftAgent",
    async () => {
      const { object } = await generateObject({
        model: ollama(Models.generation),
        schema: DataDriftOutputSchema.omit({ fallback_used: true }),
        prompt: `Compare batch ${validatedInput.batch_id} statistical profile against the rolling baseline.\nCurrent: volume=${validatedInput.current_stats.record_volume}, null_rate=${validatedInput.current_stats.null_rate_percentage}%\nBaseline: mean_volume=${validatedInput.baseline_stats.mean_volume}, std_dev=${validatedInput.baseline_stats.std_dev_volume}, mean_null_rate=${validatedInput.baseline_stats.mean_null_rate}%\nThreshold z-score: ${validatedInput.threshold_z_score}\n\nDetermine if significant data drift occurred and explain flagged metrics.`,
      });
      return DataDriftOutputSchema.parse({ ...object, fallback_used: false });
    },
    fallback,
    15000,
    validatedInput
  );
}
