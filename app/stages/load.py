"""
Stage 3 — Load

Inserts enriched EnrichedSpendRecords into the DuckDB table `cost_and_usage`.
Load is idempotent: existing rows for (org_id, env_id) are deleted before
each insert so re-running Stage 3 after a rule change is always safe.

DuckDB path : /app/data/finops.duckdb  (override via DUCKDB_PATH env var)

S3 reads     : platform-bucket/platform/{org_id}/{period}/decorated.parquet
"""

import io
import json
import os
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from app.s3_client import PLATFORM_BUCKET, make_s3
from app.schemas.enriched_spend_record import EnrichedSpendRecord

DUCKDB_PATH = os.getenv("DUCKDB_PATH", "/app/data/finops.duckdb")

_DDL = """
CREATE TABLE IF NOT EXISTS cost_and_usage (
    org_id                VARCHAR NOT NULL,
    env_id                VARCHAR NOT NULL,
    line_item_id          VARCHAR NOT NULL,
    billing_period_start  DATE    NOT NULL,
    billing_period_end    DATE    NOT NULL,
    usage_date            DATE    NOT NULL,
    usage_account_id      VARCHAR NOT NULL,
    payer_account_id      VARCHAR NOT NULL,
    product_code          VARCHAR NOT NULL,
    usage_type            VARCHAR NOT NULL,
    operation             VARCHAR NOT NULL,
    line_item_type        VARCHAR NOT NULL,
    usage_amount          DOUBLE  NOT NULL,
    unblended_cost        DOUBLE  NOT NULL,
    resource_id           VARCHAR,
    region                VARCHAR,
    tags                  VARCHAR NOT NULL,
    usage_family          VARCHAR NOT NULL,
    adjusted_cost         DOUBLE  NOT NULL,
    discount_pct          DOUBLE  NOT NULL,
    pricing_description   VARCHAR NOT NULL,
    team                  VARCHAR NOT NULL,
    environment           VARCHAR NOT NULL,
    cost_type             VARCHAR NOT NULL,
    is_untagged           BOOLEAN NOT NULL
)
"""


def _rows_to_arrow(rows: list[EnrichedSpendRecord]) -> pa.Table:
    records = [r.model_dump(mode="json") for r in rows]
    for rec in records:
        rec["billing_period_start"] = str(rec["billing_period_start"])
        rec["billing_period_end"]   = str(rec["billing_period_end"])
        rec["usage_date"]           = str(rec["usage_date"])
        rec["tags"]                 = json.dumps(rec["tags"])
    return pa.Table.from_pylist(records)


def run(org_id: str, env_id: str, rows: list[EnrichedSpendRecord]) -> int:
    if not rows:
        return 0

    table = _rows_to_arrow(rows)

    db_path = Path(DUCKDB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(_DDL)
        con.execute(
            "DELETE FROM cost_and_usage WHERE org_id = ? AND env_id = ?",
            [org_id, env_id],
        )
        con.register("_staged", table)
        con.execute("INSERT INTO cost_and_usage SELECT * FROM _staged")
        count = con.execute(
            "SELECT COUNT(*) FROM cost_and_usage WHERE org_id = ? AND env_id = ?",
            [org_id, env_id],
        ).fetchone()[0]
    finally:
        con.close()

    return count


def run_from_s3(org_id: str, env_id: str, period: str) -> int:
    """Manual trigger: load decorated Parquet from S3 directly into DuckDB."""
    key = f"platform/{org_id}/{period}/decorated.parquet"
    obj = make_s3().get_object(Bucket=PLATFORM_BUCKET, Key=key)
    parquet_bytes = obj["Body"].read()

    arrow_table = pq.read_table(io.BytesIO(parquet_bytes))
    records = arrow_table.to_pylist()

    rows = []
    for rec in records:
        rec["tags"] = json.loads(rec["tags"])
        rows.append(EnrichedSpendRecord(**rec))

    return run(org_id, env_id, rows)
