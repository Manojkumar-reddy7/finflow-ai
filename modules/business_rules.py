"""The decision policy: which findings lead to rejection and which to manual review.

Change the policy here, or pass a different DecisionPolicy to evaluate_invoice().
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

# rule id -> (name, field it is about). Every rule is evaluated for every invoice.
RULES = {
    "R01": ("Documents were read completely", "documents"),
    "R02": ("Required information is present", "required_fields"),
    "R03": ("Invoice refers to this PO", "purchase_order_number"),
    "R04": ("Vendor name matches", "vendor_name"),
    "R05": ("Vendor GSTIN matches", "vendor_gstin"),
    "R06": ("Currency matches", "currency"),
    "R07": ("Every invoice line is on the PO", "line_items"),
    "R08": ("Quantities are within the order", "quantity"),
    "R09": ("Unit prices match the PO", "unit_price"),
    "R10": ("Tax matches the PO", "tax_amount"),
    "R11": ("Calculations are correct", "calculations"),
    "R12": ("Invoice total is within the PO", "grand_total"),
    "R13": ("Dates are plausible", "invoice_date"),
    "R14": ("Invoice is not a duplicate", "invoice_number"),
    "R16": ("Invoice was not submitted before", "invoice_number"),
    "R15": ("No other open differences", "reconciliation"),
}

Consequence = Literal["REVIEW", "REJECT"]

# Definite findings: both documents were read clearly and they disagree, or the
# invoice was already approved. The policy may reject or review these.
DEFINITE_FINDINGS: dict[str, Consequence] = {
    "CONFIRMED_DUPLICATE": "REJECT",
    "PO_REFERENCE_MISMATCH": "REJECT",
    "GSTIN_MISMATCH": "REJECT",
    "QUANTITY_EXCEEDS_PO": "REJECT",
    "PRICE_ABOVE_PO": "REJECT",  # When above the overcharge limit.
    "TOTAL_ABOVE_PO": "REJECT",  # When above the overcharge limit.
    "TOTAL_OVERSTATED": "REJECT",  # When above the overcharge limit.
    # These can have an innocent explanation, so a person looks at them.
    "VENDOR_NAME_MISMATCH": "REVIEW",
    "CURRENCY_MISMATCH": "REVIEW",
    "ITEM_NOT_ON_PO": "REVIEW",
    "PRICE_BELOW_PO": "REVIEW",
    "TAX_MISMATCH": "REVIEW",
    "TOTAL_BELOW_PO": "REVIEW",
    "CALCULATION_ERROR": "REVIEW",
}
# Everything else is uncertainty, which always means REVIEW and never REJECT.

# Extraction warnings that need no action here, because they are routine or because
# another rule checks the same thing. Any other extraction warning means REVIEW, so
# a new kind of warning is never overlooked.
ROUTINE_EXTRACTION_WARNINGS = (
    r"AI note: .*",  # Free text from Gemini must not influence the decision.
    r"No item table was recognised, so the line items were read by AI\.",
    r'The column ".*" was not recognised and was not read\.',
    r"The item table has no .* column\.",
    r"Line \d+: tax rate [\d.]+ was read as [\d.]+%\.",
    r"vendor address does not match the document's text exactly\. Check it\.",
    r"(invoice|PO) date .* (could mean .*|is not a date format that was recognised)\.",  # R13
    r"(Line \d+: )?.* does not match the (line|grand) total\.",  # R11
)


@dataclass(frozen=True)
class DecisionPolicy:
    # Findings to treat differently from DEFINITE_FINDINGS, for example
    # {"ITEM_NOT_ON_PO": "REJECT"}.
    overrides: Mapping[str, Consequence] = field(default_factory=dict)

    # Overcharges, after the rounding tolerances of ReconciliationConfig:
    # - above the LOWER of the currency's limit and the percentage of the PO value: REJECT;
    # - up to and including that: REVIEW;
    # - in a currency that is not listed here: always REVIEW.
    overcharge_limits: Mapping[str, Decimal] = field(
        default_factory=lambda: {"INR": Decimal("100"), "USD": Decimal("1")}
    )
    overcharge_percentage: Decimal = Decimal("1")  # 1 means 1% of the PO value.

    # How alike two invoice numbers must be (0 to 1) to look for a possible duplicate.
    similar_number_threshold: float = 0.8

    # A manual review triggered by one of these rules is HIGH risk instead of MEDIUM.
    high_risk_rules: frozenset[str] = frozenset({"R04", "R07", "R14"})

    def __post_init__(self) -> None:
        # Catch typing mistakes, and keep uncertain findings from causing a rejection.
        for finding, consequence in self.overrides.items():
            if finding not in DEFINITE_FINDINGS or consequence not in ("REVIEW", "REJECT"):
                raise ValueError(f"Invalid policy override: {finding} = {consequence}")

    def consequence(self, finding: str) -> Consequence:
        return self.overrides.get(finding, DEFINITE_FINDINGS[finding])

    def overcharge_limit(self, currency: str | None, po_value: Decimal | None) -> Decimal | None:
        """The largest overcharge that is reviewed instead of rejected.

        None means that no limit is configured for the currency. If the PO shows no
        value, only the currency's own limit applies.
        """
        limit = self.overcharge_limits.get((currency or "").upper())
        if limit is None or po_value is None or po_value <= 0:
            return limit
        return min(limit, po_value * self.overcharge_percentage / 100)


DEFAULT_POLICY = DecisionPolicy()
