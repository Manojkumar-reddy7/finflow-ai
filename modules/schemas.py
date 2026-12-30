"""Data structures shared by the parsers, the AI extractor and the interface.

A value that is not in the document is always None, never 0 or an empty string.
Money and quantities use Decimal, because floats cannot store 0.1 exactly.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, PlainSerializer, model_validator

# Text that documents use to say "there is no value here".
EMPTY_VALUES = {"", "-", "--", "n/a", "na", "nil", "none", "null", "nan"}

GSTIN_PATTERN = re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]")
DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%m-%d-%Y", "%d-%b-%Y", "%d-%B-%Y", "%b-%d-%Y", "%B-%d-%Y",
    "%d-%b-%y", "%d-%m-%y", "%m-%d-%y",
)


# Far beyond any real amount. Larger numbers would only break later calculations.
MAX_DIGITS = 50


def clean_text(value: object) -> object:
    """Trim text, turn "N/A"-style placeholders into None and numbers into text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str):
        value = " ".join(value.replace("\0", "").split())
        return None if value.lower() in EMPTY_VALUES else value
    return value


def parse_number(value: object) -> Decimal | None:
    """Convert 1200, "1,200.00", "Rs. 1,200" or "18%" to a Decimal.

    Returns None for an empty value and raises ValueError for anything that is
    not clearly a single number, so a bad value is never mistaken for zero.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("expected a number, not true/false")
    if isinstance(value, Decimal):
        if not value.is_finite() or value.adjusted() >= MAX_DIGITS:
            raise ValueError("not a recognisable number")
        return value
    if isinstance(value, float):
        # Hides float noise such as 1180.0000000000002.
        value = round(value, 6)

    text = str(value).strip()
    if text.lower() in EMPTY_VALUES:
        return None

    negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
    # Remove a currency code or symbol in front, and % or a currency code behind.
    text = re.sub(r"^[-(\s]*(?:[A-Za-z]{1,3}\.?|[^\w\s.,()-])?\s*-?\s*", "", text)
    text = re.sub(r"\s*(?:%|[A-Za-z]{3}|/-)?\s*\)?$", "", text)
    if not re.fullmatch(r"(\d+|\d{1,3}(,\d{2,3})*,\d{3})(\.\d*)?|\.\d+", text):
        raise ValueError("not a recognisable number")
    try:
        number = Decimal(text.replace(",", ""))
    except InvalidOperation as error:
        raise ValueError("not a recognisable number") from error
    if number.adjusted() >= MAX_DIGITS:
        raise ValueError("the number is too large")
    return -number if negative else number


def find_possible_dates(printed: str) -> list[date]:
    """Return every date the text could mean. 03/04/2026 can be read two ways."""
    text = re.sub(r"[/.\s,-]+", "-", printed.strip())
    text = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text, flags=re.IGNORECASE)
    dates = set()
    for date_format in DATE_FORMATS:
        try:
            dates.add(datetime.strptime(text, date_format).date())
        except ValueError:
            pass
    return sorted(dates)


Text = Annotated[str | None, BeforeValidator(clean_text)]
Number = Annotated[
    Decimal | None,
    BeforeValidator(parse_number),
    # Written to JSON as exact text, and never as "1E+1".
    PlainSerializer(lambda value: f"{value:f}", return_type=str, when_used="json-unless-none"),
]


class FinFlowModel(BaseModel):
    # Unknown fields are ignored rather than stored.
    model_config = ConfigDict(extra="ignore")


class LineItem(FinFlowModel):
    description: Text = None
    item_code: Text = None
    quantity: Number = None
    unit: Text = None
    unit_price: Number = None
    tax_rate: Number = None  # A percentage: 18 means 18%.
    tax_amount: Number = None
    line_total: Number = None


class Invoice(FinFlowModel):
    vendor_name: Text = None
    vendor_address: Text = None
    vendor_gstin: Text = None
    invoice_number: Text = None
    invoice_date: Text = None  # YYYY-MM-DD, or as printed if the date is ambiguous.
    purchase_order_number: Text = None
    currency: Text = None  # Three-letter code such as INR.
    line_items: list[LineItem] = []
    subtotal: Number = None
    tax_amount: Number = None
    grand_total: Number = None


class PurchaseOrder(FinFlowModel):
    vendor_name: Text = None
    vendor_address: Text = None
    vendor_gstin: Text = None
    po_number: Text = None
    po_date: Text = None
    currency: Text = None
    line_items: list[LineItem] = []
    subtotal: Number = None
    tax_amount: Number = None
    grand_total: Number = None


# success: every field was found and nothing looked wrong.
# partial: usable, but fields are missing or there are warnings to review.
ExtractionStatus = Literal["success", "partial"]


class ExtractionMetadata(FinFlowModel):
    extraction_status: ExtractionStatus
    missing_fields: list[str] = []
    warnings: list[str] = []
    source_document: str


class ExtractionResult(FinFlowModel):
    """The extracted document together with details about the extraction."""

    document: Invoice | PurchaseOrder
    metadata: ExtractionMetadata


@dataclass
class ParsedDocument:
    """What a parser read from an uploaded file, before any AI is involved.

    status is "success", "needs_ocr" (probably a scan) or "failed". When it is not
    "success", `error` explains why in words that can be shown to the user.
    """

    source_document: str
    status: Literal["success", "needs_ocr", "failed"]
    text: str = ""
    # Line items read directly from a spreadsheet. None means the AI must find them.
    line_items: list[LineItem] | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


# ---------------------------------------------------------------------------
# Reconciliation results
# ---------------------------------------------------------------------------

# NOT_COMPARABLE: both values may exist, but comparing them would be misleading.
ComparisonStatus = Literal["MATCH", "MISMATCH", "MISSING", "NOT_COMPARABLE"]

# INFO is worth knowing but is not a problem, such as an item not invoiced yet.
Severity = Literal["INFO", "MEDIUM", "HIGH"]

# These describe the comparison only. They are not a decision to approve or reject.
# MATCHED: no differences, and everything important could be checked.
# DISCREPANCIES_FOUND: at least one difference of MEDIUM or HIGH severity.
# INCOMPLETE: no such difference, but something important could not be checked.
ReconciliationStatus = Literal["MATCHED", "DISCREPANCIES_FOUND", "INCOMPLETE"]


# JSON has no Decimal, so numbers are saved as text. These say which are really text.
TEXT_FIELDS = {
    "vendor_name", "vendor_address", "vendor_gstin", "purchase_order_number", "currency",
    "description", "item_code", "unit",
}
TEXT_DISCREPANCIES = {
    "VENDOR_NAME_MISMATCH", "GSTIN_MISMATCH", "PO_REFERENCE_MISMATCH", "CURRENCY_MISMATCH",
    "UNIT_MISMATCH",
}


def restore_numbers(data: object, kind_key: str, text_kinds: set[str], names: list[str]) -> object:
    """Turn saved numbers back into Decimal when a report is loaded from JSON."""
    if isinstance(data, dict) and data.get(kind_key) not in text_kinds:
        numbers = {name: Decimal(data[name]) for name in names if isinstance(data.get(name), str)}
        return data | numbers
    return data


class FieldComparison(FinFlowModel):
    field_name: str
    invoice_value: str | Decimal | None
    po_value: str | Decimal | None
    status: ComparisonStatus
    explanation: str

    @model_validator(mode="before")
    @classmethod
    def _restore_numbers(cls, data: object) -> object:
        return restore_numbers(data, "field_name", TEXT_FIELDS, ["invoice_value", "po_value"])


class LineItemMatch(FinFlowModel):
    """How one line was paired. Positions count from 0 in each document's line items."""

    status: Literal["MATCHED", "NOT_ON_PO", "NOT_INVOICED", "AMBIGUOUS"]
    method: Literal["ITEM_CODE", "DESCRIPTION"] | None = None
    invoice_indexes: list[int] = []
    po_indexes: list[int] = []
    explanation: str


