"""
Stage 2 — Enrich

Runs three YAML-driven rule passes over a list of SpendRecords and produces
EnrichedSpendRecords. Writes the result as Parquet to S3 so Stage 3 (load) can
run independently if needed.

S3 paths:
  reads : platform-bucket/platform/{org_id}/{period}/spend_records.json
  writes: platform-bucket/platform/{org_id}/{period}/decorated.parquet

Rule passes (in order):
  Pass 1 — rules/vendor_categorization.yaml
            field operators on SpendRecord attrs → usage_family

  Pass 2 — rules/customer_pricing.yaml
            matches on usage_family (from Pass 1) → adjusted_cost, discount_pct

  Pass 3 — rules/business_mappings.yaml
            matches on tag.* values → team, environment, cost_type
            falls back to "_untagged" when no rule matches
"""

import io
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from app.s3_client import PLATFORM_BUCKET, make_s3
from app.schemas.enriched_spend_record import EnrichedSpendRecord
from app.schemas.spend_record import SpendRecord

RULES_DIR = Path(__file__).parents[2] / "rules"


# ── Rule engine ───────────────────────────────────────────────────────────────

def _load_yaml(filename: str) -> dict:
    with open(RULES_DIR / filename) as f:
        return yaml.safe_load(f)


def _get_field(record: SpendRecord, field: str, extra: dict) -> str:
    """Resolve a field name to its value on a SpendRecord (or extra pass-through dict)."""
    if field.startswith("tag."):
        return record.tags.get(field[4:], "")
    if field in extra:
        return str(extra[field])
    return str(getattr(record, field, ""))


def _matches(condition: dict, record: SpendRecord, extra: dict) -> bool:
    actual = _get_field(record, condition["field"], extra)
    op     = condition["op"]
    value  = str(condition["value"])

    if op == "eq":
        return actual == value
    if op == "ne":
        return actual != value
    if op == "contains":
        return value in actual
    if op == "starts_with":
        return actual.startswith(value)
    return False


def _apply_rules(rules: list[dict], record: SpendRecord, extra: dict | None = None) -> dict | None:
    """First-match-wins. Empty conditions list = unconditional default."""
    extra = extra or {}
    for rule in rules:
        if all(_matches(c, record, extra) for c in rule.get("conditions", [])):
            return rule["result"]
    return None


# ── Passes ────────────────────────────────────────────────────────────────────

def _pass1_vendor(record: SpendRecord, rules: list[dict]) -> str:
    result = _apply_rules(rules, record)
    return result["usage_family"] if result else "Other"


def _pass2_pricing(record: SpendRecord, usage_family: str, rules: list[dict]) -> tuple[float, float, str]:
    result = _apply_rules(rules, record, extra={"usage_family": usage_family})
    if result:
        discount_pct = float(result["discount_pct"])
        description  = result["pricing_description"]
    else:
        discount_pct = 0.0
        description  = "List Price"
    adjusted_cost = round(record.unblended_cost * (1 - discount_pct / 100), 6)
    return adjusted_cost, discount_pct, description


def _pass3_mappings(record: SpendRecord, rules: list[dict], untagged: str) -> tuple[str, str, str, bool]:
    result = _apply_rules(rules, record)
    if result:
        team = result["team"]
        return team, result["environment"], result["cost_type"], (team == untagged)
    return untagged, untagged, "unallocated", True


# ── Parquet serialisation ─────────────────────────────────────────────────────

def _to_parquet(rows: list[EnrichedSpendRecord]) -> bytes:
    records = [r.model_dump(mode="json") for r in rows]
    for rec in records:
        # Dates → strings (Parquet-safe)
        rec["billing_period_start"] = str(rec["billing_period_start"])
        rec["billing_period_end"]   = str(rec["billing_period_end"])
        rec["usage_date"]           = str(rec["usage_date"])
        # tags dict → JSON string (pyarrow can't write empty struct types)
        rec["tags"] = json.dumps(rec["tags"])
    table = pa.Table.from_pylist(records)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


# ── Public API ────────────────────────────────────────────────────────────────

def run(org_id: str, env_id: str, spend_records: list[SpendRecord]) -> list[EnrichedSpendRecord]:
    vendor_rules  = _load_yaml("vendor_categorization.yaml")["rules"]
    pricing_rules = _load_yaml("customer_pricing.yaml")["rules"]
    mapping_cfg   = _load_yaml("business_mappings.yaml")
    mapping_rules = mapping_cfg["rules"]
    untagged      = mapping_cfg.get("untagged_fallback", "_untagged")

    rows: list[EnrichedSpendRecord] = []
    for record in spend_records:
        usage_family                       = _pass1_vendor(record, vendor_rules)
        adjusted_cost, discount_pct, desc  = _pass2_pricing(record, usage_family, pricing_rules)
        team, environment, cost_type, is_u = _pass3_mappings(record, mapping_rules, untagged)

        rows.append(EnrichedSpendRecord(
            **record.model_dump(),
            usage_family=usage_family,
            adjusted_cost=adjusted_cost,
            discount_pct=discount_pct,
            pricing_description=desc,
            team=team,
            environment=environment,
            cost_type=cost_type,
            is_untagged=is_u,
        ))

    # Save decorated Parquet to S3 so Stage 3 can re-run independently
    period  = str(spend_records[0].billing_period_start)[:7]   # YYYY-MM
    s3_key  = f"platform/{org_id}/{period}/decorated.parquet"
    make_s3().put_object(Bucket=PLATFORM_BUCKET, Key=s3_key, Body=_to_parquet(rows))

    return rows


def run_from_s3(org_id: str, env_id: str, period: str) -> list[EnrichedSpendRecord]:
    """Manual trigger: load saved SpendRecords from S3 then enrich."""
    key = f"platform/{org_id}/{period}/spend_records.json"
    obj = make_s3().get_object(Bucket=PLATFORM_BUCKET, Key=key)
    raw = json.loads(obj["Body"].read().decode())
    spend_records = [SpendRecord(**rec) for rec in raw]
    return run(org_id, env_id, spend_records)
