"""Tests for the reconciliation rules, using fictional data only.

Run from the project folder:  python -m pytest
"""

from datetime import timedelta
from decimal import Decimal

import pytest

from modules.matching import match_line_items
from modules.reconciliation import ReconciliationError, reconcile_documents
from modules.schemas import Invoice, LineItem, PurchaseOrder
from modules.validator import (
    CurrencyTolerances,
    ReconciliationConfig,
    normalise_text,
    round_money,
)

LAPTOP = ("LAP-14", "Laptop 14 inch", "5", "52000.00")
MONITOR = ("MON-24", "Monitor 24 inch", "10", "11500.00")
KEYBOARD = ("KEY-01", "Wireless keyboard", "15", "1200.00")
ITEMS = [LAPTOP, MONITOR, KEYBOARD]


def item(code, description, quantity, price, rate="18") -> dict:
    """A line whose tax and total are consistent. The line total includes tax."""
    amount = Decimal(quantity) * Decimal(price)
    tax = amount * Decimal(rate) / 100
    return {
        "item_code": code, "description": description, "quantity": quantity, "unit": "Nos",
        "unit_price": price, "tax_rate": rate, "tax_amount": tax, "line_total": amount + tax,
    }


def with_totals(items: list, **fields) -> dict:
    lines = [entry if isinstance(entry, dict) else item(*entry) for entry in items]
    subtotal = sum(Decimal(line["quantity"]) * Decimal(line["unit_price"]) for line in lines)
    tax = sum(line["tax_amount"] for line in lines)
    return {
        "vendor_name": "Northwind Demo Supplies Pvt Ltd",
        "vendor_address": "12 Sample Street, Chennai 600001",
        "vendor_gstin": "33ABCDE1234F1Z5", "currency": "INR", "line_items": lines,
        "subtotal": subtotal, "tax_amount": tax, "grand_total": subtotal + tax,
    } | fields


def make_invoice(items=ITEMS, **changes) -> dict:
    fields = {"invoice_number": "INV-1", "invoice_date": "2026-06-18",
              "purchase_order_number": "PO-88"}
    return with_totals(items, **(fields | changes))


def make_po(items=ITEMS, **changes) -> dict:
    return with_totals(items, **({"po_number": "PO-88", "po_date": "2026-06-02"} | changes))


def types(report, include_info=False) -> set[str]:
    return {found.discrepancy_type for found in report.discrepancies
            if include_info or found.severity != "INFO"}


def find(report, discrepancy_type):
    found = [entry for entry in report.discrepancies if entry.discrepancy_type == discrepancy_type]
    assert len(found) == 1, report.discrepancies
    return found[0]


def field(report, name, line=None):
    source = report.field_comparisons if line is None else (
        report.line_item_comparisons[line].field_comparisons)
    return next(entry for entry in source if entry.field_name == name)


def calculation(report, name, document="invoice"):
    return next(entry for entry in report.financial_summary.calculations
                if (entry.document, entry.name) == (document, name))


# --- Whole documents -------------------------------------------------------


def test_fully_matching_documents():
    report = reconcile_documents(make_invoice(), make_po())
    assert report.reconciliation_status == "MATCHED"
    assert (report.discrepancies, report.warnings, report.missing_fields) == ([], [], [])
    assert all(entry.status == "MATCH" for entry in report.field_comparisons)
    assert all(entry.status == "MATCH" for entry in report.financial_summary.calculations)
    assert report.financial_summary.invoice_coverage == "FULL"
    assert report.financial_summary.grand_total_difference == 0
    assert report.reconciliation_timestamp.utcoffset() == timedelta(0)


def test_inputs_are_not_changed_and_models_are_accepted():
    invoice, po = Invoice(**make_invoice()), PurchaseOrder(**make_po())
    before = invoice.model_copy(deep=True), po.model_copy(deep=True)
    assert reconcile_documents(invoice, po).reconciliation_status == "MATCHED"
    assert (invoice, po) == before


