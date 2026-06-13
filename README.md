# FinOps MVP

Locally runnable cloud cost analytics platform. No real AWS account needed — LocalStack mocks all AWS services.

Designed to extend beyond AWS to SaaS and AI vendors (OpenAI, Snowflake, Datadog, etc.) — each vendor provides a thin ingest adapter; the enrichment, storage, and query stages are vendor-agnostic.

---

## How the pipeline works

`POST /ingest` runs all three stages automatically in sequence:

```
fixtures/cur_generator.py   ← make seed: generates synthetic billing data
        │
        ▼
  cur-bucket/cur/{org}/{period}/cur.parquet   (LocalStack S3)
        │
        ▼
Stage 1 — Ingest   (app/stages/ingest.py)
  Reads the CUR Parquet from S3.
  Parses each row into a SpendRecord (canonical billing schema).
  Saves records as JSON → platform-bucket/platform/{org}/{period}/spend_records.json
        │
        ▼
Stage 2 — Enrich   (app/stages/enrich.py)
  Runs 3 YAML-driven rule passes over every SpendRecord:
    Pass 1  vendor_categorization.yaml  →  usage_family (Compute/Storage/Network/Other)
    Pass 2  customer_pricing.yaml       →  adjusted_cost, discount_pct (EDP discounts)
    Pass 3  business_mappings.yaml      →  team, environment, cost_type (from resource tags)
  Untagged rows default to team="_untagged".
  Saves enriched records as Parquet → platform-bucket/platform/{org}/{period}/decorated.parquet
        │
        ▼
Stage 3 — Load   (app/stages/load.py)
  Reads the enriched Parquet.
  Inserts all rows into DuckDB table cost_and_usage.
  Idempotent: deletes existing rows for (org_id, env_id) before each insert.
        │
        ▼
Stage 4 — Query   (app/stages/query.py)
  GET /reports/cost        grouped spend (any column), one total per group, discount applied
  GET /reports/cost/daily  per-day spend time series (any column), each day broken down
  GET /recommendations     rightsizing (low usage) + idle (zero usage, non-zero cost)
  GET /forecast            linear end-of-period projection from daily actuals
```

Each stage saves its output to S3 so any single stage can be re-run independently after a failure or config change.

---

## Test data

`fixtures/cur_generator.py` generates a synthetic AWS CUR (Cost & Usage Report) Parquet file and uploads it to LocalStack S3.

What it produces:
- **15 line-item templates** across EC2, EBS, S3, Lambda with realistic usage types and team/environment tags
- **2 special fixed-identity resources** — an oversized, barely-used instance (rightsizing candidate) and an orphaned, billed-but-idle volume (idle candidate), so `GET /recommendations` returns results
- **527 rows** ((15 templates + 2 special) × 31 days in January 2024), one row per resource per day
- **1 intentionally untagged template** — no team/environment tags (31 rows), used to verify the `_untagged` fallback
- **Deterministic** — uses `random.Random(42)` so totals are reproducible across runs
- Uploads to `s3://cur-bucket/cur/org-001/2024-01/cur.parquet` on LocalStack

---

## Run locally

### Option A — app in Python, LocalStack in Docker (recommended for development)

```bash
# 1. Start LocalStack
docker compose up localstack -d

# 2. Install Python dependencies
make install-dev

# 3. Generate and upload test data to LocalStack S3
#    Reads .env.local for LocalStack endpoint, creates buckets, uploads cur.parquet
make seed

# 4. Start the API (auto-reloads on code change)
uvicorn app.main:app --reload --port 8000

# 5. Run the full pipeline
curl -s -X POST http://localhost:8000/ingest \
  -H "Content-Type: application/json" \
  -d '{"org_id":"org-001","env_id":"env-prod","period_start":"2024-01-01","period_end":"2024-01-31"}' \
  | python3 -m json.tool

# 6. Query results
curl -s "http://localhost:8000/reports/cost?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31&group_by=team" | python3 -m json.tool
curl -s "http://localhost:8000/reports/cost/daily?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31&group_by=usage_family" | python3 -m json.tool
curl -s "http://localhost:8000/recommendations?org_id=org-001&env_id=env-prod" | python3 -m json.tool
curl -s "http://localhost:8000/forecast?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31" | python3 -m json.tool
```

