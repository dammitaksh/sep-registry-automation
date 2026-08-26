# decisions.md — decision log

Append-only. Newest entry at the top of each section. Every entry states the
decision, the reasoning, and (where relevant) the tradeoff accepted. This log
exists so nobody — including future-Claude — has to reverse-engineer *why*
something is the way it is from the diff alone. See [flow.md](flow.md) for
*what the code does*; this file is for *why it's built that way*.

---

## Session entries

### 2026-08-24 — Ported the AI agent layer to Python/LangChain, then wired it in

**Decision:** Two changes that only make sense together. (1) `services/ai-agents`
was rewritten from TypeScript/Hono/Vercel-AI-SDK to Python/FastAPI/LangChain,
deleting every `.ts` file, `package.json`, and `tsconfig.json` in the repo. (2)
`docs/ai_agent_integration.md`, which had described an integration that did not
exist since the agent layer was written, is now implemented: all four Python
services call the agent layer at the call points that document specifies.

**Why the port, given the "Python for the pipeline, TypeScript for the AI layer"
entry below explicitly justified the split:** that entry's reasoning was
*"there's no equivalently mature Python equivalent for schema-constrained Ollama
decoding"* — and that is simply no longer true. `langchain-ollama`'s
`ChatOllama.with_structured_output(schema, method="json_schema")` uses Ollama's
structured-output API and is the exact functional equivalent of the TS provider's
`structuredOutputs: true`. Once the capability gap closes, the entry's own
"tradeoff accepted" — two runtimes, two dependency ecosystems, two Dockerfile
patterns, and a language boundary across the one integration seam that most
needed crossing — is a cost with nothing left on the other side of the ledger.
That entry is superseded, not contradicted: it was right when it was written.

**What the port preserves exactly:** all 9 endpoint paths, every request and
response field name (including the camelCase `targetRecord` / `candidateRecords`
on the deduplication agent — wire contract, not style), the fallback contract
(`fallback_used`, HTTP 200 on model failure, 400 only on bad input), the JSONL
fallback audit format, the boot-time Ollama smoke test, `GET /config`, and the
`--offline` demo mode. `OLLAMA_HOST` also keeps its historical `/api` suffix so
existing `.env` files stay valid — `agents/shared/llm.py` strips it for the
Python `ollama` client, which appends `/api/...` itself.

**Three bugs found by running the ported agents against live Ollama — two of them
inherited from the TypeScript version, one new:**

1. `metadata-tagging` fell back on a perfectly good answer. The model returned
   `confidence: 95` (meaning 95%) and the `le=1` field constraint rejected it at
   parse time. The constraint never constrained anything: Ollama drops numeric
   bounds when compiling a JSON schema to a GBNF grammar — the same limitation
   already documented for `semantic-search` below — so a bound on a 0-1 field can
   only reject, never steer. `normalize_unit_interval()` (the generalised
   `normalizeScore()`) now rescales and clamps, and the bound lives on the
   response model instead of the model-facing one. Same fix applied to
   `over-declaration.confidence_score`. The TypeScript version had this latent bug
   on both fields; it only ever showed up as an unexplained fallback.
2. `semantic-search` returned a patent that does not exist. Given a two-candidate
   shortlist, `qwen2.5:3b` returned three results, inventing `DEC-2026-0003` /
   `EP412345B1`. Nothing filtered it, so a fabricated declaration_id would have
   been served as a registry search hit. Re-ranked ids are now checked against the
   shortlist that was actually sent, and the patent number is taken from the
   input record rather than from the model. `smart-ranking` got the same guard.
3. A near-duplicate finding could name the record itself. Found by a test, not
   live. Same class as (2): a model-supplied id used without checking.
4. **The integration itself wrote a corrupt external identifier.** Found by
   deliberately feeding the live pipeline a record with schema gaps to prove the
   gap-filling path end to end — which worked (`technology_generation: "5G"` and
   `release_version: "Release 16"` both correctly inferred where the rules had
   nothing) — except it also wrote `patent_family_id: "TS 38.321"`. That is the
   specification number, not a family id. `patent_family_id` is an EPO INPADOC
   id (`docs/data_schema.md`): a foreign key into a database the model has never
   seen, not a property of the declaration text. `validation` no longer fills it
   from any agent, and a test pins that. This is the sharpest illustration of
   why the gap-filling rule is "fields the text can support", not "fields that
   are empty": a wrong-but-plausible external identifier silently corrupts the
   registry's linkage to real patent databases, and is strictly worse than the
   null it replaced. Filling it properly needs FR-13 (a real EPO OPS lookup).

**Why the integration is best-effort everywhere rather than a hard dependency:**
the pattern already existed in this repo — ingestion's optional S3 archival
(FR-03) is an additional copy that never fails a run. The AI layer gets the same
treatment for a harder reason: `ai-agents` cannot start until ~2.2GB of models
are pulled, so making any pipeline stage `depends_on` it would put a 25-minute
cold start in front of a pipeline that otherwise boots in under a minute, and
would break CI's `integration-tests` job, which deliberately runs the six core
services without ollama. Instead each service probes `GET /health` once per run
and skips its AI pass entirely when the layer is absent. Cost of an absent agent
layer: one 3-second probe per stage, and a run summary saying `reachable: false`.

**Why the agents advise rather than decide — the load-bearing design choice
here.** Every place the AI could have been given authority over data, it wasn't:

- `smart-triggers` returns `full_reindex` / `incremental` / `skip` and `indexing`
  indexes exactly the same records regardless. Honouring `full_reindex` means
  letting a 3B model TRUNCATE the live index; honouring `skip` means letting it
  silently drop a batch a human asked for. What the agent actually adds is a
  written rationale recorded next to every run, and that is worth having on its
  own.
- Enrichment is gap-filling only. An agent is called where `derive_fields()` left
  a field empty, never where it produced a value. The derivation rules are
  auditable and reproducible; the model is neither. Where they would disagree,
  the model is simply never asked.
- The over-declaration and near-duplicate agents report into the run summary and
  the audit log. `is_overdeclaration` stays owned by `flag_overdeclarations()`,
  and dropping a record stays owned by `deduplicate()`.

**Tradeoff accepted:** `POST /validate` can now take minutes instead of seconds
when enrichment has work to do, because CPU inference is 30-150s per generation
call. Three mitigations, all documented in `.env.example`:
`AI_ENRICHMENT_MAX_RECORDS` (25) and `AI_DEDUP_MAX_CANDIDATES` (10) bound the
work; `POST /validate?ai=false` forces a fast deterministic run; and the pass
only fires on records with actual gaps, which on the bundled fixtures is most of
them but on a well-formed export is few.