@pytest.mark.parametrize("bad", [None, "text", {}, {"foo": 1}, {"grand_total": "lots"}])
def test_invalid_input_raises_a_clear_error(bad):
    with pytest.raises(ReconciliationError, match="invoice data"):
        reconcile_documents(bad, make_po())


# --- Vendor, PO number, currency and dates -----------------------------------


def test_vendor_name_mismatch():
    report = reconcile_documents(
        make_invoice(vendor_name="Other Traders", vendor_gstin="29PQRSX5678K1Z3"), make_po())
    found = find(report, "VENDOR_NAME_MISMATCH")
    assert found.severity == "HIGH"
    assert (found.expected_value, found.actual_value) == (
        "Northwind Demo Supplies Pvt Ltd", "Other Traders")
    # The same GSTIN makes a different name less alarming, but still reported.
    report = reconcile_documents(make_invoice(vendor_name="Other Traders"), make_po())
    assert find(report, "VENDOR_NAME_MISMATCH").severity == "MEDIUM"


def test_writing_style_is_not_a_mismatch():
    report = reconcile_documents(
        make_invoice(vendor_name="  NORTHWIND demo supplies Private Limited. ",
                     vendor_gstin="33abcde1234f1z5", purchase_order_number="po 88", currency="inr"),
        make_po())
    assert report.reconciliation_status == "MATCHED"


def test_gstin_mismatch():
    report = reconcile_documents(make_invoice(vendor_gstin="29PQRSX5678K1Z3"), make_po())
    assert types(report) == {"GSTIN_MISMATCH"}
    assert field(report, "vendor_gstin").status == "MISMATCH"


def test_po_reference_mismatch():
    report = reconcile_documents(make_invoice(purchase_order_number="PO-99"), make_po())
    assert types(report) == {"PO_REFERENCE_MISMATCH"}
    assert report.reconciliation_status == "DISCREPANCIES_FOUND"


def test_different_currencies_stop_amounts_being_compared():
    report = reconcile_documents(make_invoice(currency="USD"), make_po())
    assert types(report) == {"CURRENCY_MISMATCH"}
    assert field(report, "grand_total").status == "NOT_COMPARABLE"
    assert field(report, "unit_price", line=0).status == "NOT_COMPARABLE"
    assert field(report, "quantity", line=0).status == "MATCH"
    assert report.financial_summary.grand_total_difference is None


def test_missing_currency_is_stated():
    report = reconcile_documents(make_invoice(), make_po(currency=None))
    assert report.financial_summary.currency_status == "UNCONFIRMED"
    assert report.reconciliation_status == "INCOMPLETE"


@pytest.mark.parametrize(("printed", "warning"), [
    ("2026-05-01", "before the PO"), ("2999-01-01", "in the future"), ("03/04/2026", "unclear"),
    ("18 Jun 2026", None)])
def test_invoice_date(printed, warning):
    warnings = reconcile_documents(make_invoice(invoice_date=printed), make_po()).warnings
    assert [warning in text for text in warnings] == ([True] if warning else [])


# --- Quantities, prices and tax ----------------------------------------------


def test_quantity_above_po():
    items = [("LAP-14", "Laptop 14 inch", "6", "52000.00"), MONITOR, KEYBOARD]
    report = reconcile_documents(make_invoice(items), make_po())
    found = find(report, "QUANTITY_EXCEEDS_PO")
    assert (found.severity, found.expected_value, found.actual_value) == ("HIGH", 5, 6)
    assert report.financial_summary.invoice_coverage == "EXCEEDS_ORDER"
    # The higher tax and line total follow from the quantity: not reported twice.
    assert field(report, "line_total", line=0).status == "NOT_COMPARABLE"


def test_quantity_below_po_is_only_information():
    items = [("LAP-14", "Laptop 14 inch", "3", "52000.00"), MONITOR, KEYBOARD]
    report = reconcile_documents(make_invoice(items), make_po())
    assert field(report, "quantity", line=0).status == "MISMATCH"
    assert types(report) == set()
    assert find(report, "QUANTITY_BELOW_PO").severity == "INFO"


