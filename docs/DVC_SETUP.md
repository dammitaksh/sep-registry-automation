# DVC Dataset Versioning — Setup and Operations

Closes **FR-20** (version all datasets using DVC) and **NFR-02** (dataset
versions tracked alongside Git commit hashes).

Before this, DVC was initialised but inert: the remote was the literal
placeholder `s3://your-bucket/path`, there was no `dvc.yaml`, there were zero
stages, and the CI step ran `dvc repro || echo "No DVC pipeline stages defined
yet"` — which passed by doing nothing. No dataset had ever been versioned.

---

## 1. What is versioned now

| Artefact | Tracked as | Stored where |
|---|---|---|
| `data/raw/` — one JSON per ingested declaration | DVC stage output | DVC cache → S3 remote |
| `data/processed/` — validated, derived, enriched records | DVC stage output | DVC cache → S3 remote |
| `metrics/{ingest,validate,index}.json` — per-stage record counts | DVC metric, `cache: false` | **Committed to git** |
| `dvc.lock` — content hashes of every dep, param, and out | — | **Committed to git** |
| The Manticore index | *not versioned* | Rebuildable from `data/processed` |

The point of `dvc.lock` being in git: a commit hash now pins an exact dataset
version. `git checkout <sha> && dvc checkout` restores the data that commit was
built against.

---

## 2. Architecture — why there is a snapshot step

DVC runs on the host and versions host files. The pipeline's two data zones are
**Docker named volumes** mounted at `/app/data/raw` and `/app/data/processed`
inside the containers, not host directories.

Converting them to bind mounts was the obvious alternative and was rejected:
every service Dockerfile pre-creates and `chown`s its data directories so the
non-root `appuser` (UID 1000) can write to them, and a bind mount hands that
ownership back to the host UID on Linux, breaking every service.

So each DVC stage does two things:

1. **Drives the real HTTP endpoint** — the exact same call a human or the
   Airflow DAG makes. The services are untouched and stay independently
   runnable (FR-26).
2. **Snapshots the resulting zone** out of the container onto the host with
   `docker compose cp`, into a directory DVC tracks as a stage output.

The destination is deleted before each copy rather than merged into, so the
output is a snapshot of *this* run, not a union of every run so far.

```mermaid
flowchart LR
  FIX["services/ingestion/fixtures<br/>(DVC dep)"] --> S1
  S1["stage: ingest<br/>POST :8001/ingest"] --> RAWC[("container volume<br/>/app/data/raw")]
  RAWC -->|docker compose cp| RAW["data/raw<br/>(DVC out)"]
  RAW --> S2["stage: validate<br/>POST :8002/validate"]
  S2 --> PROCC[("container volume<br/>/app/data/processed")]
  PROCC -->|docker compose cp| PROC["data/processed<br/>(DVC out)"]
  PROC --> S3["stage: index<br/>POST :8003/index"]
  S3 --> MAN[("Manticore index<br/>not versioned - rebuildable")]
  RAW -.push.-> S3R[("S3: s3://sep-pipeline-raw-1102/dvc")]
  PROC -.push.-> S3R
```

### The bind mount that had to be added

`services/ingestion/fixtures` is a DVC dependency of the `ingest` stage, but the
fixtures are also `COPY`d into the ingestion image at build time. Without a
mount those two drift: editing a fixture invalidates the DVC stage and re-runs
it, while the container goes on serving the stale fixtures baked in at build
time — **producing an identical output under a new dataset version.**

This was observed live during setup: adding a row to the CSV made DVC re-run
`ingest`, which still read 11 records.

`docker-compose.yml` now mounts the host fixtures read-only over the image's
copy, the same pattern already used for `./docs` on the `validation` service:

```yaml
- ./services/ingestion/fixtures:/app/fixtures:ro
```

After that change the same test produced 12 records read, 9 valid, 9 indexed.

---

## 3. One-time setup

DVC needs the S3 backend, which is not part of base DVC:

```bash
pip install "dvc==3.67.1" "dvc-s3"
```

The remote is already configured in the committed `.dvc/config` and points at
the same bucket ingestion already archives to, under a separate `dvc/` prefix so
the two never collide:

