"""Deterministic checks: normalising, comparing single values and re-doing sums.

Nothing here uses AI, and nothing turns a missing value into zero.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from modules.schemas import (
    GSTIN_PATTERN,
    Calculation,
    FieldComparison,
    Invoice,
    LineItem,
    MissingField,
    PurchaseOrder,
    find_possible_dates,
)

Document = Invoice | PurchaseOrder


# Most currencies have two decimals. These do not.
CURRENCY_DECIMALS = {"JPY": 0, "KRW": 0, "VND": 0, "KWD": 3, "BHD": 3, "OMR": 3, "JOD": 3}


def currency_decimals(currency: str | None) -> int:
    return CURRENCY_DECIMALS.get((currency or "").upper(), 2)


@dataclass(frozen=True)
class CurrencyTolerances:
    """The largest differences that can still be rounding, in one currency."""

    grand_total: Decimal
    line_amount: Decimal
    unit_price: Decimal


INR_TOLERANCES = CurrencyTolerances(Decimal("0.50"), Decimal("0.01"), Decimal("0.005"))
USD_TOLERANCES = CurrencyTolerances(Decimal("0.01"), Decimal("0.01"), Decimal("0.001"))


@dataclass(frozen=True)
class ReconciliationConfig:
    """Tolerances for rounding. They must never hide a real difference, so:

    - quantities must be equal, whatever the currency;
    - a unit price difference must also be negligible over the whole quantity;
    - the grand total tolerance only applies to totals rounded to a whole number;
    - subtotals and tax only get the rounding their own lines can cause.
    """

    currencies: Mapping[str, CurrencyTolerances] = field(
        default_factory=lambda: {"INR": INR_TOLERANCES, "USD": USD_TOLERANCES}
    )
    # Used for other currencies and when the currency is unknown: the strict set.
    other_currencies: CurrencyTolerances = USD_TOLERANCES
    quantity_tolerance: Decimal = Decimal("0")
    tax_rate_tolerance: Decimal = Decimal("0.01")  # Percentage points.

    def for_currency(self, currency: str | None) -> CurrencyTolerances:
        return self.currencies.get((currency or "").upper(), self.other_currencies)

    def unit_price_tolerance(self, currency: str | None, quantity: Decimal | None) -> Decimal:
        """0.005 on one item is rounding, but on 10,000 items it is 50.00."""
        tolerances = self.for_currency(currency)
        if not quantity:
            return tolerances.unit_price
        return min(tolerances.unit_price, tolerances.grand_total / abs(quantity))

    def sum_tolerance(self, currency: str | None, line_count: int) -> Decimal:
        """For subtotals and tax: each line can be out by half the smallest coin."""
        half_coin = Decimal(5).scaleb(-currency_decimals(currency) - 1)
        return max(self.for_currency(currency).line_amount, half_coin * line_count)

    def grand_total_tolerance(self, currency: str | None, first: Decimal, second: Decimal) -> Decimal:
        """The full tolerance needs a total that really was rounded to a whole number."""
        tolerances = self.for_currency(currency)
        if first == first.to_integral_value() or second == second.to_integral_value():
            return tolerances.grand_total
        return min(tolerances.grand_total, tolerances.line_amount)


DEFAULT_CONFIG = ReconciliationConfig()

REQUIRED_INVOICE_FIELDS = [
    "vendor_name", "invoice_number", "invoice_date", "purchase_order_number", "currency",
    "line_items", "grand_total",
]
REQUIRED_PO_FIELDS = ["vendor_name", "po_number", "currency", "line_items"]
REQUIRED_LINE_FIELDS = ["quantity", "unit_price"]

COMPANY_WORDS = {
    "pvt": "private", "ltd": "limited", "co": "company", "corp": "corporation",
    "inc": "incorporated",
}
UNIT_NAMES = {
    "each": {"each", "ea", "no", "nos", "number", "numbers", "pc", "pcs", "piece", "pieces",
             "unit", "units"},
    "kilogram": {"kg", "kgs", "kilogram", "kilograms"},
    "gram": {"g", "gm", "gms", "gram", "grams"},
    "litre": {"l", "ltr", "ltrs", "litre", "litres", "liter", "liters"},
    "metre": {"m", "mtr", "mtrs", "metre", "metres", "meter", "meters"},
    "box": {"box", "boxes"},
    "hour": {"hr", "hrs", "hour", "hours"},
    "set": {"set", "sets"},
}


# ---------------------------------------------------------------------------
# Normalising
# ---------------------------------------------------------------------------


def normalise_text(value: str | None) -> str:
    """Lower-case words without punctuation. The point in 1.5 is kept: it is not 15."""
    text = unicodedata.normalize("NFKC", value or "").casefold().replace("&", " and ")
    text = re.sub(r"(?<!\d)\.|\.(?!\d)|[^\w\s.]|_", " ", text)
    return " ".join(text.split())


def normalise_company(value: str | None) -> str:
    """Like normalise_text, and also treats "Pvt Ltd" as "Private Limited"."""
    return " ".join(COMPANY_WORDS.get(word, word) for word in normalise_text(value).split())


def normalise_code(value: str | None) -> str:
    """Upper-case letters and digits only, so "lap-14" equals "LAP 14"."""
    text = unicodedata.normalize("NFKC", value or "")
    return "".join(character for character in text.upper() if character.isalnum())


def normalise_po_number(value: str | None) -> str:
    """Also ignores a leading "PO", so "PO-88" equals "88"."""
    return re.sub(r"^PO(?=\d)", "", normalise_code(value))


def normalise_unit(value: str | None) -> str:
    text = normalise_text(value)
    return next((name for name, spellings in UNIT_NAMES.items() if text in spellings), text)


def parse_document_date(value: str | None) -> date | None:
    """Return the date, or None if it is missing, invalid or could mean two dates."""
    dates = find_possible_dates(value) if value else []
    return dates[0] if len(dates) == 1 else None


def round_money(value: Decimal, currency: str | None) -> Decimal:
    """Round half up to the currency's decimals."""
    return value.quantize(Decimal(1).scaleb(-currency_decimals(currency)), rounding=ROUND_HALF_UP)


