import io
import json
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).parents[2]))

from app.stages.ingest import _parse_row, run

# ── helpers ───────────────────────────────────────────────────────────────────

def _make_parquet(rows: list[dict]) -> bytes:
    table = pa.Table.from_pylist(rows)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


SAMPLE_ROW = {
    "identity/LineItemId":           "line-001",
    "bill/BillingPeriodStartDate":   "2024-01-01",
    "bill/BillingPeriodEndDate":     "2024-01-31",
    "lineItem/UsageStartDate":       "2024-01-15",
    "bill/PayerAccountId":           "123456789012",
    "lineItem/UsageAccountId":       "123456789012",
    "lineItem/ProductCode":          "AmazonEC2",
    "lineItem/UsageType":            "BoxUsage:m5.large",
    "lineItem/Operation":            "RunInstances",
    "lineItem/LineItemType":         "Usage",
    "lineItem/UsageAmount":          22.5,
    "lineItem/UnblendedCost":        2.16,
    "lineItem/ResourceId":           "i-0abc123",
    "product/region":                "us-east-1",
    "resourceTags/user:team":        "backend",
    "resourceTags/user:environment": "prod",
    "_org_id":                       "org-001",
    "_env_id":                       "env-prod",
}


# ── _parse_row ─────────────────────────────────────────────────────────────────

def test_parse_row_maps_fields():
    record = _parse_row(SAMPLE_ROW, "org-001", "env-prod")
    assert record.org_id == "org-001"
    assert record.env_id == "env-prod"
    assert record.line_item_id == "line-001"
    assert record.billing_period_start == date(2024, 1, 1)
    assert record.billing_period_end == date(2024, 1, 31)
    assert record.usage_date == date(2024, 1, 15)
    assert record.product_code == "AmazonEC2"
    assert record.usage_amount == 22.5
    assert record.unblended_cost == 2.16
    assert record.resource_id == "i-0abc123"
    assert record.region == "us-east-1"


def test_parse_row_collects_tags():
    record = _parse_row(SAMPLE_ROW, "org-001", "env-prod")
    assert record.tags == {"team": "backend", "environment": "prod"}


def test_parse_row_empty_tags_become_untagged():
    row = {**SAMPLE_ROW, "resourceTags/user:team": "", "resourceTags/user:environment": ""}
    record = _parse_row(row, "org-001", "env-prod")
    assert record.tags == {}


def test_parse_row_missing_resource_id_is_none():
    row = {**SAMPLE_ROW, "lineItem/ResourceId": ""}
    record = _parse_row(row, "org-001", "env-prod")
    assert record.resource_id is None


# ── run() ──────────────────────────────────────────────────────────────────────

def test_run_returns_spend_records():
    parquet_bytes = _make_parquet([SAMPLE_ROW])

    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(parquet_bytes)}

    with patch("app.stages.ingest.make_s3", return_value=mock_s3):
        result = run("org-001", "env-prod", "2024-01-01", "2024-01-31")

    assert len(result) == 1
    assert result[0].product_code == "AmazonEC2"


def test_run_saves_spend_records_to_s3():
    parquet_bytes = _make_parquet([SAMPLE_ROW])

    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(parquet_bytes)}

    with patch("app.stages.ingest.make_s3", return_value=mock_s3):
        run("org-001", "env-prod", "2024-01-01", "2024-01-31")

    # Verify it uploaded the spend_records JSON to the right S3 key
    call_kwargs = mock_s3.put_object.call_args.kwargs
    assert call_kwargs["Key"] == "platform/org-001/2024-01/spend_records.json"
    saved = json.loads(call_kwargs["Body"].decode())
    assert len(saved) == 1
    assert saved[0]["product_code"] == "AmazonEC2"


def test_run_uses_correct_cur_key():
    parquet_bytes = _make_parquet([SAMPLE_ROW])

    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(parquet_bytes)}

    with patch("app.stages.ingest.make_s3", return_value=mock_s3):
        run("org-001", "env-prod", "2024-01-01", "2024-01-31")

    call_kwargs = mock_s3.get_object.call_args.kwargs
    assert call_kwargs["Key"] == "cur/org-001/2024-01/cur.parquet"
