"""
Synthetic AWS CUR generator.
Produces a Parquet file that mirrors real CUR column names and uploads it to LocalStack S3.

Run:  python fixtures/cur_generator.py
Or:   make seed
"""

import io
import os
import random
import uuid
from datetime import date, timedelta

import boto3
import pyarrow as pa
import pyarrow.parquet as pq

# ── Config (from env or defaults) ───────────────────────────────────────────
ENDPOINT   = os.getenv("AWS_ENDPOINT_URL", "http://localhost:4566")
REGION     = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
CUR_BUCKET = os.getenv("CUR_BUCKET", "cur-bucket")
PLT_BUCKET = os.getenv("PLATFORM_BUCKET", "platform-bucket")
ORG_ID     = os.getenv("ORG_ID", "org-001")
ENV_ID     = os.getenv("ENV_ID", "env-prod")

PERIOD_START = date(2024, 1, 1)
PERIOD_END   = date(2024, 1, 31)
ACCOUNT_ID   = "123456789012"

# ── Seed data templates ──────────────────────────────────────────────────────
LINE_ITEMS = [
    # (product_code, usage_type, operation, unit_cost, team, env)
    ("AmazonEC2", "BoxUsage:m5.large",   "RunInstances",        0.096,  "backend",  "prod"),
    ("AmazonEC2", "BoxUsage:m5.large",   "RunInstances",        0.096,  "backend",  "prod"),
    ("AmazonEC2", "BoxUsage:m5.xlarge",  "RunInstances",        0.192,  "backend",  "staging"),
    ("AmazonEC2", "BoxUsage:t3.micro",   "RunInstances",        0.0104, "platform", "prod"),
    ("AmazonEC2", "BoxUsage:t3.micro",   "RunInstances",        0.0104, "platform", "prod"),
    ("AmazonEC2", "BoxUsage:t3.medium",  "RunInstances",        0.0416, "platform", "prod"),
    ("AmazonEC2", "EBS:VolumeUsage.gp3", "CreateVolume-Usage",  0.08,   "backend",  "prod"),
    ("AmazonEC2", "EBS:VolumeUsage.gp3", "CreateVolume-Usage",  0.08,   "platform", "prod"),
    ("AmazonEC2", "DataTransfer-Out-Bytes", "PublicIP-Out",      0.09,   "backend",  "prod"),
    ("AmazonS3",  "TimedStorage-ByteHrs", "StandardStorage",    0.023,  "platform", "prod"),
    ("AmazonS3",  "TimedStorage-ByteHrs", "StandardStorage",    0.023,  "backend",  "prod"),
    ("AmazonS3",  "Requests-Tier1",       "GetObject",          0.005,  "backend",  "prod"),
    ("AWSLambda", "Lambda-GB-Second",     "Invoke",             0.0000166667, "backend", "prod"),
    ("AWSLambda", "Lambda-GB-Second",     "Invoke",             0.0000166667, "backend", "staging"),
    # untagged row — no team/env tags
    ("AmazonEC2", "BoxUsage:m5.large",   "RunInstances",        0.096,  None, None),
]

# Special fixed-identity resources that exercise the optimization recommendations.
# Unlike the templates above (random 20–24h/day usage), these have controlled
# usage so they qualify as savings opportunities:
#   • an oversized compute instance, barely used   → rightsizing candidate (usage < 5h/day)
#   • an orphaned volume, billed but never used     → idle candidate (0 usage, non-zero cost)
# (product_code, usage_type, operation, daily_usage, daily_cost, team, env, resource_id)
SPECIAL_RESOURCES = [
    ("AmazonEC2", "BoxUsage:m5.xlarge",  "RunInstances",       2.0, 0.384, "backend",  "prod", "i-rightsizing-0001"),
    ("AmazonEC2", "EBS:VolumeUsage.gp3", "CreateVolume-Usage", 0.0, 0.50,  "platform", "prod", "vol-idle-0001"),
]


def make_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "test"),
    )


def ensure_buckets(s3):
    for bucket in [CUR_BUCKET, PLT_BUCKET]:
        try:
            s3.create_bucket(Bucket=bucket)
            print(f"  created bucket: {bucket}")
        except s3.exceptions.BucketAlreadyOwnedByYou:
            print(f"  bucket exists:  {bucket}")


