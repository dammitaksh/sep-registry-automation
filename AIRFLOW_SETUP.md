# Airflow orchestration — operating guide

Verified end-to-end on Windows 11 + Docker Desktop 28.5.1, CPU-only, 2026-08-26.

This is the "how do I run and operate it" document for the scheduler, the same
way [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md) is for the pipeline itself. For *why* it
is built this way, see [P4_IMPLEMENTATION_SUMMARY.md](P4_IMPLEMENTATION_SUMMARY.md).

---

## 1. What it changes

Before, [flow.md](flow.md) §3 opened with the single most important fact about
this system: **there is no cron, no message queue, no orchestrator.** You ran
three curl commands in order, by hand, every time.

That is now optional. The `sep_pipeline_orchestration` DAG runs the same three
HTTP calls on a schedule, with retries and a queryable run history:

```
02:00 UTC daily
   ingest    POST ingestion:8001/ingest
      |      (all_success)
   validate  POST validation:8002/validate
      |      (all_success)
   index     POST indexing:8003/index
```

The services themselves were **not modified**. Airflow calls the same public
endpoints a human does, so every stage stays independently runnable by hand
(FR-26) and the manual runbook keeps working exactly as written.

---

## 2. Start it

Airflow rides along with the normal stack:

```bash
docker compose up -d
```

Or just the Airflow containers:

```bash
docker compose up -d airflow-webserver airflow-scheduler
```

Boot order is healthcheck-gated like the rest of the stack:

```
airflow-postgres (healthy) -> airflow-init (exits 0) -> webserver + scheduler
```

`airflow-init` is a one-shot bootstrap — it migrates the metadata schema and
creates the admin user, then exits. **`Exited (0)` is success, not a crash**,
the same convention `ollama-init` already uses.

### Verify

```bash
docker compose ps --format "table {{.Service}}\t{{.Status}}" | grep airflow
```

```
airflow-postgres    Up 3 minutes (healthy)
airflow-scheduler   Up 2 minutes (healthy)
airflow-webserver   Up 2 minutes (healthy)
```

```bash
curl -s http://localhost:8081/health
```

Both `metadatabase` and `scheduler` must report `"status": "healthy"`. A null
`triggerer` / `dag_processor` is expected — neither component is deployed.

First webserver boot takes ~90s (gunicorn start plus provider discovery). It is
not hung; watch `docker compose logs -f airflow-webserver` for `Listening at`.

---

## 3. The UI

| | |
|---|---|
| URL | http://localhost:8081 |
| Username | `admin` |
| Password | `admin` |

**Port 8081, not 8080** — 8080 is left free because it is the single most
contended port on a dev box. Remap the left side of `ports:` on
`airflow-webserver` to change it.

Credentials come from `AIRFLOW_WWW_USER_USERNAME` / `AIRFLOW_WWW_USER_PASSWORD`
in `.env`, read at `airflow-init` time only. Changing them later does **not**
change the existing user — do that in the UI (Security → List Users). This is
the same caveat that already applies to the Postgres role.

---

## 4. Connections — nothing to set up

The DAG needs three HTTP connections. They are supplied as environment
variables on both Airflow services in `docker-compose.yml`:

```yaml
- AIRFLOW_CONN_SEP_INGESTION=http://ingestion:8001
- AIRFLOW_CONN_SEP_VALIDATION=http://validation:8002
- AIRFLOW_CONN_SEP_INDEXING=http://indexing:8003
```

Airflow resolves `AIRFLOW_CONN_<CONN_ID>` natively, so all three exist at boot.
There is no "add three connections in the UI" step, and nothing to re-create
after a `docker compose down -v`. Confirm:

```bash
docker compose exec airflow-scheduler airflow connections get sep_ingestion
```

---

## 5. Run it

### On the schedule

`0 2 * * *` — 02:00 UTC daily. The DAG ships unpaused. Next fire time:

```bash
docker compose exec airflow-scheduler airflow dags next-execution sep_pipeline_orchestration
```

`catchup=False`: a missed night is not replayed. The sources are cumulative, so
the next run picks up everything anyway; backfilling would just re-ingest the
same declarations.

`max_active_runs=1`: the stages share the `raw_data` and `processed_data`
volumes, so two concurrent runs would race on the same files.

### By hand, from the UI

DAGs → `sep_pipeline_orchestration` → Trigger DAG (the play button).

### By hand, from the CLI (no scheduler involved)

```bash
docker compose exec -e SEP_PIPELINE_AI=false airflow-scheduler airflow dags test sep_pipeline_orchestration 2026-08-26
```

This is the fastest way to prove the wiring works — it runs all three tasks
synchronously and prints each stage's JSON summary. Expect `records_read: 11`
then `records_valid: 8, records_rejected: 2, records_skipped_as_duplicate: 1`
then `records_indexed: 8` — exactly the numbers [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md)
§4 documents for the manual path.

---

## 6. AI on or off

`SEP_PIPELINE_AI` (default `true`) controls whether the DAG appends `?ai=false`
to each stage. It is read once, at DAG-parse time.