**How to apply:** anything new calling the agent layer goes through the service's
`ai_agents.py` (`ai_enabled()` → `agents_reachable()` → `call_agent()`), treats
`None` and `fallback_used: true` as "no answer", and reports what happened in the
stage's own response. That file is duplicated verbatim in all four services —
each builds from its own Docker context, the same reason `audit()` and
`record_run()` are duplicated. Change one, change all four.

**Verified:** 204 offline tests — 32 agent-layer, 81 validation (12 new), 43 api
(9 new), 14 indexing (a suite that did not exist before — indexing was the last
Python service without one), 34 ingestion — plus 22 live integration tests (up
from 18; the 4 new ones prove on a real stack that turning the AI layer off
leaves the pipeline behaving exactly as before). Live-verified against the
running stack at every call point: real inference from every agent class, a real
drift analysis against a genuine `pipeline_runs` baseline, gap-filling writing
`technology_generation` and `release_version` where the rules had nothing, a
real smart-triggers rationale that changed nothing, and AI re-ranking through
`api` in 120s with no hallucinated ids reaching the response.

### 2026-08-17 — D6: validation unit test suite (previously zero)

**Decision:** New `services/validation/tests/` (`conftest.py` +
`test_validation.py`, 69 tests) built from scratch, since none existed. The
user asked specifically for two things beyond baseline coverage: explicit
verification that dedup and over-declaration detection don't produce
false positives, and that both real source formats behave identically. Both
got their own dedicated coverage rather than being folded into generic
happy-path tests.

**Why dedup's false-positive tests exist as their own explicit block:**
`deduplicate()`'s composite key is `(patent_number, specification_number)` —
easy to write a test suite that only proves the *true positive* (exact match
→ deduped) and never proves the *true negative* (a near-miss that shares
only one field must NOT collide). Both matter equally: a false positive
here silently drops a real, distinct declaration. Covered explicitly: same
patent + different spec, different patent + same spec, one record with a
spec and one without, and two completely unrelated records.

**Real edge case found and documented, not silently resolved:** two records
that share a `patent_number` and *both* have `specification_number = None`
collide under the current key logic (`None == None`), even though they might
be legitimately distinct declarations awaiting spec assignment rather than
duplicates of each other.
`test_two_records_both_missing_specification_number_share_the_same_key`
proves this is what the code actually does today. Whether that's correct
behavior or a latent bug is a product decision, not something to "fix" while
writing a test — see "Open questions" below.

**Why over-declaration's false-positive test matters more than it looks:**
`flag_overdeclarations()` correlates on the *derived* `specification_series`
(e.g. `38`), not the literal `specification_number` string. Two records
citing `TS 38.331` and `TS 38.212` for the same patent are **not** an
over-declaration (both series 38) — but a shallow test asserting only "same
patent + different spec string → flagged" would pass even if the
implementation were accidentally comparing raw strings instead of derived
series, since most test fixtures happen to use spec strings from different
series already.
`test_same_patent_same_series_via_different_exact_specs_is_not_flagged`
specifically catches that distinction.

**Why `TestSourceFormatParity` exists as unit tests when
`tests/integration/` already proves this live:** They're not redundant —
they trade coverage for speed and isolation. The integration suite proves
"this works against the real deployed stack today"; these tests prove "this
is guaranteed by the logic itself," run in ~4 seconds with no Docker
dependency, and pinpoint a regression to `deduplicate()` or
`flag_overdeclarations()` directly rather than "something in the pipeline
broke." Both are worth having; neither substitutes for the other. Concretely
covers: JSON-shaped records alone, CSV-shaped records alone, dedup
correlating a JSON-shaped and a CSV-shaped record sharing a composite key,
over-declaration correlating the same pair across series, and a CSV-shaped
record's sparse field set (no `patent_title`/`inventors`/`cpc_codes`/
`family_members`/`release_version`) not breaking anything downstream.

**Verified:** `pytest tests/ -v` in `services/validation` — 69/69 pass, one
real run, no fixes needed. Wired into CI as `validation-tests`.

**How to apply / what's still open:** `services/indexing` is still the only
Python service with zero dedicated unit tests of its own (exercised
indirectly by `tests/integration/`).

---

### 2026-08-17 — D8: real end-to-end integration test suite

**Decision:** New `tests/integration/test_pipeline_e2e.py`, at the repo
root's previously-empty `tests/` directory (the original scaffold's intended
location for exactly this). 18 tests, driven over real HTTP against
`ingestion`/`validation`/`indexing`/`api` while they're actually running,
asserting the same deterministic outcomes `DEMO_RUNBOOK.md` has documented
by hand all session — dedup, over-declaration flagging across both source
formats, field-level rejection, and the query API reflecting all of it.

**Why this is a genuinely different kind of test, not just "more tests":**
Every other suite in this repo (`services/ingestion/tests/`,
`services/api/tests/`) is deliberately offline — mocked DB, closed ports,
`tmp_path` fixtures. That's the right call for unit tests (fast, no
infrastructure dependency, isolates one function's logic), but it means
nothing anywhere actually proves the services work *together* — that
`validation`'s composite-key dedup really does stop a real Postgres UNIQUE
violation, that a record `indexing` writes really is findable through
`api`'s search. D8 is specifically that gap, so mocking anything here would
defeat the point.

