import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from datetime import date

import pytest
from app.schemas.enriched_spend_record import EnrichedSpendRecord
from app.schemas.spend_record import SpendRecord

BASE = dict(
    org_id="org-001",
    env_id="env-prod",
    line_item_id="abc-123",
    billing_period_start=date(2024, 1, 1),
    billing_period_end=date(2024, 1, 31),
    usage_date=date(2024, 1, 1),
    usage_account_id="123456789012",
    payer_account_id="123456789012",
    product_code="AmazonEC2",
    usage_type="BoxUsage:m5.large",
    operation="RunInstances",
    line_item_type="Usage",
    usage_amount=720.0,
    unblended_cost=100.0,
    resource_id="i-0abc123",
    region="us-east-1",
    tags={"team": "backend", "environment": "prod"},
)


def test_spend_record_round_trip():
    sr = SpendRecord(**BASE)
    assert sr == SpendRecord(**sr.model_dump())


def test_spend_record_is_frozen():
    sr = SpendRecord(**BASE)
    with pytest.raises(Exception):
        sr.unblended_cost = 999.0  # type: ignore[misc]


def test_spend_record_optional_fields_default():
    data = {**BASE, "resource_id": None, "region": None, "tags": {}}
    sr = SpendRecord(**data)
    assert sr.resource_id is None
    assert sr.tags == {}


def test_enriched_spend_record_round_trip():
    row = EnrichedSpendRecord(
        **BASE,
        usage_family="Compute",
        adjusted_cost=88.0,
        discount_pct=12.0,
        pricing_description="EDP Compute Discount",
        team="backend",
        environment="prod",
        cost_type="direct",
        is_untagged=False,
    )
    assert row == EnrichedSpendRecord(**row.model_dump())


def test_enriched_spend_record_inherits_spend_record_fields():
    row = EnrichedSpendRecord(
        **BASE,
        usage_family="Storage",
        adjusted_cost=92.0,
        discount_pct=8.0,
        pricing_description="EDP Storage Discount",
        team="_untagged",
        environment="_untagged",
        cost_type="unallocated",
        is_untagged=True,
    )
    assert row.org_id == "org-001"
    assert row.is_untagged is True


def test_enriched_spend_record_invalid_usage_family():
    with pytest.raises(Exception):
        EnrichedSpendRecord(
            **BASE,
            usage_family="Invalid",  # type: ignore[arg-type]
            adjusted_cost=88.0,
            discount_pct=12.0,
            pricing_description="x",
            team="backend",
            environment="prod",
            cost_type="direct",
            is_untagged=False,
        )
