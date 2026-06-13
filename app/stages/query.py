"""
Stage 4 — Query

All read queries against DuckDB. Every query is automatically scoped to
(org_id, env_id) — one tenant cannot see another's data.

Three query types:
  cost_report     → grouped spend for a time range
  recommendations → rightsizing + idle resources ranked by saving
  forecast        → linear end-of-period spend projection
"""

import os
from datetime import date
from pathlib import Path

import duckdb

DUCKDB_PATH = os.getenv("DUCKDB_PATH", "/app/data/finops.duckdb")

_ALLOWED_GROUP_BY = {
    "usage_family", "product_code", "region", "team",
    "environment", "cost_type", "operation", "usage_type",
}

# Compute rows with avg_usage below this threshold are flagged for rightsizing
_RIGHTSIZING_THRESHOLD = 5.0


def _today() -> date:
    return date.today()


def _connect() -> duckdb.DuckDBPyConnection:
    db_path = Path(DUCKDB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(db_path))


# ── cost_report ───────────────────────────────────────────────────────────────

def cost_report(
    org_id: str,
    env_id: str,
    period_start: str,
    period_end: str,
    group_by: str = "usage_family",
) -> dict:
    if group_by not in _ALLOWED_GROUP_BY:
        raise ValueError(f"group_by must be one of: {sorted(_ALLOWED_GROUP_BY)}")

    sql = f"""
        SELECT {group_by}                                          AS group_key,
               ROUND(SUM(adjusted_cost),  2)                      AS total_cost,
               ROUND(SUM(unblended_cost), 2)                      AS list_cost,
               ROUND(SUM(unblended_cost) - SUM(adjusted_cost), 2) AS total_savings,
               COUNT(*)                                           AS line_items
        FROM cost_and_usage
        WHERE org_id = ? AND env_id = ?
          AND billing_period_start >= CAST(? AS DATE)
          AND billing_period_end   <= CAST(? AS DATE)
        GROUP BY {group_by}
        ORDER BY total_cost DESC
    """
    con = _connect()
    try:
        rows = con.execute(sql, [org_id, env_id, period_start, period_end]).fetchall()
    finally:
        con.close()

    cols = ["group_key", "total_cost", "list_cost", "total_savings", "line_items"]
    return {
        "group_by":     group_by,
        "period_start": period_start,
        "period_end":   period_end,
        "rows":         [dict(zip(cols, r)) for r in rows],
    }


# ── cost_report_daily ─────────────────────────────────────────────────────────

def cost_report_daily(
    org_id: str,
    env_id: str,
    period_start: str,
    period_end: str,
    group_by: str = "usage_family",
) -> dict:
    """Per-day spend time series; each day is broken down by `group_by`."""
    if group_by not in _ALLOWED_GROUP_BY:
        raise ValueError(f"group_by must be one of: {sorted(_ALLOWED_GROUP_BY)}")

    sql = f"""
        SELECT CAST(usage_date AS VARCHAR)                        AS date,
               {group_by}                                         AS group_key,
               ROUND(SUM(adjusted_cost),  2)                      AS total_cost,
               ROUND(SUM(unblended_cost), 2)                      AS list_cost,
               ROUND(SUM(unblended_cost) - SUM(adjusted_cost), 2) AS total_savings,
               COUNT(*)                                           AS line_items
        FROM cost_and_usage
        WHERE org_id = ? AND env_id = ?
          AND usage_date >= CAST(? AS DATE)
          AND usage_date <= CAST(? AS DATE)
        GROUP BY usage_date, {group_by}
        ORDER BY usage_date, total_cost DESC
    """
    con = _connect()
    try:
        rows = con.execute(sql, [org_id, env_id, period_start, period_end]).fetchall()
    finally:
        con.close()

    cols = ["date", "group_key", "total_cost", "list_cost", "total_savings", "line_items"]
    return {
        "group_by":     group_by,
        "granularity":  "daily",
        "period_start": period_start,
        "period_end":   period_end,
        "rows":         [dict(zip(cols, r)) for r in rows],
    }


# ── recommendations ───────────────────────────────────────────────────────────

def recommendations(org_id: str, env_id: str) -> list[dict]:
    rightsizing_sql = """
        SELECT resource_id,
               usage_type,
               region,
               ROUND(SUM(adjusted_cost), 2)  AS adjusted_cost,
               ROUND(AVG(usage_amount),  4)  AS avg_usage,
               'rightsizing'                 AS reason,
               ROUND(SUM(adjusted_cost) * 0.5, 2) AS potential_saving
        FROM cost_and_usage
        WHERE org_id = ? AND env_id = ?
          AND usage_family = 'Compute'
          AND resource_id IS NOT NULL
          AND usage_amount < ?
          AND adjusted_cost > 0
        GROUP BY resource_id, usage_type, region
        ORDER BY potential_saving DESC
    """

    idle_sql = """
        SELECT resource_id,
               usage_type,
               region,
               ROUND(SUM(adjusted_cost), 2)  AS adjusted_cost,
               0.0                           AS avg_usage,
               'idle'                        AS reason,
               ROUND(SUM(adjusted_cost), 2)  AS potential_saving
        FROM cost_and_usage
        WHERE org_id = ? AND env_id = ?
          AND usage_amount = 0
          AND adjusted_cost > 0
          AND resource_id IS NOT NULL
        GROUP BY resource_id, usage_type, region
        ORDER BY potential_saving DESC
    """

    cols = ["resource_id", "usage_type", "region",
            "adjusted_cost", "avg_usage", "reason", "potential_saving"]
    con = _connect()
    try:
        rs   = con.execute(rightsizing_sql, [org_id, env_id, _RIGHTSIZING_THRESHOLD]).fetchall()
        idle = con.execute(idle_sql, [org_id, env_id]).fetchall()
    finally:
        con.close()

    all_rows = [dict(zip(cols, r)) for r in rs + idle]
    all_rows.sort(key=lambda r: r["potential_saving"], reverse=True)
    return all_rows


# ── forecast ──────────────────────────────────────────────────────────────────

def forecast(
    org_id: str,
    env_id: str,
    period_start: str,
    period_end: str,
) -> dict:
    start = date.fromisoformat(period_start)
    end   = date.fromisoformat(period_end)
    today = _today()
    as_of = min(today, end)   # never count usage beyond the period end

    # Actuals-to-date = costs whose usage_date has actually occurred (≤ as_of).
    # Filtering on usage_date (not the billing-period month) makes "to date" real,
    # so the run-rate excludes any costs dated in the future.
    sql = """
        SELECT ROUND(SUM(adjusted_cost), 2) AS total_actuals
        FROM cost_and_usage
        WHERE org_id = ? AND env_id = ?
          AND usage_date >= CAST(? AS DATE)
          AND usage_date <= CAST(? AS DATE)
    """
    con = _connect()
    try:
        row = con.execute(sql, [org_id, env_id, period_start, as_of.isoformat()]).fetchone()
    finally:
        con.close()

    total_actuals = float(row[0]) if row and row[0] is not None else 0.0

    days_elapsed   = max((as_of - start).days, 1)
    days_remaining = max((end - today).days, 0)
    daily_avg      = round(total_actuals / days_elapsed, 4)
    projected      = round(total_actuals + daily_avg * days_remaining, 2)

    return {
        "period_start":    period_start,
        "period_end":      period_end,
        "actuals_to_date": total_actuals,
        "daily_avg":       daily_avg,
        "days_elapsed":    days_elapsed,
        "days_remaining":  days_remaining,
        "projected_total": projected,
    }
