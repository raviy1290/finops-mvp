import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))

from app.schemas.spend_record import SpendRecord
from app.stages.enrich import (
    _apply_rules,
    _matches,
    _pass1_vendor,
    _pass2_pricing,
    _pass3_mappings,
    run,
)

# ── Fixtures ──────────────────────────────────────────────────────────────────

BASE = dict(
    org_id="org-001", env_id="env-prod",
    line_item_id="x", billing_period_start=date(2024, 1, 1),
    billing_period_end=date(2024, 1, 31), usage_date=date(2024, 1, 1), usage_account_id="123",
    payer_account_id="123", operation="RunInstances",
    line_item_type="Usage", usage_amount=22.0, unblended_cost=100.0,
    resource_id="i-abc", region="us-east-1",
)

def _record(**kwargs) -> SpendRecord:
    return SpendRecord(**{**BASE, **kwargs})


# ── Rule engine: _matches ─────────────────────────────────────────────────────

def test_matches_eq():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5", tags={})
    assert _matches({"field": "product_code", "op": "eq", "value": "AmazonEC2"}, record, {})

def test_matches_eq_fail():
    record = _record(product_code="AmazonS3", usage_type="x", tags={})
    assert not _matches({"field": "product_code", "op": "eq", "value": "AmazonEC2"}, record, {})

def test_matches_ne():
    record = _record(product_code="AmazonS3", usage_type="x", tags={})
    assert _matches({"field": "product_code", "op": "ne", "value": "AmazonEC2"}, record, {})

def test_matches_contains():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5.large", tags={})
    assert _matches({"field": "usage_type", "op": "contains", "value": "BoxUsage"}, record, {})

def test_matches_starts_with():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5", tags={})
    assert _matches({"field": "usage_type", "op": "starts_with", "value": "BoxUsage"}, record, {})

def test_matches_tag_field():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={"team": "backend"})
    assert _matches({"field": "tag.team", "op": "eq", "value": "backend"}, record, {})

def test_matches_missing_tag_returns_empty():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={})
    assert not _matches({"field": "tag.team", "op": "eq", "value": "backend"}, record, {})

def test_matches_extra_dict():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={})
    assert _matches({"field": "usage_family", "op": "eq", "value": "Compute"}, record, {"usage_family": "Compute"})


# ── Rule engine: _apply_rules ─────────────────────────────────────────────────

def test_apply_rules_first_match_wins():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5", tags={})
    rules = [
        {"conditions": [{"field": "product_code", "op": "eq", "value": "AmazonEC2"}], "result": {"usage_family": "Compute"}},
        {"conditions": [], "result": {"usage_family": "Other"}},
    ]
    assert _apply_rules(rules, record)["usage_family"] == "Compute"

def test_apply_rules_default_when_no_match():
    record = _record(product_code="Unknown", usage_type="x", tags={})
    rules = [
        {"conditions": [{"field": "product_code", "op": "eq", "value": "AmazonEC2"}], "result": {"usage_family": "Compute"}},
        {"conditions": [], "result": {"usage_family": "Other"}},
    ]
    assert _apply_rules(rules, record)["usage_family"] == "Other"

def test_apply_rules_all_conditions_must_match():
    record = _record(product_code="AmazonEC2", usage_type="EBS:gp3", tags={})
    rules = [
        {"conditions": [
            {"field": "product_code", "op": "eq", "value": "AmazonEC2"},
            {"field": "usage_type", "op": "contains", "value": "BoxUsage"},
        ], "result": {"usage_family": "Compute"}},
        {"conditions": [], "result": {"usage_family": "Other"}},
    ]
    # usage_type doesn't contain BoxUsage → falls through to default
    assert _apply_rules(rules, record)["usage_family"] == "Other"


# ── Pass 1: vendor categorization ─────────────────────────────────────────────

def test_pass1_ec2_compute():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5.large", tags={})
    rules = [
        {"conditions": [{"field": "product_code", "op": "eq", "value": "AmazonEC2"}, {"field": "usage_type", "op": "contains", "value": "BoxUsage"}], "result": {"usage_family": "Compute"}},
        {"conditions": [], "result": {"usage_family": "Other"}},
    ]
    assert _pass1_vendor(record, rules) == "Compute"

