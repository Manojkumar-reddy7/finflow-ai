"""Compare an invoice with its purchase order and report every difference.

This module describes what agrees and what does not. It never approves or rejects
an invoice, and it only sees these two documents: earlier invoices against the
same purchase order are not known here.
"""

from datetime import datetime, timezone
from decimal import Decimal

from pydantic import ValidationError

from modules.matching import match_line_items
from modules.schemas import (
    Calculation,
    Discrepancy,
    FieldComparison,
    FinancialSummary,
    Invoice,
    LineItem,
    LineItemComparison,
    PurchaseOrder,
    ReconciliationReport,
)
from modules.validator import (
    DEFAULT_CONFIG,
    ReconciliationConfig,
    check_calculations,
    check_formats,
    compare_numbers,
    compare_text,
    find_missing_fields,
    format_number,
    missing_comparison,
    normalise_code,
    normalise_company,
    normalise_po_number,
    normalise_unit,
    not_comparable,
    prices_include_tax,
    sum_all,
    total_tax_basis,
)

# Without a clear result for these, the reconciliation is INCOMPLETE.
ESSENTIAL_FIELDS = {"vendor_name", "purchase_order_number", "currency"}
ESSENTIAL_LINE_FIELDS = {"quantity", "unit_price"}

CURRENCY_REASON = "The documents use different currencies, so amounts cannot be compared."


class ReconciliationError(Exception):
    """Reconciliation could not run. The message is safe to show to the user."""


def reconcile_documents(
    invoice_data: Invoice | dict,
    po_data: PurchaseOrder | dict,
    config: ReconciliationConfig = DEFAULT_CONFIG,
) -> ReconciliationReport:
    """Compare the structured invoice and purchase order produced by extraction."""
    invoice = _load(invoice_data, Invoice, "invoice")
    po = _load(po_data, PurchaseOrder, "purchase order")
    try:
        return _Reconciliation(invoice, po, config).run()
    except ArithmeticError:
        raise ReconciliationError("The documents contain amounts that are too large.") from None


def _load(data: object, document_type: type, name: str) -> Invoice | PurchaseOrder:
    if isinstance(data, document_type):
        return data
    # A dictionary with none of the expected fields is a mistake, not an empty document.
    if not isinstance(data, dict) or not data.keys() & document_type.model_fields.keys():
        raise ReconciliationError(f"The {name} data is not in the expected format.")
    try:
        return document_type.model_validate(data)
    except ValidationError:
        raise ReconciliationError(f"The {name} data contains invalid values.") from None