def generate_rows():
    rows = []
    rng = random.Random(42)  # deterministic seed for reproducible totals

    for product_code, usage_type, operation, unit_cost, team, env in LINE_ITEMS:
        # Each template produces multiple daily rows across the billing period
        day = PERIOD_START
        while day <= PERIOD_END:
            hours = rng.uniform(20, 24)
            usage_amount = round(hours, 4)
            cost = round(unit_cost * hours, 6)

            tags = {}
            if team:
                tags["team"] = team
            if env:
                tags["environment"] = env

            rows.append({
                "identity/LineItemId":           str(uuid.uuid4()),
                "bill/BillingPeriodStartDate":   str(PERIOD_START),
                "bill/BillingPeriodEndDate":     str(PERIOD_END),
                "lineItem/UsageStartDate":       str(day),
                "bill/PayerAccountId":           ACCOUNT_ID,
                "lineItem/UsageAccountId":       ACCOUNT_ID,
                "lineItem/ProductCode":          product_code,
                "lineItem/UsageType":            usage_type,
                "lineItem/Operation":            operation,
                "lineItem/LineItemType":         "Usage",
                "lineItem/UsageAmount":          usage_amount,
                "lineItem/UnblendedCost":        cost,
                "lineItem/ResourceId":           f"arn:aws:{product_code.lower()}:us-east-1:{ACCOUNT_ID}:resource/{uuid.uuid4().hex[:8]}",
                "product/region":                "us-east-1",
                # Flatten tags as CUR does: resourceTags/user:key
                "resourceTags/user:team":        tags.get("team", ""),
                "resourceTags/user:environment": tags.get("environment", ""),
                # Internal multi-tenancy keys (added by platform, not AWS)
                "_org_id":                       ORG_ID,
                "_env_id":                       ENV_ID,
            })
            day += timedelta(days=1)

    # Fixed-identity special resources (rightsizing + idle) — one row per day so they
    # aggregate by resource_id across the period, just like real billed resources.
    for product_code, usage_type, operation, daily_usage, daily_cost, team, env, resource_id in SPECIAL_RESOURCES:
        day = PERIOD_START
        while day <= PERIOD_END:
            rows.append({
                "identity/LineItemId":           str(uuid.uuid4()),
                "bill/BillingPeriodStartDate":   str(PERIOD_START),
                "bill/BillingPeriodEndDate":     str(PERIOD_END),
                "lineItem/UsageStartDate":       str(day),
                "bill/PayerAccountId":           ACCOUNT_ID,
                "lineItem/UsageAccountId":       ACCOUNT_ID,
                "lineItem/ProductCode":          product_code,
                "lineItem/UsageType":            usage_type,
                "lineItem/Operation":            operation,
                "lineItem/LineItemType":         "Usage",
                "lineItem/UsageAmount":          daily_usage,
                "lineItem/UnblendedCost":        daily_cost,
                "lineItem/ResourceId":           resource_id,
                "product/region":                "us-east-1",
                "resourceTags/user:team":        team or "",
                "resourceTags/user:environment": env or "",
                "_org_id":                       ORG_ID,
                "_env_id":                       ENV_ID,
            })
            day += timedelta(days=1)

    return rows


def rows_to_parquet(rows: list[dict]) -> bytes:
    if not rows:
        raise ValueError("no rows to write")

    schema = pa.schema([
        ("identity/LineItemId",           pa.string()),
        ("bill/BillingPeriodStartDate",   pa.string()),
        ("bill/BillingPeriodEndDate",     pa.string()),
        ("lineItem/UsageStartDate",       pa.string()),
        ("bill/PayerAccountId",           pa.string()),
        ("lineItem/UsageAccountId",       pa.string()),
        ("lineItem/ProductCode",          pa.string()),
        ("lineItem/UsageType",            pa.string()),
        ("lineItem/Operation",            pa.string()),
        ("lineItem/LineItemType",         pa.string()),
        ("lineItem/UsageAmount",          pa.float64()),
        ("lineItem/UnblendedCost",        pa.float64()),
        ("lineItem/ResourceId",           pa.string()),
        ("product/region",                pa.string()),
        ("resourceTags/user:team",        pa.string()),
        ("resourceTags/user:environment", pa.string()),
        ("_org_id",                       pa.string()),
        ("_env_id",                       pa.string()),
    ])

    table = pa.Table.from_pylist(rows, schema=schema)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


def upload(s3, bucket: str, key: str, data: bytes):
    s3.put_object(Bucket=bucket, Key=key, Body=data)
    print(f"  uploaded s3://{bucket}/{key}  ({len(data):,} bytes, {len(data)//1024} KB)")


def main():
    print("=== FinOps seed ===")
    print(f"Endpoint : {ENDPOINT}")
    print(f"Tenant   : org={ORG_ID}  env={ENV_ID}")
    print(f"Period   : {PERIOD_START} → {PERIOD_END}")

    s3 = make_s3_client()

    print("\n[1/3] Ensuring S3 buckets...")
    ensure_buckets(s3)

    print("\n[2/3] Generating synthetic CUR rows...")
    rows = generate_rows()
    print(f"  generated {len(rows):,} rows")
    total = sum(r["lineItem/UnblendedCost"] for r in rows)
    print(f"  total unblended cost: ${total:,.2f}")

    print("\n[3/3] Uploading CUR Parquet to LocalStack S3...")
    parquet_bytes = rows_to_parquet(rows)
    key = f"cur/{ORG_ID}/{PERIOD_START.strftime('%Y-%m')}/cur.parquet"
    upload(s3, CUR_BUCKET, key, parquet_bytes)

    print("\n=== Seed complete ===")
    print("Next: trigger ingestion via POST http://localhost:8002/ingest")
    print(f"Then: GET http://localhost:8005/reports/cost?org_id={ORG_ID}&env_id={ENV_ID}")


if __name__ == "__main__":
    main()
