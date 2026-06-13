from typing import Literal

from pydantic import ConfigDict

from app.schemas.spend_record import SpendRecord


class EnrichedSpendRecord(SpendRecord):
    """Enriched record after all three rule-engine passes."""

    model_config = ConfigDict(frozen=True)

    # Pass 1 — vendor categorisation
    usage_family: Literal["Compute", "Storage", "Network", "Other"]

    # Pass 2 — customer pricing / EDP
    adjusted_cost: float        # unblended_cost after discount
    discount_pct: float         # 0–100
    pricing_description: str

    # Pass 3 — business mappings
    team: str
    environment: str
    cost_type: str              # direct | shared | unallocated
    is_untagged: bool           # True when no business-mapping rule matched