@pytest.mark.parametrize(("price", "severity"), [("52500.00", "HIGH"), ("51000.00", "MEDIUM")])
def test_unit_price_mismatch(price, severity):
    items = [("LAP-14", "Laptop 14 inch", "5", price), MONITOR, KEYBOARD]
    report = reconcile_documents(make_invoice(items), make_po())
    assert find(report, "UNIT_PRICE_MISMATCH").severity == severity
    assert find(report, "UNIT_PRICE_MISMATCH").actual_value == Decimal(price)
    # The whole order was billed, so even a lower total is a difference.
    assert "GRAND_TOTAL_MISMATCH" in types(report)


def test_tax_mismatch():
    items = [(*LAPTOP, "28"), MONITOR, KEYBOARD]
    report = reconcile_documents(make_invoice(items), make_po())
    assert report.discrepancies[0].severity == "HIGH"  # The most serious come first.
    assert {"TAX_RATE_MISMATCH", "TAX_AMOUNT_MISMATCH", "GRAND_TOTAL_MISMATCH"} <= types(report)
    assert field(report, "subtotal").status == "MATCH"
    assert calculation(report, "Tax amount").status == "MATCH"  # Its own sums are right.


def test_unit_mismatch_makes_quantity_not_comparable():
    boxed = item(*LAPTOP) | {"unit": "Box"}
    report = reconcile_documents(make_invoice([boxed]), make_po([LAPTOP]))
    assert "UNIT_MISMATCH" in types(report)
    assert field(report, "quantity", line=0).status == "NOT_COMPARABLE"
    assert report.financial_summary.invoice_coverage == "UNKNOWN"
    same = item(*LAPTOP) | {"unit": "pcs"}
    assert types(reconcile_documents(make_invoice([same]), make_po([LAPTOP]))) == set()


# --- Totals ------------------------------------------------------------------


def test_grand_total_mismatch():
    wrong = make_invoice()["grand_total"] + 5000
    report = reconcile_documents(make_invoice(grand_total=wrong), make_po())
    assert types(report) == {"GRAND_TOTAL_MISMATCH", "CALCULATION_ERROR"}
    assert report.financial_summary.grand_total_difference == 5000
    assert calculation(report, "Grand total").calculated_value == Decimal("463740")


def test_wrong_subtotal_is_found_by_recalculating():
    report = reconcile_documents(make_invoice(subtotal="380000", grand_total="450740"), make_po())
    assert calculation(report, "Subtotal").status == "MISMATCH"
    assert calculation(report, "Subtotal").calculated_value == Decimal("393000")
    assert calculation(report, "Grand total").status == "MATCH"


def test_partial_invoice_is_not_a_problem():
    report = reconcile_documents(make_invoice([("LAP-14", "Laptop 14 inch", "2", "52000.00")]), make_po())
    assert report.reconciliation_status == "MATCHED"
    assert report.financial_summary.invoice_coverage == "PARTIAL"
    assert field(report, "grand_total").status == "NOT_COMPARABLE"
    assert types(report, include_info=True) == {"QUANTITY_BELOW_PO", "PO_ITEM_NOT_INVOICED"}
    assert any("partial invoice" in text for text in report.warnings)


def test_partial_quantity_with_a_total_above_the_po():
    report = reconcile_documents(
        make_invoice([("LAP-14", "Laptop 14 inch", "4", "90000.00")]), make_po([LAPTOP]))
    assert {"UNIT_PRICE_MISMATCH", "GRAND_TOTAL_MISMATCH"} <= types(report)