```
url    = s3://sep-pipeline-raw-1102/dvc
region = ap-south-1
```

**Credentials are deliberately not stored in any DVC file.** `.env` is the single
source of truth; export from it before any command that touches the remote:

```bash
set -a && eval "$(grep -E '^AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|DEFAULT_REGION)=' .env | sed 's/\r$//')" && set +a
```

If you would rather have DVC hold them, `dvc remote modify --local storage
access_key_id ...` writes to `.dvc/config.local`, which is gitignored. Exporting
from `.env` avoids a second copy of the secret on disk.

---

## 4. Daily operations

The Docker stack must be running — the stages drive it over HTTP.

```bash
docker compose up -d

dvc repro           # run whatever is stale, skip whatever is not
dvc repro --force   # re-run everything regardless
dvc status          # what changed since the last run
dvc dag             # the stage graph
dvc metrics show    # record counts for the current dataset version
dvc push            # upload this version to S3   (needs the exported creds)
dvc pull            # fetch a version from S3     (needs the exported creds)
```

### Producing a new dataset version

```bash
# 1. change an input — edit a fixture, or drop in a real ETSI ISLD-export.csv
cp ~/Downloads/ISLD-export.csv services/ingestion/fixtures/etsi_csv/

# 2. reproduce. DVC re-runs only what the change actually invalidated.
dvc repro

# 3. see what moved
dvc metrics diff

# 4. pin the version to a commit, then upload the data
git add dvc.lock metrics/ data/.gitignore
git commit -m "data: ingest 2026-08 ETSI ISLD export"
dvc push
```

### Restoring an earlier dataset version

```bash
git checkout <commit-sha>
dvc checkout          # restores data/raw and data/processed from cache/S3
```

---

## 5. Parameters

`params.yaml` is tracked by DVC. Changing a value invalidates the stages that
declare it and forces a re-run — which is the intended behaviour: a dataset
produced with `ai=true` is not the same dataset as one produced with
`ai=false`.

`pipeline.ai` defaults to **false**, deliberately. A versioned dataset should be
reproducible, and the AI pass is not: `qwen2.5:3b` is an unpinned tag and
generation is not reproducible even at `temperature=0`. Run with `ai=true` when
you want AI enrichment, and treat the result as a snapshot of one particular
model run rather than something re-derivable. (Pinning the model digest is a
tracked gap — see the gap analysis, item 26.)

---

## 6. Verified behaviour

Confirmed end to end against the live stack on 30 August 2026:

| Check | Result |
|---|---|
| `dvc dag` renders the three-stage graph | ingest → validate → index |
| Full `dvc repro` from cold | 11 read → 11 written → 8 valid / 2 rejected / 1 duplicate / 4 over-declarations → 8 indexed |
| Second `dvc repro` with nothing changed | all three stages skipped, "Data and pipelines are up to date" |
| Fixture edited (one CSV row added) | `dvc status` reported `modified: services/ingestion/fixtures`; repro produced 12 read / 9 valid / 9 indexed |
| Fixture reverted | back to 11 / 8 / 8 |
| `dvc push` | 21 files uploaded to S3 |
| `dvc status --cloud` | "Cache and remote 'storage' are in sync" |

---

## 7. Known limitation: the raw zone is append-only

Found while testing the above, and it is a **pre-existing pipeline behaviour,
not something DVC introduced**.

`POST /ingest` writes one JSON file per source record and never removes files
that are no longer in the source. So deleting a declaration upstream does not
delete it from the pipeline: it stays in `/app/data/raw` forever and keeps being
validated, persisted, and indexed on every subsequent run.

During the fixture test above, reverting the CSV left `ETSI-88206.json` behind
in the raw zone, and validation went on reading 12 records from an 11-record
source. It had to be removed by hand from the raw zone, the processed zone,
PostgreSQL, and Manticore.

Workarounds today:

```bash
# full rebuild of the raw zone
docker compose exec ingestion sh -c 'rm -f /app/data/raw/*.json'
dvc repro --force
```

A proper fix is a `?clean=true` option on `POST /ingest`, or a reconciliation
pass that removes raw records absent from the current source set. Neither
exists yet.