def format_number(value: Decimal) -> str:
    """Write 52000.50 as 52,000.5 and 5.0 as 5."""
    text = f"{value:,f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


# ---------------------------------------------------------------------------
# Comparing two values
# ---------------------------------------------------------------------------


def missing_comparison(
    field_name: str, invoice_value: str | Decimal | None, po_value: str | Decimal | None
) -> FieldComparison | None:
    """Return a MISSING result if either value is absent, otherwise None."""
    absent = [
        name for name, value in (("invoice", invoice_value), ("PO", po_value)) if value is None
    ]
    if not absent:
        return None
    return FieldComparison(
        field_name=field_name, invoice_value=invoice_value, po_value=po_value, status="MISSING",
        explanation=f"Not found on the {' or the '.join(absent)}, so it could not be compared.",
    )


def not_comparable(
    field_name: str,
    invoice_value: str | Decimal | None,
    po_value: str | Decimal | None,
    explanation: str,
) -> FieldComparison:
    return FieldComparison(
        field_name=field_name, invoice_value=invoice_value, po_value=po_value,
        status="NOT_COMPARABLE", explanation=explanation,
    )


def compare_text(
    field_name: str, invoice_value: str | None, po_value: str | None, normalise=normalise_text
) -> FieldComparison:
    """Compare two texts after normalising both the same way."""
    missing = missing_comparison(field_name, invoice_value, po_value)
    if missing:
        return missing
    if normalise(invoice_value) == normalise(po_value):
        status = "MATCH"
        explanation = "Same on both documents."
        if invoice_value != po_value:
            explanation = "Same on both documents, apart from how it is written."
    else:
        status, explanation = "MISMATCH", "Different on the invoice and the PO."
    return FieldComparison(
        field_name=field_name, invoice_value=invoice_value, po_value=po_value, status=status,
        explanation=explanation,
    )


