# Deployment — Kubernetes

Closes **D9** (images pushed to a registry), **D10** (deployment + rollback),
**FR-24** (push to main triggers the pipeline), **FR-25** (…→ deploy), and the
brief's *Containers & orchestration: Docker, Kubernetes, Helm*.

Before this, CI ran tests and built one throwaway root image. Nothing was ever
pushed to a registry, nothing was ever deployed, and the entire system had only
run on `localhost`.

---

## 1. What now exists

| Piece | Where | What it does |
|---|---|---|
| Image publishing | `.github/workflows/pipeline.yml` → `publish-images` | Builds all 5 service images and pushes to GHCR on every push to `main`, tagged with the commit SHA **and** `latest` |
| Helm chart | `deploy/helm/sep-pipeline/` | The full stack as 25 Kubernetes resources |
| Chart validation | → `helm-lint` | `helm lint`, render, and strict schema validation against the real Kubernetes API |
| Copy-drift guards | → `drift-check` | Fails the build if the four `ai_agents.py` copies or the two chart file copies diverge |
| Pipeline on push | → `pipeline-run` | Brings the stack up, runs `dvc repro`, publishes a dataset version to S3 |
| Deploy | → `deploy` | `helm upgrade --install --atomic`, pinned to the commit SHA |
| Rollback | `helm rollback` | Built in — see §6 |
| Airflow | `deploy/airflow-values.yaml` | Values for the official Apache Airflow chart |

**The SHA tag is the point.** `latest` tells you nothing about what is running;
CD pins `image.tag` to the commit SHA, which is what makes a rollback restore a
known set of binaries rather than whatever `latest` points at today.

---

## 2. The one real portability constraint: ReadWriteMany

The pipeline stages share filesystems:

```
ingestion  --writes-->  /app/data/raw        --reads-->  validation
validation --writes-->  /app/data/processed  --reads-->  indexing
```

Under Compose those were named volumes mounted into several containers, which
is free. Under Kubernetes it requires **ReadWriteMany** PersistentVolumeClaims,
and most default StorageClasses only offer ReadWriteOnce.

So `persistence.shared.accessMode` defaults to `ReadWriteMany` and you must
point `persistence.shared.storageClass` at a class that can honour it — NFS,
CephFS, AWS EFS, Azure Files, or Longhorn.

On a **single-node** cluster (Docker Desktop, k3s, minikube) `ReadWriteOnce`
happens to work, because every pod lands on the same node:

```bash
--set persistence.shared.accessMode=ReadWriteOnce
```

It will break silently the moment the cluster has a second schedulable node,
which is why it is not the default. `NOTES.txt` prints a warning when you
override it.

---

## 3. Install

```bash
# 1. Namespace
kubectl create namespace sep

# 2. Credentials — create the Secret out of band. Preferred over --set, because
#    values passed with --set are readable via `helm get values`.
kubectl -n sep create secret generic sep-secrets \
  --from-literal=POSTGRES_USER=sep_user \
  --from-literal=POSTGRES_PASSWORD="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')" \
  --from-literal=POSTGRES_DB=sep_registry \
  --from-literal=API_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  --from-literal=AWS_ACCESS_KEY_ID='' \
  --from-literal=AWS_SECRET_ACCESS_KEY=''

# 3. Install, pinned to a specific build
helm upgrade --install sep deploy/helm/sep-pipeline \
  --namespace sep \
  --set secrets.existingSecret=sep-secrets \
  --set image.repository=ghcr.io/dammitaksh \
  --set image.tag=<commit-sha> \
  --set persistence.shared.storageClass=<your-RWX-class> \
  --atomic --timeout 20m
```

If the GHCR packages are private:

```bash
kubectl -n sep create secret docker-registry ghcr \
  --docker-server=ghcr.io --docker-username=<user> --docker-password=<PAT>
helm upgrade ... --set imagePullSecrets[0].name=ghcr
```

### First install takes ~10 minutes

`ai-agents` stays in `Init` until the model-pull Job finishes downloading
~2.2 GB. That is expected, not a failure:

```bash
kubectl -n sep get pods -w
kubectl -n sep logs -f job/sep-sep-pipeline-ollama-models
```

---

## 4. How boot ordering works

Compose expressed it with `depends_on: condition: service_healthy`. Kubernetes
has no equivalent, so the chart uses **init containers that block until the
dependency answers** (`sep.waitContainer` in `_helpers.tpl`):

| Service | Waits for |
|---|---|
| `ingestion` | postgres TCP |
| `validation` | postgres TCP, ingestion `/health` |
| `indexing` | postgres TCP, manticore TCP, validation `/health` |
| `api` | postgres TCP, manticore TCP |
| `ai-agents` | **the models themselves**, not just Ollama |

