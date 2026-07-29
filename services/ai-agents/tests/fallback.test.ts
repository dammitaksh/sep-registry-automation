import { describe, it, expect, beforeAll } from "vitest";
import { runDeduplicationAgent } from "../enrichment/deduplication.js";
import { runMetadataTaggingAgent } from "../enrichment/metadata-tagging.js";
import { runOverDeclarationAgent } from "../enrichment/over-declaration.js";
import { runClassificationAgent } from "../enrichment/classification.js";
import { runSmartTriggersAgent } from "../devops/smart-triggers.js";
import { runFailureAnalysisAgent } from "../devops/failure-analysis.js";
import { runDataDriftAgent } from "../devops/data-drift.js";
import { runSemanticSearchAgent } from "../search/semantic-search.js";
import { runSmartRankingAgent } from "../search/smart-ranking.js";

describe("AI Agent Layer Fallback Validation (Simulating Ollama Unreachable)", () => {
  beforeAll(() => {
    // Point OLLAMA_HOST to a dead port so calls immediately fail or timeout
    process.env.OLLAMA_HOST = "http://127.0.0.1:1/api";
    // Set a 500ms fallback timeout so tests complete rapidly without hitting Vitest defaults
    process.env.FALLBACK_TIMEOUT_MS = "500";
  });

  it("DeduplicationAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runDeduplicationAgent({
      targetRecord: { declaration_id: "DEC-1", patent_number: "EP123" },
      candidateRecords: [{ declaration_id: "DEC-2", patent_number: "EP124" }],
    });
    expect(res.fallback_used).toBe(true);
    expect(res.matches).toEqual([]);
  }, 10000);

  it("MetadataTaggingAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runMetadataTaggingAgent({
      declaration_id: "DEC-1",
      raw_text: "3GPP TS 38.331 5G NR RRC protocol specification declaration.",
    });
    expect(res.fallback_used).toBe(true);
    expect(res.standard_project).toBe("Unknown");
  }, 10000);

  it("OverDeclarationAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runOverDeclarationAgent({
      declaration_id: "DEC-1",
      patent_number: "EP123",
      specification_number: "38.331",
      claim_text: "A method of wireless communications comprising sending a preamble...",
    });
    expect(res.fallback_used).toBe(true);
    expect(res.is_overdeclaration_suspected).toBe(false);
  }, 10000);

  it("ClassificationAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runClassificationAgent({
      declaration_id: "DEC-1",
      patent_title: "5G radio access network method",
    });
    expect(res.fallback_used).toBe(true);
    expect(res.standard_project).toBe("3GPP");
    expect(res.licensing_terms).toBe("FRAND");
  }, 10000);

  it("SmartTriggersAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runSmartTriggersAgent({
      batch_id: "BATCH-001",
      records_modified_count: 50,
      fields_changed: ["licensing_terms"],
      total_index_size: 10000,
    });
    expect(res.fallback_used).toBe(true);
    expect(res.decision).toBe("incremental");
  }, 10000);

  it("FailureAnalysisAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runFailureAnalysisAgent({
      run_id: "RUN-101",
      failed_stage: "ingestion",
      error_logs: "ConnectionRefusedError: Failed to connect to database host.",
    });
    expect(res.fallback_used).toBe(true);
    expect(res.suggested_stage_to_rerun).toBe("none");
    expect(res.requires_human_confirmation).toBe(true);
  }, 10000);

  it("DataDriftAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runDataDriftAgent({
      batch_id: "BATCH-002",
      current_stats: { record_volume: 500, null_rate_percentage: 2.5, declarant_distribution_hash: "abc" },
      baseline_stats: { mean_volume: 480, std_dev_volume: 20, mean_null_rate: 2.0 },
    });
    expect(res.fallback_used).toBe(true);
    expect(res.drift_detected).toBe(false);
  }, 10000);

  it("SemanticSearchAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runSemanticSearchAgent({
      query: "wireless handover 5G",
      candidate_records: [{ id: "1", patent_number: "EP999", title: "Handover method", abstract: "Abstract text" }],
    });
    expect(res.fallback_used).toBe(true);
    expect(res.reranked_results).toHaveLength(1);
    expect(res.reranked_results[0].relevance_score).toBe(1.0);
  }, 10000);

  it("SmartRankingAgent returns safe fallback when Ollama is unreachable", async () => {
    const res = await runSmartRankingAgent({
      candidates: [
        {
          id: "1",
          patent_number: "EP999",
          vector_similarity: 0.9,
          declaration_date: "2022-01-01",
          essentiality_confidence: 0.8,
          licensing_terms: "FRAND",
        },
      ],
    });
    expect(res.fallback_used).toBe(true);
    expect(res.ranked_candidates).toHaveLength(1);
    expect(res.ranked_candidates[0].composite_score).toBeGreaterThan(0);
  }, 10000);
});
