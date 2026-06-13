# FinOps MVP — Acceptance Testing

## What you need

| Tool | Check | Pass if |
|---|---|---|
| Docker (Desktop or Rancher) | `docker --version` | prints a version |
| docker compose | `docker compose version` | prints a version |
| Python 3.12+ | `python3 --version` | `3.12.x` or higher |
| curl | `curl --version` | prints a version |
| Browser | open `http://localhost:8000/ui` after setup | UI loads (alternative to curl for AC-1–6) |

---

## Setup

### First time

**What:** Build containers, install deps, upload test data.
**Why:** LocalStack (fake AWS), Postgres, and the app all need to be running before any pipeline call works.

```bash
docker compose up --build -d
make install-dev
make seed
```

### Already set up (containers were stopped)

**What:** Restart containers and re-seed S3.
**Why:** LocalStack loses S3 data on restart — always re-seed.

```bash
docker compose up -d
make seed
```

---

## Acceptance Checks

> **Browser UI:** open `http://localhost:8000/ui` — all inputs are pre-filled, each AC has its own button. Use curl below if you prefer the terminal or need timing data (AC-2).

### Where the data lives — and how to view it in a browser

Each UI action changes data in one of two places. They are **separate systems**:

| Layer | What it holds | View in browser |
|---|---|---|
| **LocalStack S3** | Intermediate files: `cur.parquet` (seed), `spend_records.json` (Stage 1), `decorated.parquet` (Stage 2) | `http://localhost:4566/platform-bucket?list-type=2` (lists objects, XML) · open a `.json` object's URL directly to read it |
| **DuckDB** | The final loaded `cost_and_usage` table (Stage 3) | **No direct browser view** — it is a file inside the `finops` container, *not* in LocalStack. You see its contents *through* the query endpoints (`/reports/cost`, `/recommendations`, `/forecast`). Those GETs **are** the browser window into DuckDB. |

So below, every check follows the same shape:

1. **UI action** — the button to click at `http://localhost:8000/ui`
2. **Output you see** — what appears in that section's result panel, and the pass condition
3. **🔍 Verify the data** — the browser URL (or command) that confirms the underlying S3 / DuckDB data actually changed

`.parquet` files are binary — the browser only downloads them; confirm those by their presence/timestamp in the listing, not by opening them.

> Prefer the terminal? Every endpoint is curl-able — the exact request shapes are at `http://localhost:8000/docs` (Swagger). The steps below use the UI.

### AC-1 — Full pipeline run

**What:** Ingest → Enrich → Load in one call.
**Why:** Proves the whole pipeline works with no real AWS.

**1. UI action:** `/ui` → **Run Full Pipeline** → click **POST /ingest**.

**2. Output you see:** the result panel shows
```json
{"status": "ok", "rows_parsed": 527, "rows_loaded": 527, "elapsed_ms": ...}
```
Pass: `status` is `ok` and `rows_loaded > 0`.

**3. 🔍 Verify the data — follow it through every hop:**

The pipeline transforms the data in four steps. Validate each one *before* trusting the query results. The key signal is **which columns exist** at each hop — enrichment adds columns, so you can prove each stage ran by what appears.

**Hop 0 — Raw CUR** (vendor shape, written by `make seed`)
Confirm the seed file is present:
- Browser: `http://localhost:4566/cur-bucket?list-type=2` → lists `cur/org-001/2024-01/cur.parquet`.
- Peek inside (binary, so terminal):
  ```bash
  docker exec $(docker compose ps -q finops) python3 -c "import io,pyarrow.parquet as pq;from app.s3_client import make_s3,CUR_BUCKET;t=pq.read_table(io.BytesIO(make_s3().get_object(Bucket=CUR_BUCKET,Key='cur/org-001/2024-01/cur.parquet')['Body'].read()));print('rows:',t.num_rows);print('columns:',t.column_names)"
  ```
  Validate: ~527 rows; columns are raw billing fields (`product_code`, `usage_type`, `unblended_cost`, `tags`) — **no** business context yet.

**Hop 1 — Ingested** (`spend_records.json`, canonical `SpendRecord`)
- Browser (readable JSON): `http://localhost:4566/platform-bucket/platform/org-001/2024-01/spend_records.json`
- Validate: each record has canonical fields (`org_id`, `product_code`, `unblended_cost`, raw `tags`) but **still no** `usage_family`, `adjusted_cost`, or `team`. This proves ingest normalized the vendor rows *without* enriching them yet.

