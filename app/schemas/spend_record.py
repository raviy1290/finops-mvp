from datetime import date
from typing import Optional

from pydantic import BaseModel, ConfigDict


class SpendRecord(BaseModel):
    """Raw canonical row produced by the ingestion parser from a vendor billing source."""

    model_config = ConfigDict(frozen=True)

    # Multi-tenancy keys — present on every record
    org_id: str
    env_id: str

    # AWS identity
    line_item_id: str
    billing_period_start: date       # billing month start (whole period)
    billing_period_end: date         # billing month end (whole period)
    usage_date: date                 # the specific day this line item is for (CUR lineItem/UsageStartDate)

    # Accounts
    usage_account_id: str
    payer_account_id: str

    # Product / usage
    product_code: str
    usage_type: str
    operation: str
    line_item_type: str  # Usage | Tax | Credit | Refund

    # Cost & usage
    usage_amount: float
    unblended_cost: float  # raw list price, before any discounts

    # Resource (optional — not all line items have a resource)
    resource_id: Optional[str] = None
    region: Optional[str] = None

    # Raw tags as-is from the vendor billing source
    tags: dict[str, str] = {}
