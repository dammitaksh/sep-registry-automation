# P4 — pipeline orchestration: what was built and why

**Closes:** P4 from the 2026-08-26 technical audit ("no orchestration between
stages", ranked CRITICAL).
**Status:** done and verified end-to-end on 2026-08-26.
**Operating guide:** [AIRFLOW_SETUP.md](AIRFLOW_SETUP.md). This file is the
decision record — it belongs to the same family as [decisions.md](decisions.md).

---

## 1. The problem

`flow.md` §3 stated it plainly: *"there is no cron, no message queue, no
orchestrator calling one stage from the next."* Three curl commands, in order,
by hand, every single run. That blocked scheduled runs, made a nightly refresh
impossible, and left no run history beyond the `pipeline_runs` table.

## 2. Two bugs found by actually running it

Both were in the first cut of this work. Recording them because both were the
kind that look fine in review and only surface on boot.

### 2.1 `AIRFLOW_HOME=/airflow` — webserver crash-looped

The first version set a custom `AIRFLOW_HOME=/airflow` and mounted the volumes
at `/airflow/{dags,logs,plugins}`. That path does not exist in the image, so
Docker created it — owned by `root`. The container runs as UID 50000. First
write to the log directory died:

```
PermissionError: [Errno 13] Permission denied: '/airflow/logs/scheduler'
ValueError: Unable to configure handler 'processor'
```

The tempting fix is an init container running as root that `chown -R`s the
volumes. That is the workaround the internet reaches for, and it treats the
symptom. The actual cause was choosing a home directory the image had never
heard of.

**Fix:** leave `AIRFLOW_HOME` at the image default `/opt/airflow` and mount
under it. Docker seeds an empty named volume from the image's content at that
path, *ownership included* — and the image already ships `/opt/airflow/logs`
owned by the airflow user. No root, no chown, no init hack.

This is why `.env.example` now carries an explicit comment telling you **not**
to set `AIRFLOW_HOME`. It is a footgun that fails 90 seconds after boot, far
from its cause.

### 2.2 The DAG could never have parsed

```python
from airflow.operators.http import SimpleHttpOperator   # Airflow 1.x
```

That module does not exist in Airflow 2.x. The correct path is
`airflow.providers.http.operators.http`. The first version would have shown up
as an import error in the UI and never run — and I had described it as
"complete" without ever having Airflow parse it. Both are now verified:

```bash
$ airflow dags list-import-errors
No data found
```

**Process note:** the first commit for this work claimed P4 was complete while
the webserver was crash-looping and the DAG had never parsed. That was wrong,
and this document exists partly to correct the record.

## 3. What shipped

| Component | Where | Purpose |
|---|---|---|
| `airflow-postgres` | `docker-compose.yml` | Metadata DB, host port 5433 (5432 is the SEP registry) |
| `airflow-init` | `docker-compose.yml` | One-shot: `db migrate` + create admin, exits 0 |
| `airflow-webserver` | `docker-compose.yml` | UI + REST API, host port 8081 |
| `airflow-scheduler` | `docker-compose.yml` | Parses `dags/`, triggers runs |
| `sep_pipeline_orchestration` | `dags/sep_pipeline_dag.py` | The 3-task DAG |

Volumes: `airflow_pg_data`, `airflow_logs`, `airflow_plugins`.

**No pipeline service was modified.** The DAG calls the same public HTTP
endpoints a human calls, so every stage remains independently runnable (FR-26)
and DEMO_RUNBOOK.md's manual path still works verbatim.

## 4. Design decisions

**Airflow over cron.** Cron would have been three lines. It gives no run
history, no per-stage retry, no visibility into which stage failed and why, and
no place to read the counts afterwards. The audit ranked this CRITICAL
specifically because operators need to see what happened; Airflow's task logs
and `dag_run` table answer that, cron does not.

**Connections as `AIRFLOW_CONN_*` env vars, not UI setup.** Airflow resolves
those natively. Putting them in `docker-compose.yml` means the three
connections exist at boot, survive `down -v`, and are reviewable in the diff —
rather than being click-ops that every new developer has to repeat and that
nothing version-controls.

**`catchup=False`.** The sources are cumulative; replaying a missed night would
re-ingest the same declarations for no gain.

**`max_active_runs=1`.** The stages share the `raw_data` and `processed_data`
volumes. Two concurrent runs would race on the same files.

**Retries are for transient faults only.** Three attempts, 60s, exponential.
A deterministic 400 (`raw zone is empty`) will correctly burn all three and
fail — that failure is real information, not something to retry away.

**Default `all_success` trigger rule, left alone.** The edges are genuine data
dependencies (validate reads what ingest wrote), so skipping downstream on
upstream failure is exactly right — it prevents indexing stale data.

**`SEP_PIPELINE_AI` switch.** The AI path is ~275s for 11 records on CPU. The
DAG defaults to the full pipeline but can append `?ai=false` to every stage,
matching the per-stage switch that already existed and that
`tests/integration/` already uses.

**Per-task `response_filter` logging the stage summary.** Without it a task log
proves only "HTTP 200". With it, the counts, the rejected records with their
field errors, and the skipped duplicate land in the Airflow log per run.

## 5. Verification

Ran on 2026-08-26 against the live stack:

```bash
docker compose exec -e SEP_PIPELINE_AI=false airflow-scheduler airflow dags test sep_pipeline_orchestration 2026-08-26
```

| Check | Result |
|---|---|
| `airflow-init` | `Exited (0)`, DB migrated, admin created |
| All three containers | `healthy` |
| `/health` | `metadatabase: healthy`, `scheduler: healthy` |
| `airflow dags list-import-errors` | `No data found` |
| `airflow connections get sep_ingestion` | `http://ingestion:8001` |
| DAG run | `state=success`, all 3 tasks SUCCESS |
| ingest | `records_read: 11, records_written: 11` |
| validate | `records_valid: 8, records_rejected: 2, records_skipped_as_duplicate: 1` |
| index | `records_indexed: 8` |

Those counts match DEMO_RUNBOOK.md §4 for the manual path exactly — the
orchestrated run and the hand-driven run produce identical results, which was
the point.

## 6. Honest limits

1. **No alerting.** A failed run is visible in the UI; nothing pages anyone.
   That is P7.
2. **Scheduling existing ingestion does not create new data.** Ingestion still
   reads bundled fixtures plus whatever is in `ETSI_CSV_PATH`. Until P5 lands,
   a nightly run re-ingests the same 11 records. Real value arrives when the
   scheduled run has something new to fetch.
3. **Not tested against a scale batch.** Verified on 11 fixture records. The
   30-minute `validate` timeout is a projection from measured per-record cost,
   not an observation at scale.
4. **LocalExecutor, single scheduler, demo credentials.** Fine for one DAG on
   one box; not an HA or production-hardened deployment.
5. **The scheduled 02:00 firing has not yet been observed.** The DAG is
   unpaused and `next-execution` reports correctly; a real overnight trigger
   is still unproven.

## 7. Next

**P5 — live ETSI connector.** That is what makes the schedule worth having: an
automated fetch from ipr.etsi.org so each nightly run has genuinely new
declarations to process, rather than re-reading a static CSV.