def test_po_total_before_tax_is_compared_with_the_invoice_subtotal():
    lines = [item(*entry) | {"tax_rate": None, "tax_amount": None, "line_total": None}
             for entry in ITEMS]
    po = make_po() | {"line_items": lines, "subtotal": None, "tax_amount": None}
    report = reconcile_documents(make_invoice(), po | {"grand_total": "393000"})
    assert field(report, "grand_total").status == "MATCH"
    assert "before tax" in field(report, "grand_total").explanation
    assert types(report) == set()
    report = reconcile_documents(make_invoice(), po | {"grand_total": "300000"})
    assert "GRAND_TOTAL_MISMATCH" in types(report)
    report = reconcile_documents(make_invoice(), po | {"grand_total": "400000"})
    assert field(report, "grand_total").status == "NOT_COMPARABLE"


def test_prices_that_include_tax_are_not_taxed_twice():
    line = {"item_code": "A", "description": "Desk", "quantity": 2, "unit_price": 118,
            "tax_rate": 18, "tax_amount": 36, "line_total": 236}
    report = reconcile_documents(
        make_invoice(subtotal=200, tax_amount=36, grand_total=236) | {"line_items": [line]},
        make_po(subtotal=200, tax_amount=36, grand_total=236) | {"line_items": [line]})
    assert report.reconciliation_status == "MATCHED"
    assert report.financial_summary.invoice_prices_include_tax is True
    assert calculation(report, "Subtotal").calculated_value == 200
    # Against a PO priced before tax, the unit prices are not alike.
    report = reconcile_documents(
        make_invoice(subtotal=200, tax_amount=36, grand_total=236) | {"line_items": [line]},
        make_po([("A", "Desk", "2", "100")]))
    assert field(report, "unit_price", line=0).status == "NOT_COMPARABLE"
    assert "UNIT_PRICE_MISMATCH" not in types(report)


def test_line_totals_with_and_without_tax_are_not_a_mismatch():
    before_tax = [item(*entry) | {"line_total": Decimal(entry[2]) * Decimal(entry[3])}
                  for entry in ITEMS]
    report = reconcile_documents(make_invoice(before_tax), make_po())
    assert field(report, "line_total", line=0).status == "NOT_COMPARABLE"
    assert report.reconciliation_status == "MATCHED"


# --- Rounding ------------------------------------------------------------------


def test_decimal_precision_and_rounding():
    # 0.1 + 0.2 style sums are exact: 3 x 0.10 = 0.30.
    line = {"item_code": "A", "description": "Clip", "quantity": "3", "unit_price": "0.10",
            "tax_rate": "0", "tax_amount": "0", "line_total": "0.30"}
    data = {"line_items": [line], "subtotal": "0.30", "tax_amount": "0", "grand_total": "0.30"}
    report = reconcile_documents(make_invoice() | data, make_po() | data)
    assert calculation(report, "Subtotal").calculated_value == Decimal("0.30")
    assert report.reconciliation_status == "MATCHED"
    assert round_money(Decimal("2.345"), "INR") == Decimal("2.35")
    assert round_money(Decimal("2.5"), "JPY") == Decimal("3")
    assert round_money(Decimal("2.3455"), "KWD") == Decimal("2.346")


def grand_total_status(difference, currency, config=None):
    """Compare two orders for 100 whose invoice total is off by `difference`."""
    goods = [("A", "Desk", "1", "100", "0")]
    invoice = make_invoice(goods, currency=currency, grand_total=Decimal(100) + Decimal(difference))
    report = reconcile_documents(
        invoice, make_po(goods, currency=currency), *([config] if config else []))
    assert (report.reconciliation_status == "MATCHED") is (
        field(report, "grand_total").status == "MATCH")
    return field(report, "grand_total").status


@pytest.mark.parametrize(("difference", "currency", "expected"), [
    ("0.50", "INR", "MATCH"), ("-0.50", "INR", "MATCH"), ("0.51", "INR", "MISMATCH"),
    ("0.01", "USD", "MATCH"), ("0.02", "USD", "MISMATCH"),
    ("0.01", "EUR", "MATCH"), ("0.50", "EUR", "MISMATCH")])
def test_grand_total_tolerance_depends_on_currency(difference, currency, expected):
    assert grand_total_status(difference, currency) == expected


