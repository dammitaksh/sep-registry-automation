#!/usr/bin/env python3
"""Drive one SEP pipeline stage, then snapshot its output zone onto the host.

    python scripts/run_stage.py {ingest|validate|index}

Why this exists
---------------
DVC runs on the host and versions host files. The pipeline's two data zones do
not live on the host -- they are Docker *named volumes* mounted at
/app/data/raw and /app/data/processed inside the containers.

Converting those to bind mounts was the obvious alternative and was rejected:
every service Dockerfile pre-creates and chowns its data directories so the
non-root appuser (UID 1000) can write to them, and a bind mount would hand that
ownership back to the host's UID on Linux and break every service. So instead
each stage runs the real HTTP endpoint -- exactly the call a human or Airflow
would make -- and then copies the resulting zone out of the container into a
host directory that DVC tracks as a stage output.

That keeps one source of truth: the pipeline is still driven by its own HTTP
API, the services are untouched, and DVC versions what actually came out.

Each stage also writes a small flat JSON of scalars to metrics/<stage>.json.
Those are declared `cache: false` in dvc.yaml, so they are committed to git and
`dvc metrics diff` can show what changed between two dataset versions.

Exits non-zero on any failure so `dvc repro` fails loudly rather than
committing a half-built dataset version.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# stage -> (endpoint, compose service holding the output zone, container path,
#           host path DVC tracks, params key for the timeout)
STAGES = {
    "ingest": {
        "endpoint": "/ingest",
        "url_param": "ingestion_url",
        "timeout_param": "ingest_timeout",
        "service": "ingestion",
        "container_path": "/app/data/raw",
        "host_path": "data/raw",
        # Flat scalars only -- `dvc metrics show` renders a table, not a tree.
        "metrics": [
            "records_read",
            "records_written",
            "records_failed",
            "records_archived_to_s3",
        ],
    },
    "validate": {
        "endpoint": "/validate",
        "url_param": "validation_url",
        "timeout_param": "validate_timeout",
        "service": "validation",
        "container_path": "/app/data/processed",
        "host_path": "data/processed",
        "metrics": [
            "records_read",
            "records_valid",
            "records_rejected",
            "records_skipped_as_duplicate",
            "overdeclarations_flagged",
            "postgres_upserted",
        ],
    },
    "index": {
        "endpoint": "/index",
        "url_param": "indexing_url",
        "timeout_param": "index_timeout",
        # The index lives inside Manticore, not on a filesystem, so this stage
        # has no `outs` -- only metrics. dvc.yaml reflects that.
        "service": None,
        "container_path": None,
        "host_path": None,
        "metrics": ["records_read", "records_indexed", "records_failed"],
    },
}


def load_params() -> dict:
    """Read params.yaml without taking a YAML dependency.

    params.yaml is a fixed two-level file we own; a 20-line reader beats adding
    PyYAML to a script whose only job is to shell out to curl-equivalents.
    """
    params: dict = {}
    path = REPO_ROOT / "params.yaml"
    if not path.exists():
        sys.exit(f"[run_stage] missing {path}")

    section = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        if not line.startswith((" ", "\t")):
            section = stripped.rstrip(":").strip()
            params[section] = {}
            continue
        if section and ":" in stripped:
            key, _, raw = stripped.strip().partition(":")
            raw = raw.strip()
            if raw.lower() in ("true", "false"):
                value: object = raw.lower() == "true"
            elif raw.isdigit():
                value = int(raw)
            else:
                value = raw.strip("\"'")
            params[section][key.strip()] = value
    return params.get("pipeline", {})


def post(url: str, timeout: int) -> dict:
    """POST with no body and return the parsed JSON. Fails the stage on anything else."""
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:800]
        sys.exit(f"[run_stage] {url} -> HTTP {exc.code}\n{body}")
    except urllib.error.URLError as exc:
        sys.exit(
            f"[run_stage] cannot reach {url}: {exc.reason}\n"
            "            Is the stack up?  docker compose up -d"
        )
    except TimeoutError:
        sys.exit(f"[run_stage] {url} exceeded {timeout}s")


def snapshot(service: str, container_path: str, host_path: str) -> int:
    """Replace the host directory with a fresh copy of the container's zone.

    The destination is deleted first rather than copied over: `docker compose
    cp` merges into an existing directory, which would leave records from a
    previous run behind and make the DVC output a union of runs instead of a
    snapshot of this one.
    """
    destination = REPO_ROOT / host_path
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        ["docker", "compose", "cp", f"{service}:{container_path}", str(destination)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        sys.exit(f"[run_stage] docker compose cp failed:\n{result.stderr.strip()}")

    return len(list(destination.glob("*.json")))


def write_metrics(stage: str, summary: dict, keys: list[str]) -> None:
    metrics_dir = REPO_ROOT / "metrics"
    metrics_dir.mkdir(parents=True, exist_ok=True)
    payload = {key: summary.get(key, 0) for key in keys}
    # run_id is not a metric but it is the thread back to pipeline_runs and the
    # JSONL audit files, so a committed metrics file that carries it makes any
    # dataset version traceable to the exact execution that produced it.
    payload["run_id"] = summary.get("run_id", "")
    (metrics_dir / f"{stage}.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in STAGES:
        sys.exit(f"usage: run_stage.py {{{'|'.join(STAGES)}}}")

    stage = sys.argv[1]
    config = STAGES[stage]
    params = load_params()

    base = str(params.get(config["url_param"], "")).rstrip("/")
    if not base:
        sys.exit(f"[run_stage] params.yaml has no pipeline.{config['url_param']}")

    ai_flag = "true" if params.get("ai", False) else "false"
    timeout = int(params.get(config["timeout_param"], 600))
    url = f"{base}{config['endpoint']}?ai={ai_flag}"

    print(f"[run_stage] {stage}: POST {url}", flush=True)
    summary = post(url, timeout)
    print(f"[run_stage] {stage}: run_id={summary.get('run_id')}", flush=True)

    if config["service"]:
        count = snapshot(config["service"], config["container_path"], config["host_path"])
        print(f"[run_stage] {stage}: snapshotted {count} records -> {config['host_path']}", flush=True)

    write_metrics(stage, summary, config["metrics"])
    for key in config["metrics"]:
        print(f"[run_stage]   {key} = {summary.get(key)}", flush=True)


if __name__ == "__main__":
    main()