class _Reconciliation:
    """Holds the two documents and collects findings while they are compared."""

    def __init__(self, invoice: Invoice, po: PurchaseOrder, config: ReconciliationConfig):
        self.invoice = invoice
        self.po = po
        self.config = config
        self.discrepancies: list[Discrepancy] = []
        self.warnings: list[str] = []
        self.incomplete = False  # Set when something essential could not be checked.

        self.invoice_tax_included = prices_include_tax(invoice, config)
        self.po_tax_included = prices_include_tax(po, config)
        self.currency_differs = False
        # Amounts are only compared when the currencies agree or one is missing.
        self.currency = invoice.currency or po.currency
        self.tolerances = config.for_currency(self.currency)

    def run(self) -> ReconciliationReport:
        self.warnings += check_formats(self.invoice, self.po)
        missing_fields = find_missing_fields(self.invoice) + find_missing_fields(self.po)
        if any(field.required for field in missing_fields):
            self.incomplete = True

        fields = self._compare_header()
        lines = self._compare_lines()
        coverage = self._invoice_coverage(lines)
        if coverage == "PARTIAL":
            self.warnings.append(
                "This looks like a partial invoice. Earlier invoices against the same PO are "
                "not checked, so confirm the order has not been billed twice."
            )
        totals = self._compare_totals(coverage)
        fields += totals
        calculations = self._check_calculations()

        if self.incomplete:
            self.warnings.append("Some important details could not be checked. Review them manually.")
        if any(discrepancy.severity != "INFO" for discrepancy in self.discrepancies):
            status = "DISCREPANCIES_FOUND"
        else:
            status = "INCOMPLETE" if self.incomplete else "MATCHED"

        # Most serious first. Findings of equal severity keep their order.
        self.discrepancies.sort(key=lambda found: ["HIGH", "MEDIUM", "INFO"].index(found.severity))

        return ReconciliationReport(
            reconciliation_status=status,
            field_comparisons=fields,
            line_item_comparisons=lines,
            discrepancies=self.discrepancies,
            warnings=self.warnings,
            missing_fields=missing_fields,
            financial_summary=self._financial_summary(coverage, totals[-1], calculations),
            reconciliation_timestamp=datetime.now(timezone.utc),
        )

    def _add(self, kind: str, severity: str, description: str, expected=None, actual=None) -> None:
        self.discrepancies.append(
            Discrepancy(discrepancy_type=kind, severity=severity, description=description,
                        expected_value=expected, actual_value=actual)
        )

    # -- Vendor, PO number and currency -------------------------------------

    def _compare_header(self) -> list[FieldComparison]:
        invoice, po = self.invoice, self.po
        name = compare_text("vendor_name", invoice.vendor_name, po.vendor_name, normalise_company)
        address = compare_text("vendor_address", invoice.vendor_address, po.vendor_address)
        gstin = compare_text("vendor_gstin", invoice.vendor_gstin, po.vendor_gstin, normalise_code)
        po_number = compare_text(
            "purchase_order_number", invoice.purchase_order_number, po.po_number, normalise_po_number
        )
        currency = compare_text("currency", invoice.currency, po.currency, normalise_code)
        self.currency_differs = currency.status == "MISMATCH"

        if name.status == "MISMATCH":
            same_gstin = gstin.status == "MATCH"
            note = " The GSTIN is the same, so it may be another name for the same vendor."
            self._add("VENDOR_NAME_MISMATCH", "MEDIUM" if same_gstin else "HIGH",
                      "The vendor name on the invoice is not the vendor on the PO."
                      + (note if same_gstin else ""), po.vendor_name, invoice.vendor_name)
        if gstin.status == "MISMATCH":
            self._add("GSTIN_MISMATCH", "HIGH", "The vendor GSTIN differs from the PO.",
                      po.vendor_gstin, invoice.vendor_gstin)
        elif gstin.status == "MISSING":
            self.warnings.append("The vendor GSTIN could not be compared, because it is not on both documents.")
        if po_number.status == "MISMATCH":
            self._add("PO_REFERENCE_MISMATCH", "HIGH", "The invoice refers to a different PO.",
                      po.po_number, invoice.purchase_order_number)
        if currency.status == "MISMATCH":
            self._add("CURRENCY_MISMATCH", "HIGH", CURRENCY_REASON, po.currency, invoice.currency)
        elif currency.status == "MISSING":
            self.warnings.append(
                "The currency is not on both documents. Amounts were compared as if it is the same."
            )
        if address.status == "MISMATCH":
            # Vendors often have several addresses and ways to write them.
            self.warnings.append("The vendor address is written differently on the two documents.")

        comparisons = [name, address, gstin, po_number, currency]
        self._note_unchecked(comparisons, ESSENTIAL_FIELDS)
        return comparisons

    def _note_unchecked(self, comparisons: list[FieldComparison], essential: set[str]) -> None:
        if any(
            comparison.field_name in essential
            and comparison.status in ("MISSING", "NOT_COMPARABLE")
            for comparison in comparisons
        ):
            self.incomplete = True

    # -- Line items -----------------------------------------------------------

    def _compare_lines(self) -> list[LineItemComparison]:
        results = []
        for match in match_line_items(self.invoice.line_items, self.po.line_items):
            invoice_items = [self.invoice.line_items[index] for index in match.invoice_indexes]
            po_items = [self.po.line_items[index] for index in match.po_indexes]
            first = (invoice_items or po_items)[0]
            label = first.description or first.item_code or "Unnamed item"

            comparisons = []
            if match.status == "MATCHED":
                comparisons = self._compare_line(label, invoice_items[0], po_items[0])
                self._note_unchecked(comparisons, ESSENTIAL_LINE_FIELDS)
            elif match.status == "NOT_ON_PO":
                self._add("ITEM_NOT_ON_PO", "HIGH",
                          f"{label}: billed on the invoice but not found on the PO.",
                          None, first.quantity)
            elif match.status == "NOT_INVOICED":
                self._add("PO_ITEM_NOT_INVOICED", "INFO",
                          f"{label}: ordered but not on this invoice. It may be billed later.",
                          first.quantity, None)
            else:
                self.incomplete = True
                self.warnings.append(f"{label}: {match.explanation}")
                self._check_ambiguous_quantity(label, invoice_items, po_items)
            results.append(
                LineItemComparison(match=match, description=label, field_comparisons=comparisons)
            )
        return results

    def _check_ambiguous_quantity(
        self, label: str, invoice_items: list[LineItem], po_items: list[LineItem]
    ) -> None:
        """Even when lines cannot be paired, their combined quantity can be too high."""
        billed = sum_all([item.quantity for item in invoice_items])
        ordered = sum_all([item.quantity for item in po_items])
        units = {normalise_unit(item.unit) for item in invoice_items + po_items if item.unit}
        if billed is None or ordered is None or len(units) > 1:
            return
        if billed - ordered > self.config.quantity_tolerance:
            self._add("QUANTITY_EXCEEDS_PO", "HIGH",
                      f"{label}: the invoice lines together bill more than the PO lines order.",
                      ordered, billed)

    def _compare_line(self, label: str, billed: LineItem, ordered: LineItem) -> list[FieldComparison]:
        config = self.config
        description = compare_text("description", billed.description, ordered.description)
        code = compare_text("item_code", billed.item_code, ordered.item_code, normalise_code)
        if description.status == "MISMATCH":
            self.warnings.append(
                f"{label}: the item code matches but the description differs. Check that it is the same item."
            )

        unit = compare_text("unit", billed.unit, ordered.unit, normalise_unit)
        quantity = compare_numbers(
            "quantity", billed.quantity, ordered.quantity, config.quantity_tolerance
        )
        price = self._compare_amount(
            "unit_price", billed.unit_price, ordered.unit_price,
            config.unit_price_tolerance(self.currency, billed.quantity),
        )
        if unit.status == "MISMATCH":
            self._add("UNIT_MISMATCH", "MEDIUM", f"{label}: the unit of measure differs from the PO.",
                      ordered.unit, billed.unit)
            reason = "The units differ, so this cannot be compared."
            quantity = self._replace(quantity, reason)
            price = self._replace(price, reason)
        elif None not in (self.invoice_tax_included, self.po_tax_included) and (
            self.invoice_tax_included != self.po_tax_included
        ):
            price = self._replace(price, "Only one document's prices include tax.")

        if quantity.status == "MISMATCH":
            if billed.quantity > ordered.quantity:
                self._add("QUANTITY_EXCEEDS_PO", "HIGH", f"{label}: more was billed than ordered.",
                          ordered.quantity, billed.quantity)
            else:
                self._add("QUANTITY_BELOW_PO", "INFO",
                          f"{label}: less was billed than ordered. This is normal for a partial invoice.",
                          ordered.quantity, billed.quantity)
        if price.status == "MISMATCH":
            higher = billed.unit_price > ordered.unit_price
            self._add("UNIT_PRICE_MISMATCH", "HIGH" if higher else "MEDIUM",
                      f"{label}: the unit price is {'higher' if higher else 'lower'} than on the PO.",
                      ordered.unit_price, billed.unit_price)

        tax_rate = compare_numbers(
            "tax_rate", billed.tax_rate, ordered.tax_rate, config.tax_rate_tolerance
        )
        if tax_rate.status == "MISMATCH":
            self._add("TAX_RATE_MISMATCH", "MEDIUM", f"{label}: the tax rate differs from the PO.",
                      ordered.tax_rate, billed.tax_rate)

        # Tax and line totals follow from quantity and price, so they can only be
        # compared directly when those agree.
        same_basis = quantity.status == price.status == "MATCH"
        reason = "The quantity or unit price does not match."
        amounts = []
        for name in ("tax_amount", "line_total"):
            values = getattr(billed, name), getattr(ordered, name)
            comparison = self._compare_amount(name, *values, self.tolerances.line_amount)
            if not same_basis:
                comparison = self._replace(comparison, reason)
            elif name == "line_total" and self._line_total_basis_differs(billed, ordered):
                comparison = self._replace(comparison, "Only one of the two line totals includes tax.")
            if comparison.status == "MISMATCH":
                self._add(f"{name.upper()}_MISMATCH", "MEDIUM",
                          f"{label}: the {name.replace('_', ' ')} differs from the PO.",
                          values[1], values[0])
            amounts.append(comparison)

        return [description, code, quantity, unit, price, tax_rate, *amounts]

    def _compare_amount(
        self, name: str, billed: Decimal | None, ordered: Decimal | None, tolerance: Decimal
    ) -> FieldComparison:
        comparison = compare_numbers(name, billed, ordered, tolerance)
        return self._replace(comparison, CURRENCY_REASON) if self.currency_differs else comparison

    @staticmethod
    def _replace(comparison: FieldComparison, reason: str) -> FieldComparison:
        """Mark a comparison as not comparable. A missing value stays MISSING."""
        if comparison.status == "MISSING":
            return comparison
        return not_comparable(
            comparison.field_name, comparison.invoice_value, comparison.po_value, reason
        )

    def _line_total_basis_differs(self, billed: LineItem, ordered: LineItem) -> bool:
        """True if one line total clearly includes tax and the other clearly does not."""

        def includes_tax(item: LineItem) -> bool | None:
            if None in (item.quantity, item.unit_price, item.line_total):
                return None
            amount = item.quantity * item.unit_price
            if abs(item.line_total - amount) <= self.tolerances.line_amount:
                return False
            tax = item.tax_amount
            if tax is None and item.tax_rate is not None:
                tax = amount * item.tax_rate / 100
            if tax and abs(item.line_total - amount - tax) <= self.tolerances.line_amount:
                return True
            return None

        # Lines without tax have the same total either way.
        if not (billed.tax_rate or billed.tax_amount or ordered.tax_rate or ordered.tax_amount):
            return False
        return {includes_tax(billed), includes_tax(ordered)} == {True, False}

    def _invoice_coverage(self, lines: list[LineItemComparison]) -> str:
        """Judge from the lines how much of the order this invoice bills."""
        if any(discrepancy.discrepancy_type in ("QUANTITY_EXCEEDS_PO", "ITEM_NOT_ON_PO")
               for discrepancy in self.discrepancies):
            return "EXCEEDS_ORDER"
        if not self.invoice.line_items or not self.po.line_items:
            return "UNKNOWN"

        partial = False
        for line in lines:
            if line.match.status == "AMBIGUOUS":
                return "UNKNOWN"
            if line.match.status == "NOT_INVOICED":
                partial = True
                continue
            quantity = next(
                field for field in line.field_comparisons if field.field_name == "quantity"
            )
            if quantity.status in ("MISSING", "NOT_COMPARABLE"):
                return "UNKNOWN"
            partial = partial or quantity.status == "MISMATCH"
        return "PARTIAL" if partial else "FULL"

    # -- Totals ---------------------------------------------------------------

    def _compare_totals(self, coverage: str) -> list[FieldComparison]:
        """Compare the totals. The grand total is always the last result."""
        line_count = max(len(self.invoice.line_items), len(self.po.line_items))
        tolerance = self.config.sum_tolerance(self.currency, line_count)
        results = [
            self._compare_total(
                name, getattr(self.invoice, name), getattr(self.po, name), coverage, tolerance
            )
            for name in ("subtotal", "tax_amount")
        ]
        results.append(self._compare_grand_total(coverage))
        for comparison in results:
            if comparison.status == "MISMATCH":
                name = comparison.field_name
                label = name.replace("_", " ")
                direction = "more" if comparison.invoice_value > comparison.po_value else "less"
                self._add(f"{name.upper()}_MISMATCH", "HIGH" if name == "grand_total" else "MEDIUM",
                          f"The invoice {label} is {direction} than the PO {label}.",
                          comparison.po_value, comparison.invoice_value)
        return results

    def _compare_total(
        self, name: str, billed: Decimal | None, ordered: Decimal | None, coverage: str,
        tolerance: Decimal,
    ) -> FieldComparison:
        comparison = self._compare_amount(name, billed, ordered, tolerance)
        # A lower total is only a problem when the whole order was billed.
        if comparison.status == "MISMATCH" and billed < ordered and coverage != "FULL":
            reason = {
                "PARTIAL": "The invoice covers part of the order, so a lower amount is expected.",
                "EXCEEDS_ORDER": "The lines billed differ from the order, so see the line items instead.",
                "UNKNOWN": "The invoice may cover only part of the order.",
            }[coverage]
            return self._replace(comparison, reason)
        return comparison

    def _compare_grand_total(self, coverage: str) -> FieldComparison:
        billed, ordered = self.invoice.grand_total, self.po.grand_total
        missing = missing_comparison("grand_total", billed, ordered)
        if missing:
            return missing

        invoice_basis = total_tax_basis(self.invoice, self.config)
        po_basis = total_tax_basis(self.po, self.config)
        tolerance = self.config.grand_total_tolerance(self.currency, billed, ordered)
        comparison = self._compare_total("grand_total", billed, ordered, coverage, tolerance)
        if self.currency_differs or invoice_basis == po_basis == "INCLUDED":
            return comparison
        if comparison.status == "MATCH" and po_basis != "EXCLUDED" and invoice_basis != "EXCLUDED":
            return comparison

        # The PO total is, or may be, before tax. Compare like with like.
        before_tax = self.invoice.subtotal
        if po_basis != "INCLUDED" and before_tax is not None:
            difference = before_tax - ordered
            tolerance = self.config.grand_total_tolerance(self.currency, before_tax, ordered)
            if abs(difference) <= tolerance:
                return FieldComparison(
                    field_name="grand_total", invoice_value=billed, po_value=ordered, status="MATCH",
                    explanation="The PO total appears to be before tax. It agrees with the "
                    f"invoice subtotal of {format_number(before_tax)}.",
                )
            if difference > 0:
                return FieldComparison(
                    field_name="grand_total", invoice_value=billed, po_value=ordered,
                    status="MISMATCH",
                    explanation=f"Even before tax, the invoice is {format_number(difference)} "
                    "higher than the PO.",
                )
        if invoice_basis == "UNKNOWN" and po_basis == "INCLUDED" and billed > ordered:
            return comparison  # Adding any tax would only make the invoice higher still.
        return not_comparable(
            "grand_total", billed, ordered,
            "It is unclear whether both totals include tax, so they cannot be compared.",
        )

    # -- Arithmetic -------------------------------------------------------------

    def _check_calculations(self) -> list[Calculation]:
        invoice_results = check_calculations(self.invoice, self.config)
        po_results = check_calculations(self.po, self.config)
        for result in invoice_results:
            if result.status == "MISMATCH":
                severity = "HIGH" if result.name in ("Subtotal", "Grand total") else "MEDIUM"
                self._add("CALCULATION_ERROR", severity,
                          f"Invoice arithmetic, {result.name}: {result.explanation}",
                          result.calculated_value, result.printed_value)
        for result in po_results:
            if result.status == "MISMATCH":
                self.warnings.append(f"PO arithmetic, {result.name}: {result.explanation}")
        if invoice_results[-1].status == "NOT_VERIFIABLE":  # The grand total.
            self.incomplete = True
            self.warnings.append("The invoice's grand total could not be verified by calculation.")
        return invoice_results + po_results

    def _financial_summary(
        self, coverage: str, grand_total: FieldComparison, calculations: list[Calculation]
    ) -> FinancialSummary:
        invoice, po = self.invoice, self.po
        if self.currency_differs:
            currency_status = "DIFFERENT"
        else:
            currency_status = "SAME" if invoice.currency and po.currency else "UNCONFIRMED"

        same_basis = (
            total_tax_basis(invoice, self.config)
            == total_tax_basis(po, self.config)
            == "INCLUDED"
        )
        difference = None
        if same_basis and not self.currency_differs and grand_total.status != "MISSING":
            difference = invoice.grand_total - po.grand_total

        return FinancialSummary(
            invoice_currency=invoice.currency,
            po_currency=po.currency,
            currency_status=currency_status,
            invoice_coverage=coverage,
            invoice_prices_include_tax=self.invoice_tax_included,
            po_prices_include_tax=self.po_tax_included,
            invoice_grand_total=invoice.grand_total,
            po_grand_total=po.grand_total,
            grand_total_difference=difference,
            calculations=calculations,
        )