Interactive API docs (Swagger UI): http://localhost:8000/docs

### Option B — everything in Docker

```bash
docker compose up --build -d   # starts LocalStack + finops app
make seed                       # seeds LocalStack from your machine
# then same curl commands above
```

---

## Testing

### Unit tests — no Docker needed

```bash
make test   # 63 tests across schemas, ingest, enrich, load, query
```

Each stage is tested in isolation using mocked S3 (unittest.mock) and a real in-process DuckDB (temp file). No network calls.

### End-to-end tests — requires LocalStack

```bash
docker compose up localstack -d
make e2e   # 21 tests
```

The e2e test (`tests/e2e/test_pipeline.py`) does a full run against real LocalStack:
1. Seeds a CUR Parquet (527 rows, including the rightsizing + idle resources) directly into LocalStack S3
2. Calls `POST /ingest` via FastAPI TestClient — runs all 3 stages end-to-end
3. Asserts: 527 rows loaded, Compute and Storage families present, discount applied, `_untagged` team exists
4. Asserts: recommendations returns rightsizing + idle entries (the 2 special seed rows)
5. Asserts: forecast returns actuals > 0 and a valid projection
6. Asserts: manual stage triggers (`/pipeline/enrich`, `/pipeline/load`) work independently
7. Asserts: tenant isolation — a different org_id sees empty results

Tests auto-skip with a clear message if LocalStack is not running.

---

## Manual stage triggers

When a stage fails or you update a rule YAML, re-run just that stage:

| Endpoint | Reads from | Writes to | Use when |
|---|---|---|---|
| `POST /pipeline/ingest` | S3 CUR Parquet | S3 spend_records.json | Re-parse raw billing data |
| `POST /pipeline/enrich` | S3 spend_records.json | S3 decorated.parquet | After editing a rule YAML |
| `POST /pipeline/load` | S3 decorated.parquet | DuckDB | After DuckDB was wiped |

**Example — fix a pricing rule and reload:**
```bash
# 1. Edit rules/customer_pricing.yaml
# 2. Re-enrich from saved spend records (skip re-ingesting)
curl -X POST http://localhost:8000/pipeline/enrich \
  -d '{"org_id":"org-001","env_id":"env-prod","period":"2024-01"}' -H "Content-Type: application/json"
# 3. Reload into DuckDB
curl -X POST http://localhost:8000/pipeline/load \
  -d '{"org_id":"org-001","env_id":"env-prod","period":"2024-01"}' -H "Content-Type: application/json"
```

---

## Rule files

Edit YAML, re-run enrich + load — changes take effect immediately without redeploying.

| File | Controls |
|---|---|
| `rules/vendor_categorization.yaml` | `usage_family`: maps product/usage → Compute / Storage / Network / Other |
| `rules/customer_pricing.yaml` | `adjusted_cost`, `discount_pct`: applies EDP or custom discounts |
| `rules/business_mappings.yaml` | `team`, `environment`, `cost_type`: maps resource tags to business dimensions |

---

## Project layout

```
app/
  main.py                    API endpoints + pipeline wiring
  s3_client.py               shared boto3 helper
  stages/
    ingest.py                Stage 1: CUR Parquet → list[SpendRecord]
    enrich.py                Stage 2: SpendRecord → EnrichedSpendRecord (3 rule passes)
    load.py                  Stage 3: EnrichedSpendRecord → DuckDB
    query.py                 Stage 4: DuckDB → cost report / recommendations / forecast
  schemas/
    spend_record.py          canonical billing row (vendor-agnostic)
    enriched_spend_record.py spend record + enrichment fields
fixtures/
  cur_generator.py           make seed — synthetic CUR data generator
rules/
  vendor_categorization.yaml
  customer_pricing.yaml
  business_mappings.yaml
tests/
  unit/                      63 tests, no Docker
  e2e/                       21 tests, needs LocalStack
```

---

## Tear down

```bash
docker compose down -v   # stops containers and removes volumes
```