def test_tolerances_are_configurable():
    exact = CurrencyTolerances(Decimal(0), Decimal(0), Decimal(0))
    config = ReconciliationConfig(currencies={"INR": exact})
    assert grand_total_status("0.01", "INR", config) == "MISMATCH"
    assert grand_total_status("0.01", "INR") == "MATCH"


def test_grand_total_tolerance_needs_a_rounded_total():
    # 100.40 rounded to 100 is a round-off. 100.70 instead of 100.40 is not.
    goods = [("A", "Desk", "1", "100.40", "0")]
    rounded = reconcile_documents(make_invoice(goods, grand_total="100"), make_po(goods))
    assert rounded.reconciliation_status == "MATCHED"
    changed = reconcile_documents(make_invoice(goods, grand_total="100.70"), make_po(goods))
    assert {"GRAND_TOTAL_MISMATCH", "CALCULATION_ERROR"} <= types(changed)


@pytest.mark.parametrize(("currency", "quantity", "price", "expected"), [
    ("INR", "10", "10.005", "MATCH"), ("INR", "10", "10.006", "MISMATCH"),
    ("USD", "10", "10.001", "MATCH"), ("USD", "10", "10.002", "MISMATCH"),
    # Tiny per item, but real money over the whole quantity.
    ("INR", "10000", "10.005", "MISMATCH"), ("USD", "5000", "10.001", "MISMATCH")])
def test_unit_price_tolerance(currency, quantity, price, expected):
    report = reconcile_documents(
        make_invoice([("A", "Bolt", quantity, price, "0")], currency=currency),
        make_po([("A", "Bolt", quantity, "10.00", "0")], currency=currency))
    assert field(report, "unit_price", line=0).status == expected


@pytest.mark.parametrize(("difference", "expected"), [("0.01", "MATCH"), ("0.02", "MISMATCH")])
def test_line_amount_tolerance(difference, expected):
    line = item("A", "Desk", "1", "100")
    changed = line | {"line_total": line["line_total"] + Decimal(difference)}
    report = reconcile_documents(make_invoice([changed]), make_po([line]))
    assert field(report, "line_total", line=0).status == expected
    assert calculation(report, "Line 1 total").status == expected


def test_grand_total_tolerance_does_not_hide_quantity_or_tax_differences():
    # Each changes the total by less than 0.50, and each must still be found.
    cheap = ("A", "Clip", "10", "0.10", "0")
    more = reconcile_documents(
        make_invoice([("A", "Clip", "11", "0.10", "0")]), make_po([cheap]))
    assert "QUANTITY_EXCEEDS_PO" in types(more)
    taxed = reconcile_documents(make_invoice([("A", "Desk", "1", "2", "28")]),
                                make_po([("A", "Desk", "1", "2", "18")]))
    assert {"TAX_RATE_MISMATCH", "TAX_AMOUNT_MISMATCH"} <= types(taxed)
    wrong_tax = make_invoice([("A", "Desk", "1", "100")], tax_amount="18.40", grand_total="118.40")
    report = reconcile_documents(wrong_tax, make_po([("A", "Desk", "1", "100")]))
    assert calculation(report, "Tax amount").status == "MISMATCH"


# --- Missing values --------------------------------------------------------------


def test_missing_required_fields():
    report = reconcile_documents(make_invoice(invoice_number=None, vendor_name=None), make_po())
    required = {entry.field_name for entry in report.missing_fields if entry.required}
    assert required == {"invoice_number", "vendor_name"}
    assert field(report, "vendor_name").status == "MISSING"
    assert report.reconciliation_status == "INCOMPLETE"


def test_missing_is_never_treated_as_zero():
    lines = [item(*LAPTOP) | {"quantity": None}, item(*MONITOR), item(*KEYBOARD)]
    invoice = make_invoice(subtotal=None) | {"line_items": lines}
    report = reconcile_documents(invoice, make_po())
    assert field(report, "quantity", line=0).status == "MISSING"
    assert field(report, "quantity", line=0).invoice_value is None
    for name in ("Subtotal", "Grand total", "Line 1 total"):
        assert calculation(report, name).status == "NOT_VERIFIABLE"
        assert calculation(report, name).calculated_value is None
    assert types(report, include_info=True) == set()
    assert report.reconciliation_status == "INCOMPLETE"