That last one matters: `ai-agents` runs an Ollama smoke test at boot and
`exit(1)`s when a required model is absent. Without the init container the pod
crash-loops until the pull Job finishes — which looks like a failure and is not.

---

## 5. What is deliberately NOT exposed

Only `api` (port 8000) is reachable from outside the cluster, and only if you
enable the Ingress. Everything else is `ClusterIP`.

**The pipeline control-plane services have no authentication at all.** Anyone
who can reach `:8001` can trigger an ingest; anyone who can reach `:8004` can
make unbounded LLM calls. Not exposing them is the Kubernetes equivalent of not
publishing those ports to the host under Compose. `api` is the only service
with an auth gate (NFR-07, `X-API-Key` on every data route) and the only one
that is read-only by construction.

To drive the pipeline, port-forward or run a pod inside the cluster — see
`NOTES.txt`, printed after every install.

---

## 6. Rollback  (NFR-11)

Two mechanisms, both real:

**Automatic.** The deploy job passes `--atomic`. If any pod fails to become
ready inside the timeout, Helm reverts the release to the previous revision by
itself. A bad deploy self-heals.

**Manual.** Because `image.tag` is pinned to a commit SHA, a rollback restores
an exact set of binaries:

```bash
helm -n sep history sep
helm -n sep rollback sep <REVISION>
helm -n sep status sep
```

### What rollback does *not* cover

`helm rollback` reverts **workloads**, not **data**. It will not undo a
PostgreSQL schema migration and it will not restore deleted rows. Two things
are still missing and are tracked as gap #4:

- automated `pg_dump` backups with a *tested* restore procedure
- a documented forward-and-back migration path for `db/init.sql` changes

Note that `db/init.sql` runs **only on first boot**, when the data directory is
empty — under Kubernetes exactly as under Compose. Editing it does not migrate
an existing database.

The Manticore index is different: it is fully rebuildable with
`POST /index`, so it needs a documented rebuild rather than a backup.

---

## 7. Airflow

Not packaged in this chart, on purpose. Airflow on Kubernetes is a genuinely
hard thing to get right and Apache maintains a chart that already does it;
re-implementing it here would be a worse copy of a solved problem, and it would
drift.

```bash
helm repo add apache-airflow https://airflow.apache.org
helm upgrade --install airflow apache-airflow/airflow \
  --namespace sep -f deploy/airflow-values.yaml
```

The DAG is unchanged. `deploy/airflow-values.yaml` uses git-sync to pull
`dags/` from the repo and injects the three `AIRFLOW_CONN_*` variables so the
connections exist at boot with no manual UI step — the same trick
`docker-compose.yml` uses.

**Change the default credentials before any real deploy.** The chart ships
`admin`/`admin` and a well-known Fernet key.

---

## 8. Verified

Confirmed on 30 August 2026, without a cluster:

| Check | Result |
|---|---|
| `helm lint` | 1 chart linted, 0 failed |
| `helm template` | 25 resources rendered |
| `kubeconform -strict -kubernetes-version 1.29.0` | **25 valid, 0 invalid, 0 errors** |
| Secret guards | chart correctly refuses to render with no credentials |
| `DATABASE_URL` | assembled at runtime via `$(VAR)` expansion — the password never appears in a ConfigMap or in `helm get values` |
| Image refs | `ghcr.io/dammitaksh/sep-<service>:<tag>`, all five |
| Init-container tooling | `curlimages/curl:8.10.1` confirmed to carry `nc`, `grep`, and `curl` |
| Drift guards | all four `ai_agents.py` copies identical; both chart file copies in sync |
| Workflow | parses; 12 jobs with a correct dependency graph |

**Not verified:** an actual `helm install` against a real cluster, because none
exists yet. Everything above is static validation. The first real install will
surface storage-class and image-pull issues that no amount of templating checks
can predict — budget an afternoon for it.

---

## 9. Repository secrets you need to add

The `deploy` and `pipeline-run` jobs are no-ops until these exist. Both skip
cleanly rather than failing, so CI stays green today.

| Secret | Used by | Purpose |
|---|---|---|
| `KUBE_CONFIG` | `deploy` | base64-encoded kubeconfig. `base64 -w0 ~/.kube/config` |
| `AWS_ACCESS_KEY_ID` | `pipeline-run` | `dvc push` of the dataset version |
| `AWS_SECRET_ACCESS_KEY` | `pipeline-run` | as above |

| Variable | Used by | Default |
|---|---|---|
| `K8S_NAMESPACE` | `deploy` | `sep` |
| `RWX_STORAGE_CLASS` | `deploy` | cluster default (see §2) |

`GITHUB_TOKEN` is provided automatically and is all `publish-images` needs.