class LineItemComparison(FinFlowModel):
    match: LineItemMatch
    description: str
    field_comparisons: list[FieldComparison] = []


class Discrepancy(FinFlowModel):
    discrepancy_type: str
    severity: Severity
    description: str
    expected_value: str | Decimal | None = None
    actual_value: str | Decimal | None = None

    @model_validator(mode="before")
    @classmethod
    def _restore_numbers(cls, data: object) -> object:
        return restore_numbers(
            data, "discrepancy_type", TEXT_DISCREPANCIES, ["expected_value", "actual_value"]
        )


class MissingField(FinFlowModel):
    document: Literal["invoice", "po"]
    field_name: str
    line_number: int | None = None
    required: bool


class Calculation(FinFlowModel):
    """A printed amount checked against the amount we work out ourselves."""

    document: Literal["invoice", "po"]
    name: str
    printed_value: Decimal | None
    calculated_value: Decimal | None
    status: Literal["MATCH", "MISMATCH", "NOT_VERIFIABLE"]
    explanation: str


class FinancialSummary(FinFlowModel):
    invoice_currency: str | None
    po_currency: str | None
    # UNCONFIRMED: a currency is missing, so amounts were compared as if they agree.
    currency_status: Literal["SAME", "DIFFERENT", "UNCONFIRMED"]
    # How much of the order this invoice bills, judged by quantities.
    invoice_coverage: Literal["FULL", "PARTIAL", "EXCEEDS_ORDER", "UNKNOWN"]
    # Whether the printed unit prices already contain tax.
    invoice_prices_include_tax: bool | None
    po_prices_include_tax: bool | None
    invoice_grand_total: Decimal | None
    po_grand_total: Decimal | None
    # Invoice minus PO. None when the two totals cannot be compared.
    grand_total_difference: Decimal | None
    calculations: list[Calculation]