def test_pass1_ebs_storage():
    record = _record(product_code="AmazonEC2", usage_type="EBS:VolumeUsage.gp3", tags={})
    rules = [
        {"conditions": [{"field": "product_code", "op": "eq", "value": "AmazonEC2"}, {"field": "usage_type", "op": "contains", "value": "EBS"}], "result": {"usage_family": "Storage"}},
        {"conditions": [], "result": {"usage_family": "Other"}},
    ]
    assert _pass1_vendor(record, rules) == "Storage"

def test_pass1_unknown_returns_other():
    record = _record(product_code="UnknownService", usage_type="x", tags={})
    rules = [{"conditions": [], "result": {"usage_family": "Other"}}]
    assert _pass1_vendor(record, rules) == "Other"


# ── Pass 2: customer pricing ───────────────────────────────────────────────────

def test_pass2_applies_discount():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={}, unblended_cost=100.0)
    rules = [
        {"conditions": [{"field": "usage_family", "op": "eq", "value": "Compute"}], "result": {"discount_pct": 12, "pricing_description": "EDP Compute"}},
        {"conditions": [], "result": {"discount_pct": 0, "pricing_description": "List Price"}},
    ]
    adjusted, pct, desc = _pass2_pricing(record, "Compute", rules)
    assert adjusted == 88.0
    assert pct == 12.0
    assert desc == "EDP Compute"

def test_pass2_zero_discount():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={}, unblended_cost=50.0)
    rules = [{"conditions": [], "result": {"discount_pct": 0, "pricing_description": "List Price"}}]
    adjusted, pct, desc = _pass2_pricing(record, "Network", rules)
    assert adjusted == 50.0
    assert pct == 0.0


# ── Pass 3: business mappings ──────────────────────────────────────────────────

def test_pass3_tagged_row():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={"team": "backend", "environment": "prod"})
    rules = [
        {"conditions": [{"field": "tag.team", "op": "eq", "value": "backend"}, {"field": "tag.environment", "op": "eq", "value": "prod"}],
         "result": {"team": "backend", "environment": "prod", "cost_type": "direct"}},
        {"conditions": [], "result": {"team": "_untagged", "environment": "_untagged", "cost_type": "unallocated"}},
    ]
    team, env, cost_type, is_untagged = _pass3_mappings(record, rules, "_untagged")
    assert team == "backend"
    assert env == "prod"
    assert cost_type == "direct"
    assert is_untagged is False

def test_pass3_untagged_fallback():
    record = _record(product_code="AmazonEC2", usage_type="x", tags={})
    rules = [
        {"conditions": [{"field": "tag.team", "op": "eq", "value": "backend"}],
         "result": {"team": "backend", "environment": "prod", "cost_type": "direct"}},
    ]
    team, env, cost_type, is_untagged = _pass3_mappings(record, rules, "_untagged")
    assert team == "_untagged"
    assert is_untagged is True


# ── run() — integration with real YAML files ──────────────────────────────────

def test_run_uses_real_yaml_files():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5.large", tags={"team": "backend", "environment": "prod"})

    mock_s3 = MagicMock()
    with patch("app.stages.enrich.make_s3", return_value=mock_s3):
        rows = run("org-001", "env-prod", [record])

    assert len(rows) == 1
    row = rows[0]
    assert row.usage_family == "Compute"
    assert row.discount_pct == 12.0
    assert row.adjusted_cost == pytest.approx(88.0)
    assert row.team == "backend"
    assert row.environment == "prod"
    assert row.is_untagged is False


def test_run_untagged_row():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5.large", tags={})

    mock_s3 = MagicMock()
    with patch("app.stages.enrich.make_s3", return_value=mock_s3):
        rows = run("org-001", "env-prod", [record])

    assert rows[0].team == "_untagged"
    assert rows[0].is_untagged is True


def test_run_saves_parquet_to_s3():
    record = _record(product_code="AmazonEC2", usage_type="BoxUsage:m5.large", tags={"team": "backend", "environment": "prod"})

    mock_s3 = MagicMock()
    with patch("app.stages.enrich.make_s3", return_value=mock_s3):
        run("org-001", "env-prod", [record])

    call_kwargs = mock_s3.put_object.call_args.kwargs
    assert call_kwargs["Key"] == "platform/org-001/2024-01/decorated.parquet"
    assert len(call_kwargs["Body"]) > 0   # non-empty Parquet bytes