def compare_numbers(
    field_name: str, invoice_value: Decimal | None, po_value: Decimal | None, tolerance: Decimal
) -> FieldComparison:
    """Compare two numbers, allowing a small difference."""
    missing = missing_comparison(field_name, invoice_value, po_value)
    if missing:
        return missing
    difference = invoice_value - po_value
    if difference == 0:
        status, explanation = "MATCH", "Same on both documents."
    elif abs(difference) <= tolerance:
        status = "MATCH"
        explanation = f"Differs by {format_number(abs(difference))}, within the allowed rounding."
    else:
        status = "MISMATCH"
        direction = "higher" if difference > 0 else "lower"
        explanation = f"The invoice is {format_number(abs(difference))} {direction} than the PO."
    return FieldComparison(
        field_name=field_name, invoice_value=invoice_value, po_value=po_value, status=status,
        explanation=explanation,
    )


# ---------------------------------------------------------------------------
# Checking one document
# ---------------------------------------------------------------------------


def find_missing_fields(document: Document) -> list[MissingField]:
    """List empty fields and say which ones reconciliation cannot do without."""
    is_invoice = isinstance(document, Invoice)
    name = "invoice" if is_invoice else "po"
    required = REQUIRED_INVOICE_FIELDS if is_invoice else REQUIRED_PO_FIELDS

    missing = [
        MissingField(document=name, field_name=field_name, required=field_name in required)
        for field_name in type(document).model_fields
        if getattr(document, field_name) in (None, [])
    ]
    for number, item in enumerate(document.line_items, start=1):
        for field_name in REQUIRED_LINE_FIELDS:
            if getattr(item, field_name) is None:
                missing.append(
                    MissingField(
                        document=name, field_name=field_name, line_number=number, required=True
                    )
                )
        if item.tax_rate is None and item.tax_amount is None:
            missing.append(
                MissingField(document=name, field_name="tax_rate", line_number=number, required=False)
            )
    return missing


def check_formats(invoice: Invoice, po: PurchaseOrder) -> list[str]:
    """Return warnings about GSTINs and dates that look wrong."""
    warnings = []
    for label, gstin in (("invoice", invoice.vendor_gstin), ("PO", po.vendor_gstin)):
        if gstin and not GSTIN_PATTERN.fullmatch(normalise_code(gstin)):
            warnings.append(f"The GSTIN on the {label} does not have the usual 15-character format.")
    return warnings + find_date_problems(invoice, po)


def find_date_problems(invoice: Invoice, po: PurchaseOrder) -> list[str]:
    """Describe dates that are unclear or do not make sense."""
    problems = []
    invoice_date, po_date = parse_document_date(invoice.invoice_date), parse_document_date(po.po_date)
    for label, printed, parsed in (
        ("invoice", invoice.invoice_date, invoice_date), ("PO", po.po_date, po_date),
    ):
        if printed and parsed is None:
            problems.append(f'The {label} date "{printed}" is unclear, so it could not be checked.')
    if invoice_date and po_date and invoice_date < po_date:
        problems.append("The invoice is dated before the PO.")
    if invoice_date and invoice_date > date.today():
        problems.append("The invoice is dated in the future.")
    return problems


def item_amount(item: LineItem) -> Decimal | None:
    """Quantity x unit price, or None if either is missing."""
    if item.quantity is None or item.unit_price is None:
        return None
    return item.quantity * item.unit_price


def sum_all(values: list[Decimal | None]) -> Decimal | None:
    """Add the values, or return None if any is missing. A partial sum would mislead."""
    if not values or None in values:
        return None
    return sum(values, Decimal(0))


def prices_include_tax(document: Document, config: ReconciliationConfig) -> bool | None:
    """Work out from the printed totals whether unit prices contain tax. None if unclear.

    This only recognises the layout. The amounts themselves are checked separately.
    """
    items_total = sum_all([item_amount(item) for item in document.line_items])
    if items_total is None or document.tax_amount is None:
        return None
    if document.tax_amount == 0:
        return False  # Without tax there is nothing to include.

    before_tax, after_tax = document.subtotal, document.grand_total
    if before_tax is None and after_tax is not None:
        before_tax = after_tax - document.tax_amount
    distances = [
        (abs(items_total - total), included)
        for total, included in ((before_tax, False), (after_tax, True))
        if total is not None
    ]
    distance, included = min(distances, default=(None, None))
    tolerance = config.for_currency(document.currency).grand_total
    return included if distance is not None and distance <= tolerance else None