def test_zero_is_a_real_value():
    report = reconcile_documents(make_invoice([(*LAPTOP, "0")]), make_po([LAPTOP]))
    assert field(report, "tax_rate", line=0).status == "MISMATCH"
    assert find(report, "TAX_RATE_MISMATCH").actual_value == 0


# --- Line matching -----------------------------------------------------------------


def lines(*entries) -> list[LineItem]:
    return [LineItem(item_code=code, description=text) for code, text in entries]


def test_items_in_a_different_order():
    report = reconcile_documents(make_invoice(ITEMS[::-1]), make_po())
    assert report.reconciliation_status == "MATCHED"
    pairs = [(line.match.invoice_indexes, line.match.po_indexes)
             for line in report.line_item_comparisons]
    assert pairs == [([0], [2]), ([1], [1]), ([2], [0])]


def test_description_is_used_without_codes_and_ignores_style():
    [match] = match_line_items(lines((None, "LAPTOP,  14-inch")), lines(("L1", "Laptop 14 inch")))
    assert (match.status, match.method) == ("MATCHED", "DESCRIPTION")
    assert normalise_text("Cable 1.5 mm") != normalise_text("Cable 15 mm")


def test_unmatched_invoice_item():
    report = reconcile_documents(
        make_invoice([*ITEMS, ("CAB-09", "HDMI cable", "4", "650")]), make_po())
    assert find(report, "ITEM_NOT_ON_PO").severity == "HIGH"
    assert report.line_item_comparisons[3].match.status == "NOT_ON_PO"


def test_po_item_not_invoiced():
    report = reconcile_documents(make_invoice([LAPTOP, MONITOR]), make_po())
    assert find(report, "PO_ITEM_NOT_INVOICED").severity == "INFO"
    assert report.line_item_comparisons[-1].match.po_indexes == [2]
    assert report.reconciliation_status == "MATCHED"


def test_similar_items_are_suggested_but_not_matched():
    first, second = match_line_items(
        lines((None, "Laptop 15 inch")), lines((None, "Laptop 14 inch")))
    assert (first.status, second.status) == ("NOT_ON_PO", "NOT_INVOICED")
    assert "Laptop 14 inch" in first.explanation


def test_duplicate_descriptions_are_ambiguous():
    [match] = match_line_items(
        lines((None, "Chair"), (None, "chair")), lines((None, "Chair"), (None, "Chair")))
    assert match.status == "AMBIGUOUS"
    assert (match.invoice_indexes, match.po_indexes) == ([0, 1], [0, 1])


def test_ambiguous_lines_are_incomplete_and_still_checked_for_overbilling():
    po = make_po([(None, "Chair", "5", "100"), (None, "Chair", "5", "120")])
    within = make_invoice([(None, "Chair", "4", "100"), (None, "Chair", "5", "120")])
    report = reconcile_documents(within, po)
    assert report.reconciliation_status == "INCOMPLETE"
    over = make_invoice([(None, "Chair", "6", "100"), (None, "Chair", "5", "120")])
    assert find(reconcile_documents(over, po), "QUANTITY_EXCEEDS_PO").actual_value == 11


def test_repeated_code_is_separated_by_description():
    matches = match_line_items(
        lines(("A", "Blue"), ("A", "Red")), lines(("A", "Red"), ("A", "Blue")))
    assert [(match.invoice_indexes, match.po_indexes) for match in matches] == [([0], [1]), ([1], [0])]


def test_same_description_with_different_codes_is_not_forced():
    [match] = match_line_items(lines(("A1", "Chair")), lines(("B2", "Chair")))
    assert match.status == "AMBIGUOUS"


def test_line_without_any_identification():
    first, _ = match_line_items(lines((None, None)), lines((None, "Chair")))
    assert first.status == "AMBIGUOUS"