**Hop 2 — Decorated** (`decorated.parquet`, `EnrichedSpendRecord`) — this is the exact data about to enter DuckDB
Binary, so peek via terminal:
  ```bash
  docker exec $(docker compose ps -q finops) python3 -c "import io,pyarrow.parquet as pq;from app.s3_client import make_s3,PLATFORM_BUCKET;t=pq.read_table(io.BytesIO(make_s3().get_object(Bucket=PLATFORM_BUCKET,Key='platform/org-001/2024-01/decorated.parquet')['Body'].read()));print('rows:',t.num_rows);print('columns:',t.column_names);print('sample:',t.slice(0,1).to_pylist())"
  ```
  Validate: same row count as Hop 1, but columns **now include** the three enrichment passes — `usage_family` (Pass 1), `adjusted_cost` / `discount_pct` / `pricing_description` (Pass 2), `team` / `environment` / `cost_type` / `is_untagged` (Pass 3). Inspect the sample row to confirm `adjusted_cost ≤ unblended_cost` and `team` is set. **If it looks wrong here, the problem is enrichment — fix it before loading.**

**Hop 3 — Loaded into DuckDB** (queryable `cost_and_usage` table)
- No S3 file — it's inside the `finops` container. Confirm the row count matches Hop 2:
  ```bash
  docker exec $(docker compose ps -q finops) python3 -c "import duckdb;print(duckdb.connect('/app/data/finops.duckdb').execute('SELECT count(*) FROM cost_and_usage').fetchall())"
  ```
  Then AC-2 onward query this table in the browser.

---

### AC-2 — Cost report with discounts, under 2s

**What:** Grouped spend with EDP discounts applied.
**Why:** Core query — must be fast and show adjusted costs.

**1. UI action:** `/ui` → **Cost Report** → set `group_by = usage_family` → click **GET /reports/cost**.

**2. Output you see:** a list of `{group, total_cost, adjusted_cost}` rows, plus `— 200 · <N>ms` inline.
Pass: `adjusted_cost < total_cost` on some rows, and the inline time is under 2000 ms.

**3. 🔍 Verify the data:**
- **DuckDB (read):** this query *is* the DuckDB read — open it directly in the browser:
  `http://localhost:8000/reports/cost?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31&group_by=usage_family`
  Rows here = rows in the `cost_and_usage` table.

---

### AC-3 — Untagged rows visible

**What:** Cost report grouped by team.
**Why:** Rows without tags must land in `_untagged`, not silently disappear.

**1. UI action:** `/ui` → **Cost Report** → set `group_by = team` → click **GET /reports/cost**.

**2. Output you see:** a list of per-team rows.
Pass: one entry has `"group": "_untagged"` with non-zero cost.

**3. 🔍 Verify the data:**
- **DuckDB (read):** open `http://localhost:8000/reports/cost?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31&group_by=team` → find the `_untagged` group in the JSON.

---

### Daily breakdown — `/reports/cost/daily`

**What:** the same spend as AC-2/AC-3, but a **per-day time series** instead of one month total.
**Why:** `/reports/cost` answers "how much this month"; this answers "how much each day" — for spotting spikes/trends.

**Action:** it's a GET (not on the `/ui` page, which shows the monthly view) — paste in the browser:
`http://localhost:8000/reports/cost/daily?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31&group_by=usage_family`

**Output you see:** one row per `(date, group)`, each with `date`, `group_key`, `total_cost`, `list_cost`, `total_savings`, `line_items`.
Pass: 31 distinct `date` values (Jan 2024), and summing every row's `total_cost` reconciles with the AC-2 monthly total (within per-day rounding).

> Powered by the `usage_date` column added to the canonical `SpendRecord`. If you pulled this change onto an **existing** stack, the local DuckDB has the old schema — drop it once and re-ingest: `docker compose exec finops rm -f /app/data/finops.duckdb`, then re-run AC-1. (A real warehouse would `ALTER TABLE ADD COLUMN` instead.)

---

### AC-4 — Rule change takes effect without redeployment

**What:** Edit a YAML rule, re-enrich, re-load, see numbers change.
**Why:** Proves the rule engine is data-driven — no code deploy needed.