class ReconciliationReport(FinFlowModel):
    reconciliation_status: ReconciliationStatus
    field_comparisons: list[FieldComparison]
    line_item_comparisons: list[LineItemComparison]
    discrepancies: list[Discrepancy]
    warnings: list[str]
    missing_fields: list[MissingField]
    financial_summary: FinancialSummary
    reconciliation_timestamp: datetime


# ---------------------------------------------------------------------------
# Duplicate check and decision
# ---------------------------------------------------------------------------


FinalDecision = Literal["APPROVED", "REJECTED", "NEEDS MANUAL REVIEW"]

# Whether processing worked, which is separate from what was decided.
# COMPLETED: both documents were read and compared, and there is a decision.
# INCOMPLETE: a document could not be read or compared, so a person must look at it.
# FAILED: a technical problem stopped processing. There is no decision.
ProcessingStatus = Literal["COMPLETED", "INCOMPLETE", "FAILED"]


class HistoricalInvoice(FinFlowModel):
    """One earlier processing run of an invoice. The same invoice can have several."""

    processing_run_id: Text = None
    processed_at: Text = None
    processing_status: ProcessingStatus | None = None
    final_decision: FinalDecision | None = None
    vendor_name: Text = None
    vendor_gstin: Text = None
    invoice_number: Text = None
    invoice_date: Text = None
    currency: Text = None
    grand_total: Number = None


class DuplicateMatch(FinFlowModel):
    record: HistoricalInvoice
    # CONFIRMED: the same invoice was already approved.
    # RESUBMISSION: the same invoice was processed before, but not approved.
    # POSSIBLE: a similar invoice, which may or may not be the same one.
    # RETRY: an earlier attempt at the same invoice failed. This is not a problem.
    match_type: Literal["CONFIRMED", "RESUBMISSION", "POSSIBLE", "RETRY"]
    reason: str


class DuplicateCheckResult(FinFlowModel):
    # INCONCLUSIVE: the check could not be completed, which is not the same as "none found".
    status: Literal[
        "NO_DUPLICATE", "POSSIBLE_DUPLICATE", "RESUBMISSION", "CONFIRMED_DUPLICATE", "INCONCLUSIVE"
    ]
    records_checked: int
    matches: list[DuplicateMatch] = []
    previous_run_id: str | None = None  # The run of the most important match.
    explanation: str


RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]
RuleOutcome = Literal["PASS", "REVIEW", "REJECT", "NOT_APPLICABLE"]


class RuleResult(FinFlowModel):
    rule_id: str
    rule_name: str
    severity: Severity
    outcome: RuleOutcome
    explanation: str
    relevant_field: str


class DecisionResult(FinFlowModel):
    final_decision: FinalDecision
    decision_timestamp: datetime
    rules_evaluated: list[RuleResult]
    triggered_rules: list[RuleResult]  # Those with the outcome REVIEW or REJECT.
    decision_reasons: list[str]
    duplicate_check_result: DuplicateCheckResult
    risk_level: RiskLevel
    manual_review_required: bool
