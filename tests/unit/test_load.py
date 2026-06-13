import io
import json
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))

from app.schemas.enriched_spend_record import EnrichedSpendRecord
from app.stages.load import _rows_to_arrow, run, run_from_s3

# ── Fixtures ──────────────────────────────────────────────────────────────────

BASE_RECORD = dict(
    org_id="org-001", env_id="env-prod",
    line_item_id="line-001",
    billing_period_start=date(2024, 1, 1),
    billing_period_end=date(2024, 1, 31),
    usage_date=date(2024, 1, 1),
    usage_account_id="123456789012",
    payer_account_id="123456789012",
    product_code="AmazonEC2",
    usage_type="BoxUsage:m5.large",
    operation="RunInstances",
    line_item_type="Usage",
    usage_amount=22.0,
    unblended_cost=100.0,
    resource_id="i-abc",
    region="us-east-1",
    tags={"team": "backend"},
)

BASE_DECORATED = dict(
    **BASE_RECORD,
    usage_family="Compute",
    adjusted_cost=88.0,
    discount_pct=12.0,
    pricing_description="EDP Compute",
    team="backend",
    environment="prod",
    cost_type="direct",
    is_untagged=False,
)


def _row(**kwargs) -> EnrichedSpendRecord:
    return EnrichedSpendRecord(**{**BASE_DECORATED, **kwargs})


# ── _rows_to_arrow ─────────────────────────────────────────────────────────────

def test_rows_to_arrow_produces_table():
    rows = [_row()]
    table = _rows_to_arrow(rows)
    assert table.num_rows == 1


def test_rows_to_arrow_serialises_dates_as_strings():
    rows = [_row()]
    table = _rows_to_arrow(rows)
    rec = table.to_pylist()[0]
    assert rec["billing_period_start"] == "2024-01-01"
    assert rec["billing_period_end"] == "2024-01-31"


def test_rows_to_arrow_serialises_tags_as_json():
    rows = [_row()]
    table = _rows_to_arrow(rows)
    rec = table.to_pylist()[0]
    assert json.loads(rec["tags"]) == {"team": "backend"}


def test_rows_to_arrow_empty_tags():
    rows = [_row(tags={})]
    table = _rows_to_arrow(rows)
    rec = table.to_pylist()[0]
    assert json.loads(rec["tags"]) == {}


# ── run() — against a real in-memory DuckDB ───────────────────────────────────

@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "test.duckdb")


def test_run_returns_row_count(tmp_db):
    rows = [_row(), _row(line_item_id="line-002")]
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        count = run("org-001", "env-prod", rows)
    assert count == 2


def test_run_creates_table(tmp_db):
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        run("org-001", "env-prod", [_row()])
    con = duckdb.connect(tmp_db)
    tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
    con.close()
    assert "cost_and_usage" in tables


def test_run_rows_in_db(tmp_db):
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        run("org-001", "env-prod", [_row()])
    con = duckdb.connect(tmp_db)
    rows = con.execute("SELECT product_code, adjusted_cost FROM cost_and_usage").fetchall()
    con.close()
    assert rows == [("AmazonEC2", 88.0)]


def test_run_idempotent_reload(tmp_db):
    """Running twice should not double the rows."""
    row = _row()
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        run("org-001", "env-prod", [row])
        count = run("org-001", "env-prod", [row])
    assert count == 1


def test_run_different_orgs_isolated(tmp_db):
    """Rows from different orgs must not be deleted by each other's load."""
    row_a = _row(org_id="org-A", env_id="env-prod")
    row_b = _row(org_id="org-B", env_id="env-prod", line_item_id="line-002")
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        run("org-A", "env-prod", [row_a])
        run("org-B", "env-prod", [row_b])

    con = duckdb.connect(tmp_db)
    total = con.execute("SELECT COUNT(*) FROM cost_and_usage").fetchone()[0]
    con.close()
    assert total == 2


def test_run_empty_rows_returns_zero(tmp_db):
    with patch("app.stages.load.DUCKDB_PATH", tmp_db):
        count = run("org-001", "env-prod", [])
    assert count == 0


# ── run_from_s3() ─────────────────────────────────────────────────────────────

def _make_parquet_bytes(rows: list[EnrichedSpendRecord]) -> bytes:
    records = [r.model_dump(mode="json") for r in rows]
    for rec in records:
        rec["billing_period_start"] = str(rec["billing_period_start"])
        rec["billing_period_end"]   = str(rec["billing_period_end"])
        rec["tags"]                 = json.dumps(rec["tags"])
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(records), buf)
    return buf.getvalue()


def test_run_from_s3_calls_correct_key(tmp_db):
    parquet_bytes = _make_parquet_bytes([_row()])
    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(parquet_bytes)}

    with patch("app.stages.load.make_s3", return_value=mock_s3), \
         patch("app.stages.load.DUCKDB_PATH", tmp_db):
        run_from_s3("org-001", "env-prod", "2024-01")

    call_kwargs = mock_s3.get_object.call_args.kwargs
    assert call_kwargs["Key"] == "platform/org-001/2024-01/decorated.parquet"


def test_run_from_s3_loads_rows(tmp_db):
    parquet_bytes = _make_parquet_bytes([_row(), _row(line_item_id="line-002")])
    mock_s3 = MagicMock()
    mock_s3.get_object.return_value = {"Body": io.BytesIO(parquet_bytes)}

    with patch("app.stages.load.make_s3", return_value=mock_s3), \
         patch("app.stages.load.DUCKDB_PATH", tmp_db):
        count = run_from_s3("org-001", "env-prod", "2024-01")

    assert count == 2
