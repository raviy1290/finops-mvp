"""
Stage 1 — Ingest

Reads the CUR Parquet file from S3 and parses every row into a SpendRecord.
Saves the parsed SpendRecords as JSON back to S3 so Stage 2 (enrich) can
run independently if needed.

S3 paths:
  reads : cur-bucket/cur/{org_id}/{period}/cur.parquet
  writes: platform-bucket/platform/{org_id}/{period}/spend_records.json
"""

import io
import json
from datetime import date

import pyarrow.parquet as pq

from app.s3_client import CUR_BUCKET, PLATFORM_BUCKET, make_s3
from app.schemas.spend_record import SpendRecord


def _parse_row(row: dict, org_id: str, env_id: str) -> SpendRecord:
    # Collect all resourceTags/user:* columns into a flat tags dict
    tags = {
        k.split("resourceTags/user:")[1]: v
        for k, v in row.items()
        if k.startswith("resourceTags/user:") and v
    }

    return SpendRecord(
        org_id=org_id,
        env_id=env_id,
        line_item_id=row["identity/LineItemId"],
        billing_period_start=date.fromisoformat(row["bill/BillingPeriodStartDate"]),
        billing_period_end=date.fromisoformat(row["bill/BillingPeriodEndDate"]),
        # CUR's per-day usage date; fall back to the billing-period start if absent
        usage_date=date.fromisoformat(row.get("lineItem/UsageStartDate") or row["bill/BillingPeriodStartDate"]),
        payer_account_id=row["bill/PayerAccountId"],
        usage_account_id=row["lineItem/UsageAccountId"],
        product_code=row["lineItem/ProductCode"],
        usage_type=row["lineItem/UsageType"],
        operation=row["lineItem/Operation"],
        line_item_type=row["lineItem/LineItemType"],
        usage_amount=float(row["lineItem/UsageAmount"]),
        unblended_cost=float(row["lineItem/UnblendedCost"]),
        resource_id=row.get("lineItem/ResourceId") or None,
        region=row.get("product/region") or None,
        tags=tags,
    )


def run(org_id: str, env_id: str, period_start: str, period_end: str) -> list[SpendRecord]:
    period = period_start[:7]   # YYYY-MM
    s3 = make_s3()

    # 1. Download CUR Parquet from S3
    cur_key = f"cur/{org_id}/{period}/cur.parquet"
    obj = s3.get_object(Bucket=CUR_BUCKET, Key=cur_key)
    buf = io.BytesIO(obj["Body"].read())

    # 2. Parse each Parquet row into a SpendRecord
    table = pq.read_table(buf)
    spend_records = [_parse_row(row, org_id, env_id) for row in table.to_pylist()]

    # 3. Save to S3 so Stage 2 can re-run without re-parsing
    save_key = f"platform/{org_id}/{period}/spend_records.json"
    payload = json.dumps([rec.model_dump(mode="json") for rec in spend_records]).encode()
    s3.put_object(Bucket=PLATFORM_BUCKET, Key=save_key, Body=payload)

    return spend_records
