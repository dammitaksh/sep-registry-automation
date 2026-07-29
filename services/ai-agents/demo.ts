import { serve } from "@hono/node-server";
import app from "./index.js";

// ---------------------------------------------------------------------------
// Mode selection.
//
// DEFAULT  : live run against the configured Ollama host. Responses with
//            fallback_used=false are genuine model output.
// --offline: deliberately points Ollama at a closed port to exercise the
//            degradation path. Every response WILL be a canned fallback --
//            this mode proves resilience, never model capability.
// ---------------------------------------------------------------------------
const OFFLINE = process.argv.includes("--offline");

process.env.SKIP_SMOKE_TEST = "true";
if (OFFLINE) {
  process.env.FALLBACK_TIMEOUT_MS = "300";
  process.env.OLLAMA_HOST = "http://127.0.0.1:1/api";
} else {
  process.env.OLLAMA_HOST = process.env.OLLAMA_HOST || "http://localhost:11434/api";
  process.env.FALLBACK_TIMEOUT_MS = process.env.FALLBACK_TIMEOUT_MS || "90000";
}

const PORT = Number(process.env.DEMO_PORT) || 8099;

let liveCount = 0;
let fallbackCount = 0;
let errorCount = 0;

async function runDemo() {
  console.log("=========================================================================");
  console.log("SEP PIPELINE AI AGENT LAYER - MICROSERVICE DEMO");
  console.log("=========================================================================");
  console.log(`Mode           : ${OFFLINE ? "OFFLINE (fallback simulation)" : "LIVE (real Ollama inference)"}`);
  console.log(`Ollama host    : ${process.env.OLLAMA_HOST}`);
  console.log(`Agent timeout  : ${process.env.FALLBACK_TIMEOUT_MS}ms`);
  console.log("=========================================================================\n");

  const server = serve({ fetch: app.fetch, port: PORT });
  await new Promise((r) => setTimeout(r, 200));

  const baseUrl = `http://localhost:${PORT}`;

  async function testEndpoint(layerName: string, endpoint: string, payload: object) {
    console.log(`-------------------------------------------------------------------------`);
    console.log(`LAYER: ${layerName} | POST ${endpoint}`);
    console.log(`-------------------------------------------------------------------------`);
    console.log(`Input:\n${JSON.stringify(payload, null, 2)}`);

    const startTime = Date.now();
    try {
      const res = await fetch(`${baseUrl}${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data: any = await res.json();
      const duration = Date.now() - startTime;

      if (res.status >= 400) {
        errorCount++;
      } else if (data?.fallback_used === true) {
        fallbackCount++;
      } else {
        liveCount++;
      }

      const verdict =
        res.status >= 400 ? "ERROR" : data?.fallback_used === true ? "FALLBACK (not model output)" : "LIVE MODEL OUTPUT";
      console.log(`\nResponse (HTTP ${res.status}) [${duration}ms] -> ${verdict}:`);
      console.log(`${JSON.stringify(data, null, 2)}\n`);
    } catch (err: any) {
      errorCount++;
      console.error(`Request failed: ${err?.message || err}\n`);
    }
  }

  // ===== LAYER 1: AI_Enrichment (4 agents) =====
  await testEndpoint("AI_Enrichment", "/enrichment/classification", {
    declaration_id: "DEC-2026-0001",
    patent_title: "Radio Resource Control Connection Re-establishment for 5G NR Handover",
  });

  await testEndpoint("AI_Enrichment", "/enrichment/metadata-tagging", {
    declaration_id: "DEC-2026-0001",
    raw_text:
      "Radio Resource Control Connection Re-establishment for 5G NR Handover. A method for reducing " +
      "interruption time during handover in a 5G New Radio network. Declared essential to 3GPP TS 38.331 " +
      "Release 17. INPADOC family INPADOC-74829301.",
  });

  await testEndpoint("AI_Enrichment", "/enrichment/over-declaration", {
    declaration_id: "DEC-2026-0004",
    patent_number: "EP3991201B1",
    specification_number: "TS 36.331",
    claim_text:
      "A user equipment comprising a transceiver configured to maintain a conditional handover configuration for a plurality of candidate target cells in a 5G New Radio network.",
  });

  await testEndpoint("AI_Enrichment", "/enrichment/deduplication", {
    targetRecord: {
      declaration_id: "DEC-2026-0001",
      patent_number: "EP3991201B1",
      patent_title: "Radio Resource Control Connection Re-establishment for 5G NR Handover",
      patent_abstract: "A method for reducing interruption time during handover in a 5G New Radio network.",
    },
    candidateRecords: [
      {
        declaration_id: "DEC-2026-0004",
        patent_number: "EP3991201B1",
        patent_title: "Radio Resource Control Connection Re-establishment for 5G NR Handover",
        patent_abstract: "A method for reducing interruption time during handover in a 5G New Radio network.",
      },
      {
        declaration_id: "DEC-2026-0002",
        patent_number: "EP3512345A1",
        patent_title: "Uplink Power Control Signalling for LTE Carrier Aggregation",
        patent_abstract: "Techniques for controlling uplink transmit power across multiple component carriers.",
      },
    ],
    threshold: 0.85,
  });

  // ===== LAYER 2: AI_DevOps (3 agents) =====
  await testEndpoint("AI_DevOps", "/devops/smart-triggers", {
    batch_id: "BATCH-ETL-9042",
    records_modified_count: 125,
    fields_changed: ["licensing_terms", "technology_generation"],
    total_index_size: 50000,
  });

  await testEndpoint("AI_DevOps", "/devops/failure-analysis", {
    run_id: "RUN-ERR-404",
    failed_stage: "validation",
    error_logs:
      "ValidationError: patent_number: '' is not a recognised patent number (expected a jurisdiction prefix such as EP/US/CN followed by digits) in DEC-2026-0005.",
  });

  await testEndpoint("AI_DevOps", "/devops/data-drift", {
    batch_id: "BATCH-ETL-9042",
    current_stats: {
      record_volume: 5200,
      null_rate_percentage: 31.0,
      declarant_distribution_hash: "a3f9c21e77b4",
    },
    baseline_stats: { mean_volume: 5000, std_dev_volume: 120, mean_null_rate: 4.0 },
    threshold_z_score: 2.0,
  });

  // ===== LAYER 3: AI_Search (2 agents) =====
  await testEndpoint("AI_Search", "/search/semantic-search", {
    query: "5G handover latency reduction",
    candidate_records: [
      {
        id: "DEC-2026-0001",
        patent_number: "EP3991201B1",
        title: "Radio Resource Control Connection Re-establishment for 5G NR Handover",
        abstract: "A method for reducing interruption time during handover in a 5G New Radio network.",
      },
      {
        id: "DEC-2026-0002",
        patent_number: "EP3512345A1",
        title: "Uplink Power Control Signalling for LTE Carrier Aggregation",
        abstract: "Techniques for controlling uplink transmit power across multiple component carriers.",
      },
    ],
  });

  await testEndpoint("AI_Search", "/search/smart-ranking", {
    candidates: [
      {
        id: "DEC-2026-0002",
        patent_number: "EP3512345A1",
        vector_similarity: 0.62,
        declaration_date: "2023-09-30",
        essentiality_confidence: 0.55,
        licensing_terms: "FRAND",
      },
      {
        id: "DEC-2026-0001",
        patent_number: "EP3991201B1",
        vector_similarity: 0.91,
        declaration_date: "2024-03-14",
        essentiality_confidence: 0.88,
        licensing_terms: "FRAND",
      },
    ],
    weights: { similarity: 0.5, recency: 0.3, essentiality: 0.2 },
  });

  const total = liveCount + fallbackCount + errorCount;
  console.log("=========================================================================");
  console.log(`DEMO SUMMARY (${total} agent calls)`);
  console.log(`  Live model output : ${liveCount}`);
  console.log(`  Fallback returned : ${fallbackCount}`);
  console.log(`  Errors            : ${errorCount}`);
  console.log("=========================================================================");
  if (OFFLINE) {
    console.log("Offline mode: every fallback above is EXPECTED. This run proves graceful");
    console.log("degradation only -- it does NOT demonstrate model capability.");
  } else if (fallbackCount > 0) {
    console.log(`WARNING: ${fallbackCount} agent(s) fell back despite live mode. Ollama may be`);
    console.log("unreachable, the model may be missing, or inference exceeded the timeout.");
  } else if (errorCount === 0) {
    console.log("All agents returned genuine model output (fallback_used=false).");
  }
  console.log("=========================================================================\n");

  server.close();
  process.exit(errorCount > 0 ? 1 : 0);
}

runDemo().catch((err) => {
  console.error("Demo failed:", err);
  process.exit(1);
});
