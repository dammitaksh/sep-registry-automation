import { createOllama } from "ollama-ai-provider";
import fs from "node:fs";
import path from "node:path";

// Create dynamic Ollama provider instance that evaluates process.env.OLLAMA_HOST at call time
export const ollama = new Proxy((() => {}) as unknown as ReturnType<typeof createOllama>, {
  get(_target, prop, receiver) {
    const instance = createOllama({
      baseURL: process.env.OLLAMA_HOST || "http://localhost:11434/api",
    });
    return Reflect.get(instance, prop, receiver);
  },
  apply(_target, thisArg, argArray) {
    const instance = createOllama({
      baseURL: process.env.OLLAMA_HOST || "http://localhost:11434/api",
    });
    return (instance as any).apply(thisArg, argArray);
  },
});

// Model selection by role. Overridable so a demo box can trade quality for
// latency without a rebuild; qwen2.5:3b is the CPU-friendly default.
export const Models = {
  // Generation models (tagging, classification, over-declaration, triggers, failure-analysis, drift, ranking)
  generation: process.env.OLLAMA_GENERATION_MODEL || "qwen2.5:3b",
  // Embedding models (deduplication, semantic search vectorization)
  embedding: process.env.OLLAMA_EMBEDDING_MODEL || "nomic-embed-text",
} as const;

// Audit log helper for fallback events
export function logAuditFallback(agentName: string, reason: string, payload: unknown): void {
  const logPath = process.env.AUDIT_LOG_PATH || "/app/data/logs/ai_agents_audit.log";
  try {
    const dir = path.dirname(logPath);
    if (!fs.existsSync(dir)) {
      fs.mkdirSync(dir, { recursive: true });
    }
    const logEntry = JSON.stringify({
      timestamp: new Date().toISOString(),
      level: "WARN",
      event: "AI_FALLBACK",
      agent: agentName,
      reason,
      payload,
    }) + "\n";
    fs.appendFileSync(logPath, logEntry, "utf8");
  } catch (err) {
    console.error(`[AuditLog Error] Failed to write to ${logPath}:`, err);
  }
}

// Timeout and fallback execution wrapper
export async function executeWithFallback<T>(
  agentName: string,
  fn: () => Promise<T>,
  fallbackValue: T,
  timeoutMs?: number,
  inputPayload?: unknown
): Promise<T> {
  const effectiveTimeout = Number(process.env.FALLBACK_TIMEOUT_MS) || timeoutMs || 8000;
  try {
    const timer = new Promise<never>((_, reject) =>
      setTimeout(() => reject(new Error(`Agent [${agentName}] timed out after ${effectiveTimeout}ms`)), effectiveTimeout)
    );
    return await Promise.race([fn(), timer]);
  } catch (error: any) {
    console.warn(`[${agentName}] Fallback triggered: ${error?.message || error}`);
    logAuditFallback(agentName, error?.message || String(error), inputPayload);
    return fallbackValue;
  }
}
