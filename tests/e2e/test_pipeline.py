"""
End-to-end pipeline test.

Requires LocalStack running at http://localhost:4566.
Start first:  docker compose up localstack -d
Run with:     make e2e   (or: python3 -m pytest tests/e2e/ -v)

Flow:
  fixture: seed CUR Parquet → LocalStack S3
  fixture: POST /ingest via TestClient (runs all 3 stages in-process)
  tests:   assert cost report, untagged rows, recommendations, forecast
"""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))


# ── Skip everything if LocalStack is not reachable ────────────────────────────

def _localstack_up() -> bool:
    try:
        socket.create_connection(("localhost", 4566), timeout=2).close()
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _localstack_up(),
    reason="LocalStack not running on localhost:4566 — run: docker compose up localstack -d",
)


# ── Constants ─────────────────────────────────────────────────────────────────

ORG_ID       = "org-e2e"
ENV_ID       = "env-test"
PERIOD_START = "2024-01-01"
PERIOD_END   = "2024-01-31"
PERIOD       = "2024-01"


# ── Session-scoped fixtures ───────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_db(tmp_path_factory) -> str:
    return str(tmp_path_factory.mktemp("duckdb") / "finops_e2e.duckdb")


@pytest.fixture(scope="module", autouse=True)
def patch_duckdb_path(tmp_db):
    """Point load and query stages at a throwaway DuckDB file."""
    import app.stages.load as load_mod
    import app.stages.query as query_mod
    original_load  = load_mod.DUCKDB_PATH
    original_query = query_mod.DUCKDB_PATH
    load_mod.DUCKDB_PATH  = tmp_db
    query_mod.DUCKDB_PATH = tmp_db
    yield
    load_mod.DUCKDB_PATH  = original_load
    query_mod.DUCKDB_PATH = original_query


@pytest.fixture(scope="module")
def s3_client():
    import boto3
    return boto3.client(
        "s3",
        endpoint_url="http://localhost:4566",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


@pytest.fixture(scope="module", autouse=True)
def seed_cur(s3_client):
    """Upload synthetic CUR Parquet to S3 (generator already includes recommendation targets)."""

    from fixtures.cur_generator import generate_rows, rows_to_parquet

    # Ensure buckets exist
    for bucket in ["cur-bucket", "platform-bucket"]:
        try:
            s3_client.create_bucket(Bucket=bucket)
        except Exception:
            pass  # already exists

    # Base rows from the deterministic generator — already includes the
    # rightsizing + idle special resources the recommendation tests rely on.
    rows = generate_rows()

    parquet_bytes = rows_to_parquet(rows)
    key = f"cur/{ORG_ID}/{PERIOD}/cur.parquet"
    s3_client.put_object(Bucket="cur-bucket", Key=key, Body=parquet_bytes)


@pytest.fixture(scope="module")
def client(patch_duckdb_path):
    from app.main import app
    from fastapi.testclient import TestClient
    return TestClient(app)


@pytest.fixture(scope="module")
def ingest_result(client):
    """Run the full pipeline once; all downstream tests use this result."""
    resp = client.post("/ingest", json={
        "org_id":       ORG_ID,
        "env_id":       ENV_ID,
        "period_start": PERIOD_START,
        "period_end":   PERIOD_END,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


# ── Pipeline tests ────────────────────────────────────────────────────────────

def test_ingest_returns_ok(ingest_result):
    assert ingest_result["status"] == "ok"


def test_ingest_row_counts(ingest_result):
    # 15 templates × 31 days + 2 special resources × 31 days = 527
    assert ingest_result["rows_parsed"] == 527
    assert ingest_result["rows_loaded"] == 527


def test_ingest_elapsed_recorded(ingest_result):
    assert ingest_result["elapsed_ms"] >= 0


# ── Cost report ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def cost_by_family(client, ingest_result):
    resp = client.get("/reports/cost", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
    })
    assert resp.status_code == 200
    return {r["group_key"]: r for r in resp.json()["rows"]}


def test_cost_report_has_compute(cost_by_family):
    assert "Compute" in cost_by_family


def test_cost_report_has_storage(cost_by_family):
    assert "Storage" in cost_by_family


def test_cost_report_total_positive(cost_by_family):
    total = sum(r["total_cost"] for r in cost_by_family.values())
    assert total > 0


def test_cost_report_discount_applied(cost_by_family):
    # adjusted_cost (total_cost) must be less than list_cost for discounted families
    compute = cost_by_family["Compute"]
    assert compute["total_cost"] < compute["list_cost"]


@pytest.fixture(scope="module")
def cost_by_team(client, ingest_result):
    resp = client.get("/reports/cost", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
        "group_by": "team",
    })
    assert resp.status_code == 200
    return {r["group_key"]: r for r in resp.json()["rows"]}


def test_untagged_rows_in_untagged_bucket(cost_by_team):
    """The one untagged line item from the generator must appear under _untagged."""
    assert "_untagged" in cost_by_team


def test_tagged_teams_present(cost_by_team):
    assert "backend" in cost_by_team
    assert "platform" in cost_by_team


def test_cost_report_invalid_group_by_rejected(client, ingest_result):
    resp = client.get("/reports/cost", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
        "group_by": "DROP TABLE cost_and_usage",
    })
    assert resp.status_code == 422  # FastAPI validation or ValueError → 500; accept either
    # Main assertion: the table still exists after the bad request
    good = client.get("/reports/cost", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
    })
    assert good.status_code == 200