**1. UI action:**
1. Edit `rules/customer_pricing.yaml` (change any discount value, save the file).
2. `/ui` → **Manual Triggers** → click **POST /pipeline/enrich**, then **POST /pipeline/load**.

**2. Output you see:**
- enrich panel: `{"status": "ok", "rows_enriched": ..., "next": "POST /pipeline/load"}`
- load panel: `{"status": "ok", "rows_loaded": ...}`

**3. 🔍 Verify the data:**
- **S3 — enrich rewrote the file:** open `http://localhost:4566/platform-bucket?list-type=2` → the `LastModified` on `decorated.parquet` now shows the time you re-enriched.
- **DuckDB — load applied the change:** re-run AC-2 (cost-report URL) → the `adjusted_cost` numbers differ from your first AC-2 run. That difference, with no code redeploy, is the pass.

---

### AC-5 — Recommendations

**What:** Rightsizing + idle resource list.
**Why:** Proves the recommendation engine reads from DuckDB after a pipeline run.

**1. UI action:** `/ui` → **Recommendations** → click **GET /recommendations**.

**2. Output you see:** a non-empty list.
Pass: each entry has `recommendation_type` (`rightsizing` or `idle`) and `potential_saving`.

**3. 🔍 Verify the data:**
- **DuckDB (read):** open `http://localhost:8000/recommendations?org_id=org-001&env_id=env-prod` → derived live from the `cost_and_usage` table.

---

### AC-6 — Forecast

**What:** Linear end-of-period spend projection.
**Why:** Proves the forecast query runs against real loaded data.

**1. UI action:** `/ui` → **Forecast** → click **GET /forecast**.

**2. Output you see:** `{actuals_to_date, projected_eop_total, ...}`.
Pass: `projected_eop_total > 0`.

**3. 🔍 Verify the data:**
- **DuckDB (read):** open `http://localhost:8000/forecast?org_id=org-001&env_id=env-prod&period_start=2024-01-01&period_end=2024-01-31` → projected from the daily actuals in the `cost_and_usage` table.

---

### AC-7 — Automated e2e suite

**What:** Full pipeline run via test client.
**Why:** Covers edge cases (tenant isolation, untagged rows, manual triggers) automatically.

**1. Action:** terminal only — no UI.
```bash
make e2e
```

**2. Output you see:** pytest summary.
Pass: `21 passed`.

**3. 🔍 Verify the data:** the suite asserts on the data itself (row counts, `_untagged` presence, discount applied, tenant isolation) — a green run *is* the verification.

---

## Inspect LocalStack & its data

**What:** Look at the fake-AWS S3 buckets and the files each pipeline stage wrote.
**Why:** Confirm seed data landed and each stage produced its output, without touching the API.

### Check LocalStack is up and which services run

```bash
curl -s http://localhost:4566/_localstack/health | python3 -m json.tool
```
Pass: `"s3": "running"` (or `"available"`).

### List buckets and all objects

`awslocal` ships inside the LocalStack container, so no AWS CLI install is needed:

```bash
# the two buckets
docker exec $(docker compose ps -q localstack) awslocal s3 ls

# raw seed data (Stage 0 — make seed)
docker exec $(docker compose ps -q localstack) awslocal s3 ls s3://cur-bucket --recursive

# pipeline outputs (Stages 1 & 2)
docker exec $(docker compose ps -q localstack) awslocal s3 ls s3://platform-bucket --recursive
```

Expected objects:

| Path | Written by |
|---|---|
| `cur-bucket/cur/org-001/2024-01/cur.parquet` | `make seed` |
| `platform-bucket/platform/org-001/2024-01/spend_records.json` | Stage 1 (ingest) |
| `platform-bucket/platform/org-001/2024-01/decorated.parquet` | Stage 2 (enrich) |

> The two `platform-bucket` files only appear **after** you run AC-1 (`POST /ingest`).

### View a file's contents

```bash
# spend_records.json is text — stream it out and pretty-print
docker exec $(docker compose ps -q localstack) \
  awslocal s3 cp s3://platform-bucket/platform/org-001/2024-01/spend_records.json - \
  | python3 -m json.tool | head -40
```

(The `.parquet` files are binary — inspect those via the query endpoints / UI, not by printing.)

### Browser view (optional)

LocalStack's web resource browser: <https://app.localstack.cloud/inst/default/resources/s3> — requires a free LocalStack login; it connects to your local instance on `:4566`.

---

## Tear down

```bash
docker compose down -v
```
