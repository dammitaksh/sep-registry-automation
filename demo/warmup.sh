#!/usr/bin/env bash
# ==============================================================================
# Pre-demo warm-up. RUN THIS 10 MINUTES BEFORE THE CLIENT JOINS.
#
#     bash demo/warmup.sh
#
# Why this exists
# ---------------
# On this box (4 CPUs, ~3.5GiB to Docker, no GPU) a classification call costs:
#
#     cold model, Airflow running   ~180s+   EXCEEDS the agent's 150s budget
#     warm model, Airflow running   ~158s    right on the edge -- unreliable
#     warm model, Airflow paused     ~65s    comfortably inside budget
#
# The agent layer is *designed* to return a safe canned answer when a call
# exceeds its budget (fallback_used: true). That is correct behaviour, but in
# front of a client it reads as "the AI did not work". So: load the model into
# memory first, and keep it there.
#
# Ollama unloads an idle model after ~5 minutes, so warming up an hour early
# does not help. Ten minutes before is about right.
# ==============================================================================

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

BOLD=$'\033[1m'; DIM=$'\033[2m'; GRN=$'\033[32m'; YEL=$'\033[33m'; RST=$'\033[0m'
note() { printf "%s   %s%s\n" "$DIM" "$1" "$RST"; }

printf "%s\nPre-demo warm-up%s\n" "$BOLD" "$RST"

if ! docker compose ps --format '{{.Service}}' 2>/dev/null | grep -q ollama; then
  printf "%sStack not running. Start it first: docker compose up -d%s\n" "$YEL" "$RST"
  exit 1
fi

# 1. Airflow's webserver + scheduler roughly double inference time here and are
#    not needed until the last acts. client_demo.sh pauses them too.
if docker compose ps --format '{{.Service}}' 2>/dev/null | grep -q airflow-scheduler; then
  note "Pausing Airflow UI/scheduler (client_demo.sh restores them in act 10)."
  docker compose stop airflow-webserver airflow-scheduler >/dev/null 2>&1
fi

# 2. Make sure Ollama is up and holding both models.
docker compose up -d ollama >/dev/null 2>&1
note "Waiting for Ollama..."
for _ in $(seq 1 60); do
  curl -fsS -m 5 http://localhost:11434/api/tags >/dev/null 2>&1 && break
  sleep 3
done
MODELS="$(curl -s -m 10 http://localhost:11434/api/tags | tr ',' '\n' | grep -o '"name":"[^"]*"' | cut -d'"' -f4 | tr '\n' ' ')"
note "Models available: ${MODELS:-none}"

# 3. Drive real calls until one comes back as genuine model output. The first
#    pays the model load; the second should be materially faster.
printf "\n%sWarming the model -- the first pass loads ~1.9GB and can take 3 minutes.%s\n" "$BOLD" "$RST"
for attempt in 1 2 3; do
  printf "\n  attempt %s ... " "$attempt"
  START=$(date +%s)
  BODY="$(curl -s -m 290 -X POST http://localhost:8004/enrichment/classification \
    -H 'Content-Type: application/json' \
    -d '{"declaration_id":"WARMUP","patent_title":"Radio Resource Control Connection Re-establishment for 5G NR Handover","specification_number":"TS 38.331"}' 2>/dev/null)"
  ELAPSED=$(( $(date +%s) - START ))

  case "$BODY" in
    *'"fallback_used":false'*|*'"fallback_used": false'*)
      printf "%sgenuine model output in %ss%s\n" "$GRN" "$ELAPSED" "$RST"
      printf "\n%sReady. Start the demo within ~5 minutes, before Ollama unloads the model.%s\n" "$BOLD" "$RST"
      printf "\n  bash demo/client_demo.sh\n\n"
      exit 0
      ;;
    *)
      printf "%sfell back after %ss (model still cold)%s\n" "$YEL" "$ELAPSED" "$RST"
      ;;
  esac
done

printf "\n%sStill falling back after 3 attempts.%s\n" "$YEL" "$RST"
note "This machine is simply at its limit for live inference. Options:"
note "  1. Docker Desktop > Settings > Resources: raise RAM to 8GB+ and CPUs to 6+."
note "     Ollama alone holds ~2.1GiB of the ~3.5GiB currently allocated."
note "  2. Raise the agent budget: FALLBACK_TIMEOUT_MS in docker-compose.yml"
note "     (currently 150000) to 300000, then recreate the ai-agents service."
note "  3. Run the demo with 'bash demo/client_demo.sh --fast', which skips the"
note "     live-inference acts entirely. Everything else still demos perfectly,"
note "     and the AI story can be told with /config plus the resilience act."
printf "\n"
exit 1