# ── Daily cost report ─────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def daily_report(client, ingest_result):
    resp = client.get("/reports/cost/daily", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
    })
    assert resp.status_code == 200
    return resp.json()


def test_daily_report_granularity(daily_report):
    assert daily_report["granularity"] == "daily"


def test_daily_report_covers_all_31_days(daily_report):
    dates = {r["date"] for r in daily_report["rows"]}
    assert len(dates) == 31
    assert "2024-01-01" in dates
    assert "2024-01-31" in dates


def test_daily_report_sums_to_monthly(daily_report, cost_by_family):
    daily_total = sum(r["total_cost"] for r in daily_report["rows"])
    monthly_total = sum(r["total_cost"] for r in cost_by_family.values())
    assert daily_total == pytest.approx(monthly_total, abs=1.0)  # per-day rounding tolerance


# ── Recommendations ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def recs(client, ingest_result):
    resp = client.get("/recommendations", params={"org_id": ORG_ID, "env_id": ENV_ID})
    assert resp.status_code == 200
    return resp.json()


def test_recommendations_non_empty(recs):
    assert len(recs) > 0


def test_recommendations_has_rightsizing(recs):
    reasons = {r["reason"] for r in recs}
    assert "rightsizing" in reasons


def test_recommendations_has_idle(recs):
    reasons = {r["reason"] for r in recs}
    assert "idle" in reasons


def test_recommendations_sorted_descending(recs):
    savings = [r["potential_saving"] for r in recs]
    assert savings == sorted(savings, reverse=True)


def test_recommendations_tenant_isolated(client, ingest_result):
    resp = client.get("/recommendations", params={"org_id": "org-other", "env_id": ENV_ID})
    assert resp.status_code == 200
    assert resp.json() == []


# ── Forecast ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def fc(client, ingest_result):
    resp = client.get("/forecast", params={
        "org_id": ORG_ID, "env_id": ENV_ID,
        "period_start": PERIOD_START, "period_end": PERIOD_END,
    })
    assert resp.status_code == 200
    return resp.json()


def test_forecast_structure(fc):
    for key in ("period_start", "period_end", "actuals_to_date",
                "daily_avg", "days_elapsed", "days_remaining", "projected_total"):
        assert key in fc


def test_forecast_actuals_positive(fc):
    assert fc["actuals_to_date"] > 0


def test_forecast_projected_positive(fc):
    assert fc["projected_total"] > 0


def test_forecast_daily_avg_positive(fc):
    assert fc["daily_avg"] > 0


# ── Manual stage triggers ─────────────────────────────────────────────────────

def test_manual_enrich_trigger(client, ingest_result):
    """POST /pipeline/enrich re-enriches from saved S3 state without error."""
    resp = client.post("/pipeline/enrich", json={
        "org_id": ORG_ID, "env_id": ENV_ID, "period": PERIOD,
    })
    assert resp.status_code == 200
    assert resp.json()["rows_enriched"] == 527


def test_manual_load_trigger(client, ingest_result):
    """POST /pipeline/load re-loads from saved S3 Parquet without error."""
    resp = client.post("/pipeline/load", json={
        "org_id": ORG_ID, "env_id": ENV_ID, "period": PERIOD,
    })
    assert resp.status_code == 200
    assert resp.json()["rows_loaded"] == 527