**Why this suite doesn't start the Docker stack itself:** `docker
compose up`'s lifecycle (health-gated boot order, `--wait`, teardown) is
already the well-documented, well-tested job of Compose itself and
`DEMO_RUNBOOK.md` — reimplementing "wait for healthy" logic inside a pytest
fixture would just be a worse copy of `docker compose up --wait`. Instead,
`_require_live_stack` (session-scoped, autouse) checks reachability and
skips the whole module cleanly with a clear message if the stack isn't up,
rather than every test individually failing with a confusing connection
error. Verified: pointing `INGESTION_URL` at a closed port produces 18
*skipped*, not 18 failed or errored.

**Why the pipeline run is a session-scoped fixture, not something each test
triggers:** `pipeline_run` calls the real `/ingest`, `/validate`, `/index`
endpoints exactly once per test session (pytest caches session-scoped
fixtures), and every data-dependent test declares it as a dependency. This
matters because these are real, non-idempotent-feeling operations against a
shared live stack — running them once and asserting many things about the
one result is both faster and avoids each test racing a fresh pipeline run
against the others.

**Why the expected counts are hardcoded (11 read, 8 valid, 2 rejected, 1
duplicate, 4 over-declarations, 8 indexed) instead of computed:** These come
from the bundled fixture data, which is fixed and versioned
(`services/ingestion/fixtures/*.json` + `fixtures/etsi_csv/*.csv`).
`POST /ingest` overwrites the same files every run rather than accumulating
(already true and tested — `test_ingest_idempotent` in the ingestion suite),
so re-running this suite against an already-populated stack is deterministic
run over run. Live-verified by re-running the pipeline manually immediately
before writing the assertions, to confirm the exact numbers rather than
guessing from memory of earlier runs this session.

**CI wiring (`integration-tests` job, `.github/workflows/pipeline.yml`):**
Starts only `postgres`, `manticoresearch`, `ingestion`, `validation`,
`indexing`, `api` — `ollama`/`ollama-init`/`ai-agents` are deliberately
excluded, since pulling `qwen2.5:3b` + `nomic-embed-text` would add ~10
minutes to every CI run for behavior this suite doesn't test. Uses
`docker compose up --build -d --wait` (Compose's own built-in
wait-for-healthy, available since v2.17 — this environment runs v2.40.3)
instead of a hand-rolled polling loop. A CI-only `.env` is generated
in-workflow with obviously-fake credentials (`ci_only_not_a_real_secret`) --
no AWS keys, since S3 archival is already designed to no-op without them
(FR-03).

**Honest limit on verification:** I ran the 18 tests locally against the
real, already-running Docker stack (18/18 pass, twice — once normally, once
proving the skip-on-unreachable path) and validated the workflow YAML
parses correctly. I did **not** push this and watch it run inside actual
GitHub Actions — `docker compose up --wait` behavior, artifact/log capture
on failure, and the CI-generated `.env` are unverified in that specific
environment. `docs/DELIVERABLES_AUDIT.md` says so explicitly rather than
claiming a CI run that didn't happen.

**How to apply / what's still open:** `services/validation` and
`services/indexing` still have no dedicated offline unit test suite of
their own (D6's real remaining gap) — this integration suite exercises them
indirectly, which is valuable but not a substitute for isolated unit tests
of `validation`'s field-derivation and dedup logic specifically.

---

### 2026-08-17 — NFR-07: required API key on `services/api`

**Decision:** Every data-returning route on `api` (`/records`,
`/records/{id}`, `/search`) now requires a valid `X-API-Key` header,
enforced by a shared `require_api_key` dependency
(`services/api/main.py`). `GET /health` is deliberately exempt.

**Why `/health` stays open:** Docker polls it every 10s for the container
healthcheck (`services/api/Dockerfile`), and it's also the thing a human
checks first when something's wrong. Requiring a credential for a liveness
check would mean the healthcheck itself needs secret material wired into the
`HEALTHCHECK CMD` -- every other service in this repo already treats
"is the process up" as something that shouldn't need a credential, and this
follows that.

**Why this isn't real RBAC, and why that's an acceptable scope boundary
right now:** NFR-07 as written ("RBAC for registry write access") doesn't
strictly apply -- `api` has no write routes at all (NFR-08). What was
actually broken was simpler: anyone who could reach port 8000 could read the
whole registry, no credential at all. A single shared API key closes that
real gap. Building actual RBAC (roles, per-caller permissions) would need a
user/identity concept that doesn't exist anywhere in this system yet --
that's a bigger decision than an auth header, not a follow-on detail of this
one.

**Why it fails closed (503) when `API_KEY` is unset, rather than trusting
`docker-compose.yml`'s `${API_KEY:?...}` alone:** Same defense-in-depth
reasoning as `get_db_connection()` raising 503 when `DATABASE_URL` is empty
(the pattern already established for NFR-06, `decisions.md` above). If
`main.py` is ever run outside Compose (`python main.py` directly, a
different orchestrator, a future dev script), Compose's required-variable
enforcement doesn't exist to catch a missing key -- the Python-level check
does. An unconfigured key rejects every request rather than silently
skipping the check.

**Why 503 vs. 401 are kept distinct:** "the server isn't configured" and
"you supplied the wrong credential" are different failure modes for a
caller to react to -- retrying with a different key fixes one, not the
other. Conflating them into a single 401 would hide which one actually
happened.

**Why `secrets.compare_digest()` instead of `==`:** Constant-time comparison
against the configured key. Cheap to do correctly, and comparing secrets
with `==` is a textbook timing side-channel -- no reason to accept that risk
for a one-line change.

**Why one shared key via `fastapi.security.APIKeyHeader` instead of rolling
a custom header-parsing dependency:** `APIKeyHeader` is FastAPI's own
standard mechanism for this exact pattern, and using it means the
auto-generated OpenAPI docs at `/docs` correctly show which routes need
auth and provide an "Authorize" button -- a hand-rolled equivalent wouldn't
get that for free.

**Verified:**
- `pytest tests/ -v` in `services/api` — 34/34 pass (26 → 34; new
  `TestApiKeyAuth` class covers: missing key, wrong key, correct key,
  `/health` working both with and without `API_KEY` configured server-side,
  and the fail-closed 503 path). `_build_client()`'s `TestClient` now
  attaches the correct key by default, so none of the 26 pre-existing tests
  needed to change.
- **Live-verified 2026-08-17** against the rebuilt, running `api` container:
  `GET /health` → 200 with no key; `GET /records` with no key → 401; with a
  wrong key → 401; with the real key (read from the local `.env`, not
  printed anywhere) → 200.

**How to apply / what's still open:** One shared key, not per-caller
credentials -- fine for "is this even authenticated at all," not sufficient
if this ever needs to distinguish *which* caller is asking or restrict what
they can see. `DEMO_RUNBOOK.md`'s `api:8000` examples now need
`-H "X-API-Key: $API_KEY"`; updated there.

---

### 2026-08-17 — NFR-06: Postgres credentials required via `.env`, no fallback

**Decision:** `docker-compose.yml` no longer has a default value for
`POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` (or the `DATABASE_URL`
built from them in `ingestion`/`validation`/`indexing`/`api`). It uses
Compose's `${VAR:?error message}` syntax, which is required-with-a-message,
not just required — `${VAR}` alone would have silently substituted an empty
string on a missing `.env` rather than failing, which would *not* have
satisfied "no hardcoded secrets."

**This was the user's explicit choice, not the default I'd have picked.** I
flagged the tradeoff first: a fallback default (matching the AWS/CSV pattern —
optional, zero-setup) vs. a hard requirement (fully closes NFR-06 as written,
but breaks `DEMO_RUNBOOK.md`'s standing "no `.env` file is required" promise
for anyone cloning this repo cold). The user chose the hard requirement. Both
`DEMO_RUNBOOK.md` and `.env.example` are updated to reflect that this is now
a real prerequisite, not an optional nicety.

**Why the credential *value* itself was not rotated:** Postgres only applies
`POSTGRES_PASSWORD` when it initializes an *empty* data directory. The
running `pgdata` volume was already initialized (2026-07-31) with
`sep_pass` — changing the env var without also wiping that volume would have
made every service's `DATABASE_URL` disagree with the actual role password,
breaking every DB-backed endpoint. Wiping it (`docker compose down -v`) is
the "correct" way to rotate it, but that command also destroys
`ollama_cache` (forcing a ~25 minute model re-pull) and every other volume —
a costly, unrequested action I wasn't going to take unilaterally to satisfy a
config hygiene fix. So: same credential value, moved from a committed literal
into a real, gitignored `.env`. Rotating it later is one `ALTER ROLE` command
against the live DB, or a full `down -v` when the cost is acceptable.

**Verified:**
- `docker compose config --quiet` succeeds with `.env` present.
- Hid `.env` (renamed, restored immediately after) and re-ran the same
  command: failed immediately with `error while interpolating
  services.postgres.healthcheck.test.[]: required variable POSTGRES_USER is
  missing a value` — before attempting to start any container. This is the
  actual enforcement mechanism, not just a comment saying it's required.
- `docker compose up -d` applied the change to the live stack. Compose
  recreated only `indexing` (its resolved config actually differed);
  `postgres`, `ingestion`, `validation`, `api` were left untouched because
  their *resolved* `DATABASE_URL` matched what was already running — Compose
  diffs resolved config, not raw YAML text, which is exactly why keeping the
  same credential value avoided an unnecessary restart cascade.
- Post-change: `indexing:8003/stats` still reports all 8 records (no data
  loss from the recreate); `api:8000/health` reports `database: reachable`.
  Confirms the new required-var wiring actually authenticates correctly, not
  just that containers are up.

**How to apply / what's still open:** `.env.example`'s own demo values are
still `sep_user`/`sep_pass` — NFR-06 closes the *mechanism* (no secret in the
versioned compose file), not the *strength* of the demo credential itself.
`docs/DELIVERABLES_AUDIT.md` notes this caveat explicitly rather than
claiming more than what changed.

---

### 2026-08-17 — FR-01: real ETSI ISLD-export.csv parsing

**Decision:** `services/ingestion` now reads two source formats and merges
them: the existing bundled JSON fixtures (`FIXTURES_PATH`, unchanged) and
real ETSI `ISLD-export.csv` files (`ETSI_CSV_PATH`, new). A sample file
(`services/ingestion/fixtures/etsi_csv/ISLD-export-sample.csv`) ships in the
image using ETSI's real, documented column headers, so the demo works
out of the box; a genuine export from ipr.etsi.org can be dropped into the
same directory and will be parsed identically.

**Why I didn't try to automate the download:** I made one read-only fetch
attempt against `https://ipr.etsi.org/` to check for a stable direct-download
URL, and it returned HTTP 403 — bot detection. I stopped there. Working
around bot detection to script a download is explicitly off-limits regardless
of how legitimate the underlying data is (the CSV itself is public,
no-auth — the *site's automated-access posture* is the thing that says no).
The honest scope for FR-01 without doing that is: build a real parser for
their documented format, and let a human get the file the one time a human
has to.

**Why `GD-export.csv` is out of scope, not just unstarted:** FR-01 names both
`ISLD-export.csv` and `GD-export.csv`. `docs/data_sources.md` §1 only
documents ISLD's columns — GD ("General Declaration") covers blanket
FRAND commitments not tied to a specific patent number. `sep_records
.patent_number` is `NOT NULL` (`db/init.sql`) and `SEPRecord.patent_number`
requires `min_length=1` (`services/validation/main.py`) — a GD-style record
has no patent number to put there. Supporting it would mean changing the
schema, which is a bigger decision than this task, not a CSV-parsing detail.
Flagging this as a real boundary rather than silently skipping it.

**Why ingestion merges CSV into the same normalized shape instead of keeping
source formats distinct downstream:** Every stage after ingestion
(`validation`, `indexing`, `api`) already only ever sees the internal JSON
shape written to `RAW_DATA_PATH` — they have no idea whether a given
`{declaration_id}.json` file originated from a fixture or a CSV row, and
they don't need to. This is the same principle the whole pipeline already
follows (`flow.md` §3.2: "validation... makes zero HTTP calls... it just
processes whatever's in the raw zone") — ingestion is the *only* place that
needs to know about source-format differences.

**Field mapping decisions** (`parse_etsi_csv()`, `services/ingestion/main.py`):
- `declaration_id = f"ETSI-{IPRD_ID}"` — prefixed to guarantee no collision
  with the JSON fixtures' `DEC-2026-XXXX` IDs when both sources are ingested
  in the same run (verified live: 6 JSON + 5 CSV records, no collisions).
- `LICD_REC_CONDI_FLAG` (`Y`/`N`) maps to `licensing_terms`: `Y → FRAND`,
  `N → Unknown` — deliberately not `N → Other`. A declarant who didn't make
  the FRAND commitment isn't necessarily offering some *other* named
  licensing scheme; we just don't know what they're offering, which is what
  `Unknown` means in this schema.
- `Reflected Date` is a full ISO datetime in the real export
  (`2024-06-14T09:12:00`) but `publication_date` is a bare `date` column —
  truncated on the `T` rather than passed through, to avoid depending on
  Pydantic's datetime-into-date coercion behavior across versions.
- Row rejection: only a missing `IPRD_ID` (→ no `declaration_id`) causes
  `parse_etsi_csv()` to drop a row. A missing `Patent Number` or `Standard`
  is still emitted — exactly the same rule ingestion already applies to JSON
  fixtures (only a missing `declaration_id` is rejected there too); field-level
  correctness is validation's job for both formats alike. Verified live: the
  sample CSV's `ETSI-88205` row (empty Patent Number) was read and written by
  ingestion, then correctly rejected by validation with the same
  `patent_number: String should have at least 1 character` error the
  JSON-fixture path already produces for `DEC-2026-0005`.
- Extra ETSI-only field `IPRD_REFERENCE` is kept as `_etsi_reference`
  (leading underscore) — `validation/main.py` already strips any key
  starting with `_` before constructing `SEPRecord`
  (`payload = {k: v for k, v in payload.items() if not k.startswith("_")}`),
  so this preserves the extra provenance detail in the raw JSON file for
  audit purposes without touching validation's schema at all.
- Used the stdlib `csv` module, not `pandas`. No other Python service in
  this repo has a `pandas` dependency; a straightforward columns-to-dict
  mapping doesn't need a dataframe library, and adding one here would be
  inconsistent with the minimal-dependency pattern every other service
  follows (`fastapi`/`pydantic`/`psycopg`, nothing heavier).

**Verified:**
- `pytest tests/ -v` in `services/ingestion` — 34/34 pass (up from 24; 10 new
  tests covering field mapping, the Y/N licensing flag, date truncation, the
  missing-`IPRD_ID` vs. missing-`Patent Number` distinction, and CSV+JSON
  merge behavior).
- **Live-verified 2026-08-17** end-to-end against the running stack:
  `POST /ingest` read 11 records (6 JSON + 5 CSV, reported in the response's
  new `sources` field), all 11 written and archived to S3;
  `POST /validate` correctly rejected `ETSI-88205` (empty patent number) and
  flagged `ETSI-88201`/`ETSI-88204` as an over-declaration (same patent
  `EP3789012B1`, series 38 vs. 36 — deliberately constructed in the sample
  CSV to exercise this path, same as the JSON fixtures already do for
  `DEC-2026-0001`/`DEC-2026-0004`); `POST /index` and
  `GET api:8000/records?company=Huawei` both correctly returned the
  CSV-sourced records with all derived fields intact.

**How to apply / what's still open:** FR-01 is marked ⚠️ (not ✅) in
`docs/DELIVERABLES_AUDIT.md` — the parser is real and verified, but getting
an actual export onto disk is still a manual step, and `GD-export.csv`
remains genuinely out of scope pending a schema decision. If the user gets a
real `ISLD-export.csv` from ipr.etsi.org, it drops into `ETSI_CSV_PATH`
(`services/ingestion/fixtures/etsi_csv/` by default) and needs no code
changes to be picked up.

---

### 2026-08-17 — FR-21/22/23: new `services/api`, the registry query REST API

**Decision:** Added a fourth standalone Python/FastAPI service,
`services/api` (port 8000), rather than extending `indexing`'s existing
`GET /search` with more query features. It reads Postgres (`sep_records`)
and Manticore directly — not through `ingestion`/`validation`/`indexing`'s
own control-plane endpoints.

**Why a new service instead of extending `indexing`:**
1. `docs/architecture.md` already names this as a separate "Serving Layer"
   component and reserves port 8000 for it (`FastAPI (future) | 8000` in its
   port table) — building it as its own service completes an already-stated
   intent rather than inventing a new one.
2. `indexing`'s job is *writing* to the search index as part of the pipeline;
   `api`'s job is *read-only serving* to external consumers (NFR-08). Mixing
   a write-path control endpoint (`POST /index`) and a public read-only query
   surface in the same container blurs a distinction the requirements
   document itself draws (2.4 Indexing vs. 2.6 Publishing/API).
3. Matches the one-container-per-concern pattern already used for every
   other stage in this repo.

**Why it queries Postgres directly instead of only wrapping `indexing`'s
`/search`:** `indexing`'s Manticore index only carries the fields written by
`to_document()` (`services/indexing/main.py:89`) — a deliberately flattened
subset for full-text search. Filtering/sorting on `declaration_date` or
`family_members` array length needs the full `sep_records` row, which only
Postgres has. `GET /search` still goes through Manticore (that's the whole
point of FR-22); `GET /records` goes through Postgres.

**Why a SQL-generating pure function (`build_records_query`) instead of an
ORM or query builder library:** No other Python service in this repo uses an
ORM — they all write parameterized SQL directly via `psycopg`. Introducing
SQLAlchemy for one service would be a second, inconsistent way of talking to
the same database. `build_records_query()` is kept side-effect-free
specifically so it's unit-testable without a database connection — see the
`TestBuildRecordsQuery` class, which is 10 of the suite's 26 tests and needs
no mocking at all.

**Why sort columns are a hardcoded whitelist (`SORT_COLUMNS`), never the raw
query-string value:** SQL column names can't be parameterized the way values
can (`ORDER BY %(col)s` isn't valid parameter binding). Accepting an
arbitrary `sort_by` string and interpolating it would be a SQL injection
vector. The whitelist maps only a fixed, known-safe set of query-param names
to fixed, hardcoded SQL expressions — an unrecognized `sort_by` silently
falls back to `declaration_date` rather than erroring, so a typo degrades
gracefully instead of breaking the request.

**Why `company` matches partially (ILIKE) but the other four filters match
exactly:** `declarant_company` values are long, inconsistently formatted
legal entity names ("Nokia Technologies Oy") — exact match would make the
filter nearly useless. The other four (`standard`, `release`, `technology`,
`status`) are short, effectively-enumerated values where exact match is what
a caller actually wants.

**Why `GET /health` never returns non-200, matching `indexing`'s existing
convention:** Same reasoning as `indexing`'s own `/health` docstring, applied
consistently — Docker's healthcheck polls every 10s; if a query service's
liveness depended on Postgres/Manticore being reachable, a backend outage
would make Docker restart a process that was never actually broken, turning
one outage into two. `database`/`manticore` sub-fields report reachability
for a human or monitoring system to act on; they don't gate the HTTP status.

**Why no auth/RBAC:** Out of scope for this task (NFR-07 is a separate,
still-open requirement — see "Open questions" below). Read-only-ness
(NFR-08) is enforced structurally: the service has no `POST`/`PUT`/`DELETE`
routes at all, not a permission check that could be bypassed or misconfigured.

**Verified:**
- `pytest tests/ -v` in `services/api` — 26/26 pass (offline: pure-function
  tests for the query builder, closed-port tests for the two "backend
  unreachable" paths, `pytest-mock` for the "backend returned real rows"
  paths).
- Wired into CI as the `api-tests` job in `.github/workflows/pipeline.yml`,
  alongside the existing `ingestion-tests` — this suite doesn't join the "written but never run in CI" pile the AI agent tests are still sitting in.
- **Live-verified 2026-08-17** against the running stack (real Postgres data
  from the FR-03 ingest run, real Manticore index): `GET /health` reported
  both backends `reachable`; `GET /records?technology=5G&sort_by=family_size&sort_dir=desc`
  correctly returned 2 of 4 records; `GET /records/DEC-2026-0001` returned
  the full row; `GET /search?q=5G%20handover` returned 2 BM25-ranked hits in
  ~15ms. `docs/DELIVERABLES_AUDIT.md` updated: FR-16, FR-17, FR-21, FR-22,
  FR-23, NFR-08 all moved to ✅; NFR-15 moved to ⚠️ (fast at 4 records, not
  load-tested).

**How to apply / what's still open:**
- **NFR-07 (RBAC)** and any form of auth are still unimplemented — this
  service is safe on `localhost` only, exactly like every other port in this
  stack.
- **FR-19** (raw storage *as* S3, not an archival copy) and **FR-20** (DVC)
  are unrelated to this change and remain open.
- If a future session adds write endpoints to this service (there's no
  requirement calling for that today), the "always 200, no auth" `/health`
  and "no POST routes" read-only guarantee both need re-examining — they're
  correct for a read-only service, not for a mutating one.

---

### 2026-08-17 — FR-03: best-effort S3 archival for raw records

**Decision:** Ingestion now optionally writes each raw record to S3
(`upload_to_s3()`, `services/ingestion/main.py`) in addition to the existing
local `raw_data` volume write — not instead of it. Off by default
(`RAW_DATA_S3_BUCKET` unset ⇒ no boto3 client is ever constructed, ingestion
behaves exactly as before). `validation` still reads from the local volume;
S3 is archival only, not a new read path.

**Why dual-write instead of replacing the local volume:**
1. `docs/requirements.md`'s own constraint says the pipeline "must run on
   commodity hardware (developer laptop)" — making S3 the only staging area
   would turn a currently-offline demo (`DEMO_RUNBOOK.md`: "No external API
   keys are required") into one with a hard AWS dependency.
2. Every other side-effect in this codebase that can fail independently of
   the pipeline's core job (`record_run()`'s DB write, every `ai-agents`
   fallback) is already best-effort and non-blocking. Matching that
   convention was a smaller, safer change than introducing a new failure
   pattern.
3. It's reversible with zero migration cost: turning S3 off later just means
   unsetting `RAW_DATA_S3_BUCKET`.

**Why S3 over MinIO:** FR-03 allows either. The user already has an AWS
account and explicitly wants to use real S3 rather than add another
container to the stack — no tradeoff analysis needed here, it was a direct
preference.

**Why no live S3 check in `GET /health`:** `services/indexing/main.py`'s
`/health` does live-probe Manticore with a 3s timeout, which was the
precedent to consider — but Docker polls this healthcheck every 10s
(`docker-compose.yml`), and a slow/degraded S3 connection would then make
`ingestion` report unhealthy even though its actual job (writing to the local
volume) is unaffected. `s3_configured` reports whether the bucket is
*configured*, not whether it's currently reachable — consistent with "S3 must
never affect ingestion's core behavior," including its healthcheck.

**Why a scoped IAM user, not root/admin keys:** Standard least-privilege
practice; also the only sane way to hand a laptop-run demo service credentials
that can only ever touch one bucket.

**Verified:** `pytest tests/ -v` in `services/ingestion` — 24/24 pass,
including two new tests confirming the off-by-default behavior
(`TestS3Archival`). **Live-verified 2026-08-17** against a real AWS bucket
(`sep-pipeline-raw-1102`, scoped IAM user): `GET /health` reported
`s3_configured: true`; `POST /ingest` reported `records_archived_to_s3: 6`
matching `records_written: 6`. `docs/DELIVERABLES_AUDIT.md` FR-03 updated to
✅ accordingly.

**How to apply / what's still open:** This closes FR-03's "S3-compatible... 
staging area" requirement in the sense that raw data *can* land in S3, but
FR-19 ("store raw/unprocessed data in S3-compatible object storage" as the
storage layer, not just an archival copy) and FR-20 (DVC versioning on top of
that data) are still open — see `docs/DELIVERABLES_AUDIT.md`. If a future
session decides raw data should be *read* from S3 as well (not just written),
that changes the design here — `validation`'s `RAW_DATA_PATH` read would need
to become S3-aware too, which this change deliberately did not do.

---

### 2026-08-16 — Wrote flow.md and decisions.md

**Decision:** Created `flow.md` (execution map: entry points, boot order,
function-level call graphs, exact commands) and this file, by reading every
service's source end-to-end rather than trusting the existing docs at face
value.

**Why:** Requested explicitly — a running log of decisions plus a map of how
execution actually travels between files/functions, kept separate from the
narrative docs already in `docs/`, which (as discovered below) don't all
match the code.

**How to apply:** Both files are meant to be kept current going forward. When
you change pipeline code, add a dated entry here explaining the *why*, and
update the relevant call-graph section in `flow.md` if the change alters
what-calls-what.

---

**Decision:** Documented the *actually verified* runtime behavior, and
explicitly called out every place a doc disagrees with the code, instead of
quietly reconciling or "fixing" the mismatch.

**Why:** Reconciling would mean either (a) implementing the missing
integration or (b) rewriting someone else's design doc to match current
reality — both are product/scope decisions that belong to the user, not
something to silently resolve while writing documentation. Two concrete
mismatches found and left alone, flagged only:
1. `docs/ai_agent_integration.md` describes `services/validation/main.py`
   calling out to the `ai-agents` HTTP service mid-pipeline. It doesn't —
   confirmed by reading the entire file; there is no HTTP client call to
   `ai-agents` anywhere in it. The AI agent layer is fully standalone today,
   invoked only by hand or by `demo.ts`. *(Resolved 2026-08-24 — the
   integration was implemented. This entry records what was true when it was
   written.)*
2. `docs/architecture.md` diagrams a system with Elasticsearch, a separate
   Enrichment service, a FastAPI aggregate API, Terraform IaC, and a full
   Prometheus/Grafana/ELK stack. None of those exist in the running
   `docker-compose.yml`. `docs/DELIVERABLES_AUDIT.md` (dated 2026-07-31)
   already tracks most of this gap requirement-by-requirement — `flow.md`
   §5 points there rather than re-deriving the same audit.

**How to apply:** Before recommending or building on top of a claim in
`docs/architecture.md` or `docs/ai_agent_integration.md`, verify against the
actual service source — those two docs describe intent, not current state.

---

**Finding logged (not a decision — nothing was changed):** `Untitled.java` at
the repo root is a byte-for-byte duplicate of `docs/requirements.md`'s text,
saved with a `.java` extension (confirmed via `diff`-equivalent read of both —
identical content, just markdown headers stripped). It isn't compiled or
imported anywhere; it's plain text that happens to sit in a `.java` file, almost
certainly an accidental paste-and-save. The one place it's *referenced* is a
docstring in `services/ingestion/tests/test_ingestion.py` ("Test coverage map
against requirements (Untitled.java)") — harmless, since it's a comment, but it
means that test's requirement-traceability comment points at the stray copy
instead of the real doc.

Also found: `deliverables_audit.md` at the repo root is an earlier draft
(dated 2026-07-29) of `docs/DELIVERABLES_AUDIT.md` (dated 2026-07-31, more
detailed, evidence-based). The root copy is stale.

**Why left alone:** Neither breaks anything at runtime, and deleting or
renaming files the user didn't ask about is exactly the kind of unrequested
cleanup this codebase's own conventions warn against. Flagging in `flow.md`
§5 is enough for now — a one-line deletion is trivial for the user to do
once they've seen this.

---

## Pre-existing architectural decisions (reverse-engineered from code + docs)

These were made before this session, in earlier work on the repo. Reconstructed
from in-code comments, `docker-compose.yml`'s own commentary, and
`docs/OPEN_SOURCE_AUDIT.md` — cited per entry so they can be re-verified.

### Manticore Search over Elasticsearch

**Decision:** Search/indexing engine is Manticore Search 6.3.0, not
Elasticsearch, despite Elasticsearch being named throughout the original
planning docs (`SEP_Tech_Stack_Decision.md`, `docs/requirements.md`).

**Why:** Elasticsearch versions ≥7.11 are SSPL/Elastic-Licensed, not
OSI-approved open source. Manticore is GPLv2/AGPLv3 (OSI-approved), offers
MySQL-wire compatibility on port 9306 for raw SQL access, an HTTP JSON API on
9308, and native KNN/HNSW vector search — covering the same surface the AI
search layer needs. Full writeup: `docs/OPEN_SOURCE_AUDIT.md` §2.

**How to apply:** Don't reach for Elasticsearch-specific APIs/DSL anywhere in
this codebase; the indexing service (`services/indexing/main.py`) talks to
Manticore's SQL-over-HTTP endpoint directly (`manticore_sql()`), not a client
library — keep new indexing code consistent with that pattern rather than
pulling in an ES client.

### Python for the pipeline stages, TypeScript for the AI agent layer

> **Superseded 2026-08-24** — the whole stack is Python now. Kept because the
> reasoning below was correct when it was written, and the entry at the top of
> this file explains what changed to invalidate it.

**Decision:** `ingestion`/`validation`/`indexing` are Python + FastAPI; the AI
agent layer (`services/ai-agents`) is a completely separate TypeScript + Hono
service, not a fourth Python microservice.

**Why:** Inferred from the toolchain in use, not stated outright anywhere:
the AI layer is built on the Vercel AI SDK (`ai` package) with
`ollama-ai-provider` for structured-output generation (`generateObject`,
`embedMany`) — this ecosystem is TS-first; there's no equivalently mature
Python equivalent for schema-constrained Ollama decoding at the time this was
built. The Python side keeps FastAPI/Pydantic/psycopg, which is a better fit
for straightforward ETL + Postgres writes than reimplementing that in Node.

**Tradeoff accepted:** Two language runtimes, two dependency ecosystems, two
Dockerfile patterns to maintain, and — as noted in flow.md §3.2 — a
integration boundary between them that currently doesn't have any code
actually crossing it. If a future task wires `validation` into `ai-agents`
per `docs/ai_agent_integration.md`, it'll cross a Python↔TypeScript HTTP
boundary, not an in-process call.

### Health-check-gated startup, not sleep timers

**Decision:** Every dependency edge in `docker-compose.yml` uses
`depends_on: condition: service_healthy` (or `service_completed_successfully`
for the one-shot `ollama-init`), never a fixed `sleep`.

**Why:** Stated directly in the compose file's header comment — makes the
`condition: service_healthy` gates actually meaningful, and means the trigger
endpoints (`/ingest`, `/validate`, etc.) can be driven from the host
immediately once `docker compose ps` shows healthy, without guessing a safe
delay.

### `executeWithFallback` wraps every AI agent call

> **Still current 2026-08-24**, as `execute_with_fallback()` in
> `services/ai-agents/agents/shared/llm.py`. The contract survived the Python
> port unchanged; only the file and language moved.

**Decision:** All 9 `ai-agents` endpoints funnel their model call through one
shared helper (`services/ai-agents/shared/ollama.ts:64`) that races the call
against a timer and returns a schema-valid, hardcoded default plus
`fallback_used: true` on timeout or any thrown error — never a 5xx, never an
unhandled hang.

**Why:** CPU-only inference latency is highly variable (measured 4.6s–69.1s
across agents in `DEMO_RUNBOOK.md` §5) and a stuck or unreachable Ollama must
never take the pipeline down with it. Every fallback event is written to
`AUDIT_LOG_PATH` as JSONL via `logAuditFallback()` so a `fallback_used: true`
response is retrospectively explainable, not silent.

**How to apply:** Any new agent added to this service must go through
`execute_with_fallback` with a real fallback value matching its Pydantic output
schema — that's what keeps `fallback_used` a reliable signal across all 9
endpoints instead of being agent-specific.

### `structuredOutputs: true` on the generation model

> **Still current 2026-08-24** as
> `ChatOllama.with_structured_output(schema, method="json_schema")` in
> `agents/shared/llm.py`. Same mechanism (Ollama's structured-output API), same
> reasoning, same GBNF limitation — which bit twice more after the port; see the
> 2026-08-24 entry.

**Decision:** `generationModel()` (`shared/ollama.ts:37`) always sets
`structuredOutputs: true` on the Ollama provider.

**Why:** Documented in-line — without it, the provider only *prompts* for
JSON and validates after the fact; `qwen2.5:3b` (the CPU-friendly default
model) frequently produced output that failed Zod parsing. Enabling it
constrains decoding to the schema at the grammar level, fixing correctness
and cutting latency (no wasted tokens on malformed attempts).

**Tradeoff accepted (discovered, not stated in the code):** grammar-constrained
decoding can't express numeric ranges — see the `semantic-search.ts` entry
below for the consequence of that limit.

### `semantic-search.ts` strips min/max from the score schema, normalizes after

> **Generalised 2026-08-24.** `normalizeScore()` is now
> `normalize_unit_interval()` in `agents/shared/llm.py` and is applied by every
> agent with a 0-1 field, not just this one — because the same limitation was
> silently costing `metadata-tagging` and `over-declaration` real answers. See
> the 2026-08-24 entry.

**Decision:** The Zod schema handed to `generateObject()` for
`relevance_score` in `search/semantic-search.ts:93` deliberately omits
`.min(0).max(1)`, even though the *output* type is documented as 0–1
(`SemanticSearchOutputSchema`). Range is enforced afterward in
`normalizeScore()` (`semantic-search.ts:42`).

**Why:** Ollama compiles a JSON Schema into a GBNF grammar for constrained
decoding (see `structuredOutputs` above); a grammar can't express "a decimal
between 0 and 1", and supplying that constraint anyway made the model emit an
empty array instead of results. `normalizeScore()` additionally rescales
models that answer on a 0–10 or 0–100 scale despite the prompt asking for
0–1, rather than discarding an otherwise-good ranking.

### Per-row savepoints in `validation`'s upsert, not a single batch transaction

**Decision:** `upsert_records()` (`services/validation/main.py:165`) wraps
each record's `INSERT ... ON CONFLICT` in its own `conn.transaction()`
(a savepoint) inside one connection, rather than committing the whole batch
atomically or one-connection-per-row.

**Why:** Maps directly to NFR-13 (`docs/requirements.md`): "partial pipeline
failures don't corrupt data." A single row hitting the `uq_patent_spec`
UNIQUE constraint (typically a leftover from an earlier run) is caught as
`psycopg.errors.UniqueViolation`, reported in the response's `conflicts[]`,
and audited — without rolling back every other valid record in the same
`/validate` call.

### Composite-key deduplication happens before persistence, not via the DB constraint alone

**Decision:** `deduplicate()` (`services/validation/main.py:137`) collapses
records sharing `(patent_number, specification_number)` in application code,
before any database write — even though the DB already enforces
`uq_patent_spec` as UNIQUE.

**Why:** Maps to FR-08. Without this pass, a genuine duplicate in the same
ingestion batch would hit the UNIQUE constraint mid-transaction and, absent
the per-row savepoints above, could take the rest of the batch down with it.
Doing it in Python first means duplicates are reported cleanly
(`records_skipped_as_duplicate`, with `duplicate_of` pointing at the
declaration_id that won) instead of surfacing as opaque DB errors.

### JSONL audit files + Postgres tables instead of the planned ELK stack

**Decision:** Every service writes structured JSON lines to its own
`AUDIT_LOG_PATH`, and Postgres has `audit_log` (DB-trigger-populated, see
`db/init.sql:142`) and `pipeline_runs` (app-populated). No ELK stack is
deployed despite being named in `SEP_Tech_Stack_Decision.md` §4.9.

**Why:** `docs/OPEN_SOURCE_AUDIT.md` flags Logstash/Kibana as SSPL/Elastic
Licensed — the same licensing problem that ruled out Elasticsearch for
search. The audit recommends Grafana Loki + Promtail (both AGPLv3) as the
OSI-approved replacement, but per `docs/DELIVERABLES_AUDIT.md` D11, no
monitoring/logging stack — ELK, Loki, or otherwise — has actually been
deployed yet. Today's audit trail is these JSONL files and the two Postgres
tables, which is why `flow.md` §4 lists them as the real observability
surface.

### Non-root containers, multi-stage Docker builds

**Decision:** Every service Dockerfile builds in one stage and runs in
another slimmer one, and every runtime stage drops to a non-root user
(`appuser`/UID 1000 for Python services, the built-in `node` user for
`ai-agents`).

**Why:** Standard security hardening — visible directly in every Dockerfile
(build tools like `gcc`/`build-essential` never ship in the runtime image;
`USER appuser`/`USER node` before `CMD`). Named data directories are
pre-created and `chown`'d in the builder stage specifically so that a named
volume mounted at that path inherits writable ownership for the non-root
user at container start.

### `ollama-init` as a separate one-shot service

**Decision:** Model pulling (`ollama pull qwen2.5:3b && ollama pull
nomic-embed-text`) happens in its own `ollama-init` container
(`restart: "no"`), not inside `ollama`'s own startup or inside `ai-agents`.

**Why:** Stated directly in `docker-compose.yml`'s comment above the service:
without it, `ai-agents`'s startup smoke test (`runOllamaSmokeTest()`) would
`exit(1)` on every cold machine because the required models were never
pulled. Splitting it into its own completed-successfully gate means
`ai-agents` only ever starts once the models genuinely exist.

---

## Open questions the user still needs to decide (not decisions — flagged for later)

- **~~`FALLBACK_TIMEOUT_MS` disagrees across three places~~** — partly resolved
  2026-08-24: `demo.py`'s live-mode default is now `150000`, matching
  `docker-compose.yml`. `.env.example` still documents `90000`, deliberately
  left alone: it is the reference for a *deployed* environment, where the
  right number depends on that box's hardware, not on this laptop's measured
  worst case. Still worth the user confirming the intent.
- **~~Wire `ai-agents` into the real pipeline, or rewrite
  `docs/ai_agent_integration.md`?~~** — resolved 2026-08-24 by the user's
  direction to integrate "at every corner": the integration was implemented and
  the doc rewritten to match what was built, including the three places the
  implementation deliberately grants the agents *less* authority than the
  original design did. See this file's 2026-08-24 entry.
- **Root `main.py`/`Dockerfile` — keep as a CI smoke check or retire?** It's
  dead weight relative to the real stack (`flow.md` §6) but `pipeline.yml`
  still exercises it as a basic "does Python even import" check.
- **DVC** — initialized but the remote is a placeholder bucket and no stages
  exist. Either point it at a real remote and define stages, or drop it.
- **Should two declarations of the same patent that both omit
  `specification_number` be treated as duplicates?** Found and pinned down
  by a test while building D6's validation suite
  (`test_two_records_both_missing_specification_number_share_the_same_key`,
  `services/validation/tests/test_validation.py`): `deduplicate()`'s
  composite key is `(patent_number, specification_number)`, and `None ==
  None`, so two such records collide today. That might be exactly right (no
  spec cited yet is itself a kind of "same" declaration) or it might be
  wrong (two genuinely distinct declarations that just haven't been assigned
  a spec, silently losing one). Nothing in `docs/requirements.md`'s FR-08
  wording settles which — it's a real product question, not a bug I'm
  claiming to have found.
