import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))

from app.schemas.enriched_spend_record import EnrichedSpendRecord
from app.stages.load import _DDL, _rows_to_arrow
from app.stages.query import cost_report, cost_report_daily, forecast, recommendations

# ── Helpers ───────────────────────────────────────────────────────────────────

BASE = dict(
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
    return EnrichedSpendRecord(**{**BASE, **kwargs})


def _seed(db_path: str, rows: list[EnrichedSpendRecord]) -> None:
    con = duckdb.connect(db_path)
    con.execute(_DDL)
    con.register("_staged", _rows_to_arrow(rows))
    con.execute("INSERT INTO cost_and_usage SELECT * FROM _staged")
    con.close()


@pytest.fixture
def db(tmp_path):
    p = str(tmp_path / "test.duckdb")
    rows = [
        _row(line_item_id="L1", product_code="AmazonEC2",   usage_family="Compute",
             unblended_cost=100.0, adjusted_cost=88.0,  usage_amount=22.0,
             resource_id="i-001", team="backend", usage_date=date(2024, 1, 1)),
        _row(line_item_id="L2", product_code="AmazonS3",    usage_family="Storage",
             unblended_cost=40.0,  adjusted_cost=36.0,  usage_amount=500.0,
             resource_id="bucket-1", team="frontend", usage_date=date(2024, 1, 1)),
        _row(line_item_id="L3", product_code="AmazonEC2",   usage_family="Compute",
             unblended_cost=50.0,  adjusted_cost=44.0,  usage_amount=2.0,
             resource_id="i-002", team="backend", usage_date=date(2024, 1, 2)),  # low usage → rightsizing
        _row(line_item_id="L4", product_code="AmazonRDS",   usage_family="Compute",
             unblended_cost=20.0,  adjusted_cost=18.0,  usage_amount=0.0,
             resource_id="db-001", team="data", usage_date=date(2024, 1, 2)),    # zero usage → idle
    ]
    _seed(p, rows)
    return p


# ── cost_report ───────────────────────────────────────────────────────────────

def test_cost_report_returns_structure(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-001", "env-prod", "2024-01-01", "2024-01-31")
    assert "rows" in result
    assert result["group_by"] == "usage_family"
    assert result["period_start"] == "2024-01-01"


def test_cost_report_sums_correctly(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-001", "env-prod", "2024-01-01", "2024-01-31")
    rows = {r["group_key"]: r for r in result["rows"]}
    # Compute: L1 (88) + L3 (44) + L4 (18) = 150
    assert rows["Compute"]["total_cost"] == 150.0
    assert rows["Storage"]["total_cost"] == 36.0


def test_cost_report_group_by_team(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-001", "env-prod", "2024-01-01", "2024-01-31", group_by="team")
    keys = {r["group_key"] for r in result["rows"]}
    assert "backend" in keys
    assert "frontend" in keys


def test_cost_report_savings(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-001", "env-prod", "2024-01-01", "2024-01-31")
    rows = {r["group_key"]: r for r in result["rows"]}
    # Storage: list 40 - adjusted 36 = 4
    assert rows["Storage"]["total_savings"] == 4.0


def test_cost_report_invalid_group_by(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        with pytest.raises(ValueError, match="group_by must be one of"):
            cost_report("org-001", "env-prod", "2024-01-01", "2024-01-31", group_by="DROP TABLE")


def test_cost_report_tenant_isolation(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-OTHER", "env-prod", "2024-01-01", "2024-01-31")
    assert result["rows"] == []


def test_cost_report_empty_range(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report("org-001", "env-prod", "2023-01-01", "2023-01-31")
    assert result["rows"] == []


# ── cost_report_daily ─────────────────────────────────────────────────────────

def test_cost_report_daily_structure(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report_daily("org-001", "env-prod", "2024-01-01", "2024-01-31")
    assert result["granularity"] == "daily"
    assert result["group_by"] == "usage_family"
    assert all("date" in r for r in result["rows"])


def test_cost_report_daily_splits_by_day(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report_daily("org-001", "env-prod", "2024-01-01", "2024-01-31")
    dates = {r["date"] for r in result["rows"]}
    assert dates == {"2024-01-01", "2024-01-02"}
    # 2024-01-01: Compute=L1(88), Storage=L2(36); 2024-01-02: Compute=L3(44)+L4(18)=62
    by = {(r["date"], r["group_key"]): r["total_cost"] for r in result["rows"]}
    assert by[("2024-01-01", "Compute")] == 88.0
    assert by[("2024-01-01", "Storage")] == 36.0
    assert by[("2024-01-02", "Compute")] == 62.0


def test_cost_report_daily_invalid_group_by(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        with pytest.raises(ValueError, match="group_by must be one of"):
            cost_report_daily("org-001", "env-prod", "2024-01-01", "2024-01-31", group_by="DROP TABLE")


def test_cost_report_daily_tenant_isolation(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        result = cost_report_daily("org-OTHER", "env-prod", "2024-01-01", "2024-01-31")
    assert result["rows"] == []


# ── recommendations ───────────────────────────────────────────────────────────

def test_recommendations_returns_list(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-001", "env-prod")
    assert isinstance(recs, list)


def test_recommendations_rightsizing_flagged(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-001", "env-prod")
    rightsizing = [r for r in recs if r["reason"] == "rightsizing"]
    ids = {r["resource_id"] for r in rightsizing}
    assert "i-002" in ids   # usage_amount=2.0 < threshold 5.0


def test_recommendations_high_usage_not_flagged(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-001", "env-prod")
    ids = {r["resource_id"] for r in recs}
    assert "i-001" not in ids   # usage_amount=22.0 > threshold


def test_recommendations_idle_flagged(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-001", "env-prod")
    idle = [r for r in recs if r["reason"] == "idle"]
    ids = {r["resource_id"] for r in idle}
    assert "db-001" in ids   # usage_amount=0 but cost > 0


def test_recommendations_sorted_by_saving(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-001", "env-prod")
    savings = [r["potential_saving"] for r in recs]
    assert savings == sorted(savings, reverse=True)


def test_recommendations_empty_for_unknown_tenant(db):
    with patch("app.stages.query.DUCKDB_PATH", db):
        recs = recommendations("org-OTHER", "env-prod")
    assert recs == []


# ── forecast ──────────────────────────────────────────────────────────────────

def test_forecast_mid_month(db):
    """10 days into a 31-day month: project the remaining 21 days."""
    mid = date(2024, 1, 11)  # 10 days elapsed (Jan 1 → Jan 11)
    with patch("app.stages.query.DUCKDB_PATH", db), \
         patch("app.stages.query._today", return_value=mid):
        result = forecast("org-001", "env-prod", "2024-01-01", "2024-01-31")

    assert result["days_elapsed"] == 10
    assert result["days_remaining"] == 20
    assert result["actuals_to_date"] == pytest.approx(186.0)  # 88+36+44+18
    daily = round(186.0 / 10, 4)
    assert result["daily_avg"] == pytest.approx(daily)
    assert result["projected_total"] == pytest.approx(round(186.0 + daily * 20, 2))


def test_forecast_period_complete(db):
    """After period_end days_remaining should be 0 and projected = actuals."""
    after = date(2024, 2, 5)
    with patch("app.stages.query.DUCKDB_PATH", db), \
         patch("app.stages.query._today", return_value=after):
        result = forecast("org-001", "env-prod", "2024-01-01", "2024-01-31")

    assert result["days_remaining"] == 0
    assert result["projected_total"] == result["actuals_to_date"]


def test_forecast_structure(db):
    today = date(2024, 1, 15)
    with patch("app.stages.query.DUCKDB_PATH", db), \
         patch("app.stages.query._today", return_value=today):
        result = forecast("org-001", "env-prod", "2024-01-01", "2024-01-31")

    for key in ("period_start", "period_end", "actuals_to_date",
                "daily_avg", "days_elapsed", "days_remaining", "projected_total"):
        assert key in result


def test_forecast_excludes_future_usage_dates(tmp_path):
    """Costs dated after 'today' are NOT counted as actuals-to-date (real run-rate)."""
    p = str(tmp_path / "fc.duckdb")
    rows = [
        _row(line_item_id="past",   usage_date=date(2024, 1, 5),  adjusted_cost=50.0,  unblended_cost=50.0),
        _row(line_item_id="future", usage_date=date(2024, 1, 20), adjusted_cost=999.0, unblended_cost=999.0),
    ]
    _seed(p, rows)
    today = date(2024, 1, 10)  # the Jan-20 cost has not happened yet
    with patch("app.stages.query.DUCKDB_PATH", p), \
         patch("app.stages.query._today", return_value=today):
        result = forecast("org-001", "env-prod", "2024-01-01", "2024-01-31")
    assert result["actuals_to_date"] == 50.0          # only the Jan-5 cost
    daily = round(50.0 / 9, 4)                          # days_elapsed = Jan10 - Jan1 = 9
    assert result["daily_avg"] == pytest.approx(daily)
    assert result["projected_total"] == pytest.approx(round(50.0 + daily * 21, 2))  # 21 days remaining


def test_forecast_no_data():
    """Empty database returns zero actuals and zero projection."""
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "empty.duckdb")
        con = duckdb.connect(db_path)
        con.execute(_DDL)
        con.close()
        today = date(2024, 1, 15)
        with patch("app.stages.query.DUCKDB_PATH", db_path), \
             patch("app.stages.query._today", return_value=today):
            result = forecast("org-001", "env-prod", "2024-01-01", "2024-01-31")
    assert result["actuals_to_date"] == 0.0
    assert result["projected_total"] == 0.0
