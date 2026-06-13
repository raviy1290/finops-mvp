"""
FinOps MVP — single FastAPI app.

Pipeline stages run automatically in sequence when POST /ingest is called.
Each stage can also be triggered manually via /pipeline/* for debugging or recovery.

Auto pipeline:
  POST /ingest        →  ingest → enrich → load  (full run)

Manual stage triggers (run a single step, pick up from saved S3 state):
  POST /pipeline/ingest   →  Step 1: read CUR from S3, parse to SpendRecords, save to S3
  POST /pipeline/enrich   →  Step 2: load SpendRecords from S3, enrich, save Parquet to S3
  POST /pipeline/load     →  Step 3: load decorated Parquet from S3 into DuckDB

Query endpoints:
  GET /reports/cost        →  grouped spend for a time range
  GET /recommendations     →  rightsizing + idle resources ranked by saving
  GET /forecast            →  linear end-of-period spend projection

Health:
  GET /health
"""

import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app.stages import enrich, ingest, load, query

app = FastAPI(title="finops")


@app.exception_handler(ValueError)
def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


# ── Request models ────────────────────────────────────────────────────────────

class PipelineRequest(BaseModel):
    org_id: str
    env_id: str
    period_start: str   # YYYY-MM-DD
    period_end: str     # YYYY-MM-DD

class PeriodRequest(BaseModel):
    org_id: str
    env_id: str
    period: str         # YYYY-MM  (used by manual triggers to locate saved S3 state)


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "service": "finops"}


# ── UI ────────────────────────────────────────────────────────────────────────

@app.get("/ui", response_class=HTMLResponse)
def ui():
    return Path(__file__).parent.joinpath("ui.html").read_text()


# ── Auto pipeline — runs all stages in sequence ───────────────────────────────

@app.post("/ingest")
def run_pipeline(req: PipelineRequest):
    """
    Full pipeline run. Stages execute in order:
      1. Ingest  — read CUR from S3, parse to SpendRecords, save to S3
      2. Enrich  — run 3-pass rule engine, write decorated Parquet to S3
      3. Load    — insert decorated Parquet into DuckDB

    If any stage fails, the pipeline stops. Use /pipeline/* to re-run
    just the failing stage after fixing the issue.
    """
    t0 = time.time()

    # Stage 1
    spend_records = ingest.run(req.org_id, req.env_id, req.period_start, req.period_end)

    # Stage 2
    decorated = enrich.run(req.org_id, req.env_id, spend_records)

    # Stage 3
    rows_loaded = load.run(req.org_id, req.env_id, decorated)

    return {
        "status": "ok",
        "rows_parsed": len(spend_records),
        "rows_loaded": rows_loaded,
        "elapsed_ms": round((time.time() - t0) * 1000),
    }


# ── Manual stage triggers — for debugging / recovery ─────────────────────────

@app.post("/pipeline/ingest")
def manual_ingest(req: PipelineRequest):
    """
    Step 1 only. Reads CUR Parquet from S3 and saves parsed SpendRecords back to S3.
    Use when you need to re-parse without re-enriching (e.g. schema change).
    Next step: POST /pipeline/enrich
    """
    spend_records = ingest.run(req.org_id, req.env_id, req.period_start, req.period_end)
    return {"status": "ok", "rows_parsed": len(spend_records), "next": "POST /pipeline/enrich"}


@app.post("/pipeline/enrich")
def manual_enrich(req: PeriodRequest):
    """
    Step 2 only. Loads saved SpendRecords from S3, runs the 3-pass rule engine,
    writes decorated Parquet back to S3.
    Use when you update a rule YAML and want to re-enrich without re-ingesting.
    Next step: POST /pipeline/load
    """
    decorated = enrich.run_from_s3(req.org_id, req.env_id, req.period)
    return {"status": "ok", "rows_enriched": len(decorated), "next": "POST /pipeline/load"}


@app.post("/pipeline/load")
def manual_load(req: PeriodRequest):
    """
    Step 3 only. Loads the decorated Parquet from S3 into DuckDB.
    Use when DuckDB was wiped or the load step failed.
    """
    rows_loaded = load.run_from_s3(req.org_id, req.env_id, req.period)
    return {"status": "ok", "rows_loaded": rows_loaded}


# ── Query endpoints ───────────────────────────────────────────────────────────

@app.get("/reports/cost")
def cost_report(org_id: str, env_id: str, period_start: str, period_end: str, group_by: str = "usage_family"):
    """Aggregated spend for a time range (one total per group), grouped by any column (default: usage_family)."""
    return query.cost_report(org_id, env_id, period_start, period_end, group_by)


@app.get("/reports/cost/daily")
def cost_report_daily(org_id: str, env_id: str, period_start: str, period_end: str, group_by: str = "usage_family"):
    """Day-by-day spend time series for a time range; each day broken down by group_by (default: usage_family)."""
    return query.cost_report_daily(org_id, env_id, period_start, period_end, group_by)


@app.get("/recommendations")
def recommendations(org_id: str, env_id: str):
    """Rightsizing + idle resource list, ranked by potential saving."""
    return query.recommendations(org_id, env_id)


@app.get("/forecast")
def forecast(org_id: str, env_id: str, period_start: str, period_end: str):
    """Linear end-of-period spend projection based on daily actuals."""
    return query.forecast(org_id, env_id, period_start, period_end)