| Stage | AI on (default) | `SEP_PIPELINE_AI=false` |
|---|---|---|
| ingest | ~2s | ~1s |
| validate | **~275s** for 11 records | ~2s |
| index | ~100s | ~1s |

CPU inference is ~6.9 tok/s, so the AI path is essentially the entire runtime.
Task `execution_timeout`s are sized for it — validate gets 30 minutes, roughly
6x the measured 11-record time. That is the first number to revisit when a real
ETSI export (thousands of records) starts flowing through
`AI_ENRICHMENT_MAX_RECORDS`.

To flip it, set `SEP_PIPELINE_AI=false` in `.env`, then:

```bash
docker compose up -d airflow-scheduler airflow-webserver
```

---

## 7. Reading a run

Each task logs the stage's own JSON summary, not just "HTTP 200" — that is what
the `response_filter` in the DAG is for. The per-run counts, the rejected
records with their field errors, and the duplicate that was skipped are all
visible in the UI under Grid → (task) → Logs, and stay queryable afterwards.

```bash
docker compose exec airflow-postgres psql -U airflow -d airflow -c "SELECT dag_id, run_id, state, start_date, end_date FROM dag_run ORDER BY start_date DESC LIMIT 10;"
```

This is *additional* observability, not a replacement: `pipeline_runs` and
`audit_log` in the SEP Postgres remain the system of record for what the
pipeline actually did to the data.

---

## 8. Retries and failure behaviour

```python
"retries": 3,
"retry_delay": timedelta(seconds=60),
"retry_exponential_backoff": True,
```

Retries exist for **transient** causes — a Postgres connection blip, Manticore
mid-restart. They do not paper over deterministic failures: `validate`
returning 400 `raw zone is empty` will fail all three attempts, which is
correct, because it means ingestion genuinely produced nothing.

The dependencies are real data dependencies, not just ordering — `validate`
reads what `ingest` wrote to the raw volume, `index` reads what `validate`
wrote to the processed volume. Airflow's default `all_success` trigger rule
therefore does the right thing: a failed upstream leaves the downstream stage
nothing to do, so it is skipped rather than run against stale data.

**An AI layer outage is not a pipeline failure.** Each stage probes the agent
layer once and skips its AI pass if absent, so a downed `ai-agents` produces a
green DAG run reporting `enabled: false` — unchanged from the manual path.

---

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| DAG missing from the UI | Scheduler parses `dags/` every ~30s | Wait 30s, then `airflow dags list-import-errors` |
| `list-import-errors` shows an error | The DAG file has a real bug | Fix `dags/sep_pipeline_dag.py`; no restart needed |
| Webserver stuck `(health: starting)` >2 min | gunicorn plus provider discovery is genuinely slow on first boot | `docker compose logs -f airflow-webserver`, wait for `Listening at` |
| Webserver crash-loops, `PermissionError: [Errno 13] .../logs/scheduler` | `AIRFLOW_HOME` overridden to a path the image does not own | Do not set `AIRFLOW_HOME`; leave it at `/opt/airflow`. See P4_IMPLEMENTATION_SUMMARY.md §2 |
| Task fails, log says `Connection ... not defined` | `AIRFLOW_CONN_*` missing from the service env | `docker compose up -d airflow-scheduler`, verify with `airflow connections get sep_ingestion` |
| Task fails, 400 `raw zone is empty` | Upstream produced nothing | Not an Airflow fault — read the `ingest` task log |
| `validate` times out | Full AI pass over a large batch | Raise its `execution_timeout`, or set `SEP_PIPELINE_AI=false` |
| Port 8081 already allocated | Conflict with local tooling | Remap the left side of `ports:` on `airflow-webserver` |

### Full Airflow reset (leaves the SEP pipeline untouched)

```bash
docker compose down airflow-webserver airflow-scheduler airflow-init airflow-postgres
```
```bash
docker volume rm sep-pipeline_airflow_pg_data sep-pipeline_airflow_logs sep-pipeline_airflow_plugins
```
```bash
docker compose up -d airflow-webserver airflow-scheduler
```

### Remove Airflow entirely

Delete the four `airflow-*` services and three `airflow_*` volumes from
`docker-compose.yml`. Nothing else references them — the pipeline returns to
being driven by hand, exactly as `flow.md` §3 describes.

---

## 10. What this does not do

Being explicit, in the spirit of DEMO_RUNBOOK.md §8:

1. **No alerting.** A failed run is visible in the UI and in `docker compose
   logs`; nothing emails or pages anyone. That is P7 (monitoring).
2. **No new data.** The DAG schedules the *existing* ingestion, which still
   reads bundled fixtures plus whatever ETSI CSV is sitting in `ETSI_CSV_PATH`.
   A nightly run over unchanged fixtures re-ingests the same 11 records. Live
   source fetching is P5.
3. **LocalExecutor, single scheduler.** Fine for one DAG on one box; not an HA
   deployment.
4. **Demo credentials.** `admin`/`admin` plus a hardcoded default
   `AIRFLOW__WEBSERVER__SECRET_KEY`, the same caveat as `sep_user`/`sep_pass`.
   Change both before this is reachable from anywhere but your machine.
