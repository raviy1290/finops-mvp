# FinOps MVP — Build Plan

Last updated: 2026-06-12

## Legend
- ✅ Done
- 🔲 Not started

---

## How the pipeline works

```
make seed
  └─ uploads CUR Parquet → LocalStack S3 (cur-bucket)

POST /ingest  (auto-chain — runs all stages in sequence)
  ├─ Stage 1: ingest.run()
  │    read CUR Parquet from S3
  │    parse rows → list[SpendRecord]
  │    save SpendRecords → S3 (platform-bucket/platform/{org}/{period}/spend_records.json)
  │
  ├─ Stage 2: enrich.run()
  │    Pass 1: vendor_categorization.yaml  → usage_family
  │    Pass 2: customer_pricing.yaml       → adjusted_cost, discount_pct
  │    Pass 3: business_mappings.yaml      → team, environment, cost_type
  │    save EnrichedSpendRecords → S3 (platform-bucket/platform/{org}/{period}/decorated.parquet)
  │
  └─ Stage 3: load.run()
       INSERT decorated Parquet → DuckDB (cost_and_usage table)

Manual triggers (single stage, for recovery):
  POST /pipeline/ingest  →  re-run Stage 1 only
  POST /pipeline/enrich  →  re-run Stage 2 only (reads saved SpendRecords from S3)
  POST /pipeline/load    →  re-run Stage 3 only (reads saved Parquet from S3)

GET /reports/cost        →  query DuckDB, return grouped spend (one total per group)
GET /reports/cost/daily  →  query DuckDB, return per-day spend time series
GET /recommendations     →  query DuckDB, return rightsizing + idle list
GET /forecast            →  query DuckDB, return linear EoP projection
```

---

## Phase 0 — Scaffolding

| Item | Status |
|---|---|
| Docker Compose (LocalStack, Postgres, single finops service) | ✅ Done |
| `.env.local` config | ✅ Done |
| Rule YAML files (`vendor_categorization`, `customer_pricing`, `business_mappings`) | ✅ Done |
| Synthetic CUR generator (`make seed`) | ✅ Done |
| Makefile targets (`lint`, `test`, `seed`, `e2e`) | ✅ Done |
| Schemas (`SpendRecord`, `EnrichedSpendRecord`) | ✅ Done |
| Single `app/` with `main.py` + stage modules + schemas | ✅ Done |

---

## Stage 1 — Ingest (`app/stages/ingest.py`)

| Item | Status |
|---|---|
| Read CUR Parquet from LocalStack S3 | ✅ Done |
| Parse Parquet rows → `list[SpendRecord]` | ✅ Done |
| Save SpendRecords as JSON → S3 (so enrich can run independently) | ✅ Done |

---

## Stage 2 — Enrich (`app/stages/enrich.py`)

| Item | Status |
|---|---|
| Rule engine: eq / ne / contains / starts_with / AND-OR / first-match-wins / default | ✅ Done |
| Pass 1: vendor categorization → `usage_family` | ✅ Done |
| Pass 2: customer pricing/EDP → `adjusted_cost`, `discount_pct` | ✅ Done |
| Pass 3: business mappings → `team`, `environment`, `cost_type` + `_untagged` fallback | ✅ Done |
| Save decorated Parquet → S3 (so load can run independently) | ✅ Done |
| `run_from_s3()` for manual trigger | ✅ Done |

---

## Stage 3 — Load (`app/stages/load.py`)

| Item | Status |
|---|---|
| Create `cost_and_usage` table in DuckDB if not exists | ✅ Done |
| Idempotent load: delete existing rows for `(org_id, env_id)` before insert | ✅ Done |
| Insert decorated Parquet into DuckDB | ✅ Done |
| `run_from_s3()` for manual trigger | ✅ Done |

---

## Stage 4 — Query (`app/stages/query.py`)

| Item | Status |
|---|---|
| `cost_report()` — grouped spend (one total per group), scoped to `(org_id, env_id)` | ✅ Done |
| `cost_report_daily()` — per-day spend time series, grouped by any dimension (uses `usage_date`) | ✅ Done |
| `recommendations()` — rightsizing + idle resources ranked by saving | ✅ Done |
| `forecast()` — linear end-of-period projection from real daily actuals (counts `usage_date` ≤ today, excludes future-dated costs) | ✅ Done |

---

## Testing

| Item | Status |
|---|---|
| Unit tests — schemas, ingest, enrich, load, query (no Docker) | ✅ Done (63/63) |
| `make e2e` — seed → ingest → assert cost total, recommendations, forecast | ✅ Done (21/21) |

---

## MVP Acceptance Criteria

Verified end-to-end against a fresh `docker compose up --build` on 2026-06-12.

| # | Criterion | Status |
|---|---|---|
| 1 | `docker compose up` + `make seed` + `POST /ingest` produces cost data with no real AWS | ✅ (527 rows) |
| 2 | `GET /reports/cost` returns discount-applied totals, p95 < 2s | ✅ (~43ms) |
| 3 | Untagged rows appear in `_untagged` bucket | ✅ |
| 4 | Rule YAML change + `POST /pipeline/enrich` + `POST /pipeline/load` takes effect immediately | ✅ (needed rules bind-mount, see below) |
| 5 | Rightsizing + idle recommendations appear after an ingest | ✅ (needed seed-generator fix, see below) |
| 6 | Linear forecast returns a projected month-end total | ✅ |
| 7 | `make e2e` passes end-to-end | ✅ (21/21) |

### Two gaps found and fixed during acceptance verification
- **AC-5:** the seed generator emitted only 20–24h/day usage, so no resource ever qualified as rightsizing (`<5h`) or idle (`0`). Added two fixed-identity special resources to `fixtures/cur_generator.py` (an underused instance + an orphaned volume).
- **AC-4:** `rules/` was baked into the image (`COPY rules/`), so host YAML edits never reached the running container. Added a read-only bind-mount `./rules:/app/rules:ro` in `docker-compose.yml` so rule changes take effect without rebuilding.
