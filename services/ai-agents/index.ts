import { serve } from "@hono/node-server";
import { Hono } from "hono";
import { Models } from "./shared/ollama.js";
import { runDeduplicationAgent } from "./enrichment/deduplication.js";
import { runMetadataTaggingAgent } from "./enrichment/metadata-tagging.js";
import { runOverDeclarationAgent } from "./enrichment/over-declaration.js";
import { runClassificationAgent } from "./enrichment/classification.js";
import { runSmartTriggersAgent } from "./devops/smart-triggers.js";
import { runFailureAnalysisAgent } from "./devops/failure-analysis.js";
import { runDataDriftAgent } from "./devops/data-drift.js";
import { runSemanticSearchAgent } from "./search/semantic-search.js";
import { runSmartRankingAgent } from "./search/smart-ranking.js";

const app = new Hono();

// Healthcheck endpoint for Docker orchestration
app.get("/health", (c) => c.json({ status: "healthy", service: "sep-ai-agents", timestamp: new Date().toISOString() }));

// Reports which models and Ollama host the agents are actually wired to, so a
// demo can prove responses came from real inference rather than the fallbacks.
app.get("/config", (c) =>
  c.json({
    ollama_host: process.env.OLLAMA_HOST || "http://localhost:11434/api",
    generation_model: Models.generation,
    embedding_model: Models.embedding,
    fallback_timeout_ms: Number(process.env.FALLBACK_TIMEOUT_MS) || 8000,
  })
);

// ==========================================
// LAYER 1: AI_Enrichment
// ==========================================
app.post("/enrichment/deduplication", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runDeduplicationAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/enrichment/metadata-tagging", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runMetadataTaggingAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/enrichment/over-declaration", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runOverDeclarationAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/enrichment/classification", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runClassificationAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

// ==========================================
// LAYER 2: AI_DevOps
// ==========================================
app.post("/devops/smart-triggers", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runSmartTriggersAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/devops/failure-analysis", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runFailureAnalysisAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/devops/data-drift", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runDataDriftAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

// ==========================================
// LAYER 3: AI_Search
// ==========================================
app.post("/search/semantic-search", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runSemanticSearchAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

app.post("/search/smart-ranking", async (c) => {
  try {
    const body = await c.req.json();
    const result = await runSmartRankingAgent(body);
    return c.json(result);
  } catch (err: any) {
    return c.json({ error: err?.message || String(err), fallback_used: true }, 400);
  }
});

const port = Number(process.env.PORT) || 8004;

async function runOllamaSmokeTest() {
  if (process.env.NODE_ENV === "test" || process.env.SKIP_SMOKE_TEST === "true") return;

  const host = process.env.OLLAMA_HOST || "http://ollama:11434/api";
  const baseUrl = host.replace(/\/api\/?$/, "").replace(/\/$/, "");
  const tagsUrl = `${baseUrl}/api/tags`;

  console.log(`[SEP AI Agents Smoke Test] Verifying Ollama reachability at ${tagsUrl}...`);
  let res: Response;
  try {
    res = await fetch(tagsUrl, { method: "GET" });
  } catch (err: any) {
    console.error(`\n[FATAL STARTUP ERROR] Failed to connect to Ollama at ${tagsUrl}.`);
    console.error(`Root Cause: Network unreachable or Ollama service is down. Error details: ${err?.message || err}\n`);
    process.exit(1);
  }

  if (!res.ok) {
    console.error(`\n[FATAL STARTUP ERROR] Ollama responded with HTTP ${res.status} ${res.statusText} at ${tagsUrl}.\n`);
    process.exit(1);
  }

  const data = await res.json();
  const availableModels: string[] = (data.models || []).map((m: any) => m.name || "");
  console.log(`[SEP AI Agents Smoke Test] Ollama responded OK. Available models:`, availableModels);

  const requiredModels = [Models.generation, Models.embedding];
  const missingModels = requiredModels.filter(
    (req) => !availableModels.some((avail) => avail.toLowerCase().includes(req.split(":")[0].toLowerCase()))
  );

  if (missingModels.length > 0) {
    console.error(`\n[FATAL STARTUP ERROR] Required Ollama models missing: ${missingModels.join(", ")}`);
    console.error(`Available models in storage: ${availableModels.join(", ") || "NONE"}`);
    console.error(`Fix: Run 'docker compose exec ollama ollama pull <model_name>' to pull missing models.\n`);
    process.exit(1);
  }

  console.log(`[SEP AI Agents Smoke Test] SUCCESS: All required models present. Proceeding to boot HTTP server...`);
}

runOllamaSmokeTest().then(() => {
  console.log(`[SEP AI Agents] Starting Hono HTTP microservice layer on port ${port}...`);
  serve({
    fetch: app.fetch,
    port,
  });
});

export default app;