def _calculation(
    document: Document, name: str, printed: Decimal | None, calculated: Decimal | None,
    tolerance: Decimal, method: str,
) -> Calculation:
    if calculated is not None:
        calculated = round_money(calculated, document.currency)
    if printed is None:
        status, explanation = "NOT_VERIFIABLE", "The amount is not printed on the document."
    elif calculated is None:
        status = "NOT_VERIFIABLE"
        explanation = f"Some values needed are missing or unclear ({method})."
    elif abs(printed - calculated) <= tolerance:
        status, explanation = "MATCH", f"Agrees with {method}."
    else:
        status = "MISMATCH"
        difference = format_number(abs(printed - calculated))
        explanation = f"Differs by {difference} from {method}."
    return Calculation(
        document="invoice" if isinstance(document, Invoice) else "po", name=name,
        printed_value=printed, calculated_value=calculated, status=status, explanation=explanation,
    )


def check_calculations(document: Document, config: ReconciliationConfig) -> list[Calculation]:
    """Re-do the document's own sums and compare them with what is printed."""
    tax_included = prices_include_tax(document, config)
    line_tolerance = config.for_currency(document.currency).line_amount
    sum_tolerance = config.sum_tolerance(document.currency, len(document.line_items))
    results = []
    net_amounts: list[Decimal | None] = []
    tax_amounts: list[Decimal | None] = []

    for number, item in enumerate(document.line_items, start=1):
        amount = item_amount(item)

        calculated_tax = None
        if amount is not None and item.tax_rate is not None and tax_included is not None:
            divisor = 100 + item.tax_rate if tax_included else Decimal(100)
            calculated_tax = amount * item.tax_rate / divisor
        if item.tax_amount is not None:
            results.append(
                _calculation(document, f"Line {number} tax", item.tax_amount, calculated_tax,
                             line_tolerance, "amount x tax rate")
            )
        # Only one of the two is used, so tax is never counted twice.
        line_tax = item.tax_amount if item.tax_amount is not None else calculated_tax
        tax_amounts.append(line_tax)

        if amount is None or tax_included is None:
            net_amounts.append(None)
        elif tax_included:
            net_amounts.append(None if line_tax is None else amount - line_tax)
        else:
            net_amounts.append(amount)

        # A line total may be printed before or after tax. Accept either.
        calculated_total, method = amount, "quantity x unit price"
        if amount is not None and item.line_total is not None and not tax_included:
            tax = line_tax
            if tax is None and item.tax_rate is not None:
                tax = amount * item.tax_rate / 100
            with_tax = None if tax is None else amount + tax
            if with_tax is not None and abs(item.line_total - with_tax) < abs(item.line_total - amount):
                calculated_total, method = with_tax, "quantity x unit price + tax"
        results.append(
            _calculation(document, f"Line {number} total", item.line_total, calculated_total,
                         line_tolerance, method)
        )

    # If the prices' tax basis is unclear but plain amounts do not explain the
    # subtotal either way, compare with the plain sum so the difference is shown.
    items_total = sum_all([item_amount(item) for item in document.line_items])
    subtotal = items_total if tax_included is None else sum_all(net_amounts)
    results.append(
        _calculation(document, "Subtotal", document.subtotal, subtotal, sum_tolerance,
                     "the sum of the line items before tax")
    )
    results.append(
        _calculation(document, "Tax amount", document.tax_amount, sum_all(tax_amounts),
                     sum_tolerance, "the sum of the line items' tax")
    )
    total = sum_all([document.subtotal, document.tax_amount])
    total_tolerance = Decimal(0)
    if total is not None and document.grand_total is not None:
        total_tolerance = config.grand_total_tolerance(document.currency, document.grand_total, total)
    results.append(
        _calculation(document, "Grand total", document.grand_total, total, total_tolerance,
                     "subtotal + tax amount")
    )
    return results


def total_tax_basis(document: Document, config: ReconciliationConfig) -> str:
    """Say whether the grand total is INCLUDED, EXCLUDED or UNKNOWN with respect to tax."""
    tax, subtotal, total = document.tax_amount, document.subtotal, document.grand_total
    if tax is None or total is None:
        return "UNKNOWN"
    if subtotal is None:
        return "INCLUDED"
    # Whichever is nearer. A total that fits neither is reported as a calculation error.
    return "EXCLUDED" if abs(total - subtotal) < abs(total - subtotal - tax) else "INCLUDED"
