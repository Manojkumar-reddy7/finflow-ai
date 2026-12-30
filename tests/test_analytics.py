"""Tests for the dashboard calculations, the charts and the CSV reports.

The runs are really processed and saved, each test in its own temporary database.
"""

import csv
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from streamlit.testing.v1 import AppTest
from test_database import APPROVED, FILES, REJECTED, REVIEW, process, read
from test_reconciliation import KEYBOARD, LAPTOP, MONITOR, make_po

from database import db_manager as db
from modules import analytics
from modules.analytics import (
    RunFilter,
    calculate_metrics,
    count_by_period,
    count_findings,
    count_statuses,
    filter_runs,
    load_runs,
)
from modules.charts import count_chart, decision_chart, trend_chart, value_chart
from modules.processing_service import record_failure, record_unreadable
from modules.report_generator import (
    LINE_ITEM_COLUMNS,
    REPORT_COLUMNS,
    build_line_item_report,
    build_report,
    safe_text,
    to_csv,
)

pytestmark = pytest.mark.usefixtures("database")

DAY = date(2026, 6, 10)
ACME = {"vendor_name": "Acme Traders", "vendor_gstin": "27PQRSX5678K1Z3"}


def move(run_id, day, at=time(12)):
    """Change when a run was processed, given in this computer's time zone."""
    when = db._timestamp(datetime.combine(day, at).astimezone())
    with db.get_connection(write=True) as connection:
        connection.execute(
            "UPDATE processing_runs SET processing_timestamp = ? WHERE id = ?", (when, run_id))


def usd(number, vendor=None, **changes):
    """Process an approved invoice in USD, worth 118."""
    vendor = vendor or {}
    items = [("X", "Cable", "1", "100")]
    return process(po=make_po(items, currency="USD", **vendor), items=items, currency="USD",
                   invoice_number=number, **vendor, **changes)


def fail():
    return record_failure(db.new_run_id(), ["Gemini is unavailable."], FILES)


def select(**conditions):
    return filter_runs(read(load_runs), RunFilter(**conditions))


def metrics(**conditions):
    return calculate_metrics(select(**conditions))


def totals(result):
    return {value.currency: value.total for value in result.values}


def parse(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))


def report(**conditions):
    return parse(to_csv(build_report(select(**conditions)), REPORT_COLUMNS))


# --- Metrics --------------------------------------------------------------------


def test_empty_database():
    result = metrics()
    assert (result.runs, result.invoices, result.values, result.without_value) == (0, 0, [], 0)
    assert result.approval_rate is None  # Not 0%: nothing was evaluated.
    assert result.decisions == {APPROVED: 0, REJECTED: 0, REVIEW: 0}
    assert count_by_period([], "Daily") == count_findings([]) == []
    assert set(count_statuses([]).values()) == {0}


def test_metrics_and_approval_rate():
    process(invoice_number="A-1")
    process(invoice_number="B-777", purchase_order_number="PO-99")
    process(invoice_number="C-5555", vendor_name="Someone Else")
    record_unreadable(db.new_run_id(), ["Invoice: it is a scan."], FILES)
    fail()
    result = metrics()
    assert (result.runs, result.failed_runs, result.invoices) == (5, 1, 4)
    assert result.decisions == {APPROVED: 1, REJECTED: 1, REVIEW: 2}
    # The scan needs a review, but was not evaluated, so it is not in the approval rate.
    assert (result.evaluated, result.unidentified, result.without_value) == (3, 1, 1)
    assert f"{result.approval_rate:.1f}" == "33.3"
    assert count_statuses(select()) == {"COMPLETED": 3, "INCOMPLETE": 1, "FAILED": 1}


def test_only_failed_runs_give_no_rate_and_no_invoices():
    fail()
    result = metrics()
    assert (result.runs, result.invoices, result.approval_rate) == (1, 0, None)


def test_an_approved_invoice_stays_approved_and_is_counted_once():
    first = process()
    for _ in range(2):
        assert process().decision.final_decision == REJECTED
    result = metrics()
    assert (result.runs, result.invoices, result.approval_rate) == (3, 1, 100)
    assert result.decisions == {APPROVED: 1, REJECTED: 0, REVIEW: 0}
    assert totals(result) == {"INR": Decimal("463740")}
    assert [run["run_id"] for run in select() if run["is_current"]] == [first.run_id]


def test_a_filter_never_changes_an_invoice_or_counts_it_twice():
    first, second = process(), process()
    move(first.run_id, DAY)
    move(second.run_id, DAY + timedelta(days=1))
    # Only the duplicate is in the filter. It must not appear as a rejected invoice.
    for result in (metrics(decisions=(REJECTED,)), metrics(start=DAY + timedelta(days=1))):
        assert (result.runs, result.invoices, result.values) == (1, 0, [])
    parts = [metrics(decisions=(decision,)).invoices for decision in (APPROVED, REJECTED, REVIEW)]
    assert sum(parts) == metrics().invoices == 1


def test_a_corrected_invoice_counts_by_its_latest_result():
    process(purchase_order_number="PO-99")
    corrected = process(grand_total="463740.00")
    assert corrected.decision.final_decision == REVIEW
    assert metrics().decisions == {APPROVED: 0, REJECTED: 0, REVIEW: 1}


@pytest.mark.parametrize("changes, invoices", [
    ({"invoice_number": "inv 1"}, 1),  # The same number, written differently.
    ({"vendor_gstin": None}, 1),  # The same vendor by name.
    ({"invoice_number": "INV-2"}, 2),
    (ACME, 2),  # Another vendor may use the same number.
])
def test_what_counts_as_the_same_invoice(changes, invoices):
    process()
    process(**changes)
    result = metrics()
    assert (result.runs, result.invoices) == (2, invoices)


def test_currencies_are_kept_apart():
    process()
    usd("U-1")
    usd("U-22222")
    result = metrics()
    assert totals(result) == {"INR": Decimal("463740"), "USD": Decimal("236")}
    assert [value.invoices for value in result.values] == [1, 2]
    assert totals(metrics(currencies=("USD",))) == {"USD": Decimal("236")}
    assert metrics(currencies=("EUR",)).invoices == 0


def test_missing_amounts_are_not_zero():
    process(grand_total=None)
    process(invoice_number="B-777", currency=None)
    result = metrics()
    assert (result.invoices, result.values, result.without_value) == (2, [], 2)
    assert metrics(currencies=(None,)).invoices == 1


def test_totals_are_exact():
    for number, total in (("A-1", "0.10"), ("B-777", "0.20"), ("C-5555", "99999999999999999.99")):
        process(invoice_number=number, grand_total=total)
    [value] = metrics().values
    assert value.total == Decimal("100000000000000000.29")
    assert sum(value.by_decision.values()) == value.total
    assert analytics.format_money(value.total) == "100,000,000,000,000,000.29"
    assert analytics.format_money(Decimal("-1E+1")) == "-10.00"


# --- Filters -----------------------------------------------------------------------


def test_date_filter_uses_whole_local_days():
    moments = {"A-1": (DAY, time.min), "B-777": (DAY, time.max),
               "C-5555": (DAY + timedelta(days=1), time.min)}
    for number, moment in moments.items():
        move(process(invoice_number=number).run_id, *moment)

    def numbers(**conditions):
        return {run["invoice_number"] for run in select(**conditions)}

    assert numbers(start=DAY, end=DAY) == {"A-1", "B-777"}
    assert numbers(start=DAY + timedelta(days=1)) == {"C-5555"}
    assert numbers(end=DAY - timedelta(days=1)) == set()
    assert numbers() == set(moments)


def test_decision_and_vendor_filters():
    process(invoice_number="A-1")
    process(invoice_number="B-777", vendor_name="NORTHWIND demo supplies Private Limited")
    usd("U-1", ACME)
    fail()
    assert len(select(decisions=(APPROVED,))) == 3
    assert [run["processing_status"] for run in select(decisions=("FAILED",))] == ["FAILED"]
    assert len(select(decisions=(APPROVED, "FAILED"))) == 4

    vendors = analytics.vendor_options(select())
    # Two spellings are one vendor, and the failed run has none.
    assert list(vendors.values()) == [
        "Acme Traders", "NORTHWIND demo supplies Private Limited", "Not known"]
    acme, northwind, unknown = vendors
    assert unknown is None
    assert metrics(vendors=(northwind,)).invoices == 2
    assert totals(metrics(vendors=(acme,))) == {"USD": Decimal("118")}
    assert metrics(vendors=(acme,), currencies=("INR",)).runs == 0
    assert metrics(vendors=(None,)).failed_runs == 1


# --- Discrepancies and trends ---------------------------------------------------------


def test_discrepancies_are_counted_once_per_run():
    # Two lines with a wrong price are one run with a price mismatch.
    process(invoice_number="A-1", items=[
        ("LAP-14", "Laptop 14 inch", "5", "53000"), ("MON-24", "Monitor 24 inch", "10", "12000")])
    process(invoice_number="B-777", vendor_gstin="29PQRSX5678K1Z3", vendor_name="Other Ltd")
    process(invoice_number="C-5555", items=[("LAP-14", "Laptop 14 inch", "6", "53000")])
    counts = dict(count_findings(select()))
    assert counts["Price mismatch"] == 2
    assert counts["Quantity mismatch"] == counts["GSTIN mismatch"] == 1
    assert counts["Vendor name mismatch"] == 1
    amounts = [count for _, count in count_findings(select())]
    assert amounts == sorted(amounts, reverse=True)


def test_other_findings():
    def findings():
        return select()[0]["findings"]

    process(items=[LAPTOP, MONITOR])  # A partial invoice is normal.
    assert findings() == []
    process(items=[LAPTOP, MONITOR])
    assert findings() == ["Duplicate invoice"]
    process(invoice_number="B-777", grand_total=None)
    assert "Missing information" in findings()
    process(invoice_number="B-777")
    assert findings() == ["Resubmitted invoice"]
    record_unreadable(db.new_run_id(), ["Invoice: it is a scan."], FILES)
    assert "Document not read completely" in findings()
    fail()
    assert findings() == []


def test_every_run_that_is_not_approved_has_a_finding():
    for number, changes in enumerate([
        {"invoice_date": "2020-01-01"}, {"vendor_gstin": None}, {"currency": "USD"},
        {"grand_total": "-5"}, {"items": [LAPTOP, LAPTOP, KEYBOARD]}, {"tax_amount": "1"},
    ]):
        process(invoice_number=f"{'ABCDEF'[number]}-{number}{number}7", **changes)
    for run in select():
        assert run["findings"] or run["final_decision"] == APPROVED, run


def test_trend_includes_days_and_months_without_runs():
    for number, day in (("A-1", DAY), ("B-777", DAY), ("C-5555", DAY + timedelta(days=30))):
        move(process(invoice_number=number).run_id, day)
    runs = select()
    daily = count_by_period(runs, "Daily", start=DAY, end=DAY + timedelta(days=30))
    assert len(daily) == 31
    assert daily[0] == (DAY, 2) and daily[1] == (DAY + timedelta(days=1), 0) and daily[-1][1] == 1
    monthly = count_by_period(runs, "Monthly", start=DAY)
    assert monthly == [(date(2026, 6, 1), 2), (date(2026, 7, 1), 1)]
    # A short history is extended backwards with days on which nothing was processed.
    assert len(count_by_period(select(end=DAY), "Daily")) == 14
    assert sum(count for _, count in count_by_period(runs, "Monthly")) == 3


# --- CSV reports ------------------------------------------------------------------------


def test_report_matches_the_database():
    saved = process(purchase_order_number="PO-99", vendor_name='Müller, "Söhne" ₹')
    [row] = report()
    assert tuple(row) == REPORT_COLUMNS
    expected = {
        "Processing Run ID": saved.run_id, "Invoice Number": "INV-1",
        "Vendor Name": 'Müller, "Söhne" ₹', "Vendor GSTIN": "33ABCDE1234F1Z5",
        "PO Number": "PO-99", "Invoice Date": "2026-06-18", "Currency": "INR",
        "Final Decision": REJECTED, "Risk Level": "HIGH",
        "Reconciliation Status": "DISCREPANCIES_FOUND", "Duplicate Status": "NO_DUPLICATE",
        "Processing Status": "COMPLETED", "Current Result": "Yes",
        "Discrepancy Summary": "PO number mismatch; Vendor name mismatch",
    }
    assert expected.items() <= row.items()
    assert [Decimal(row[name]) for name in ("Subtotal", "Tax Amount", "Grand Total")] == [
        393000, 70740, 463740]
    [stored] = read(db.get_processing_history)
    assert datetime.fromisoformat(row["Processing Timestamp"]) == datetime.fromisoformat(
        stored["processing_timestamp"]).replace(microsecond=0)


def test_report_follows_the_filters():
    first = process()
    duplicate = process()
    other = usd("U-1", ACME)
    move(first.run_id, DAY)

    def ids(**conditions):
        return {row["Processing Run ID"] for row in report(**conditions)}

    assert ids() == {first.run_id, duplicate.run_id, other.run_id}
    assert ids(end=DAY) == {first.run_id}
    assert ids(decisions=(REJECTED,)) == {duplicate.run_id}
    assert ids(currencies=("USD",)) == ids(vendors=("acme traders",)) == {other.run_id}
    assert ids(currencies=("EUR",)) == set()
    # Adding up the current rows gives the same total as the dashboard.
    current = [row for row in report(currencies=("INR",)) if row["Current Result"] == "Yes"]
    assert sum(Decimal(row["Grand Total"]) for row in current) == totals(metrics())["INR"]


def test_missing_values_are_empty_and_amounts_exact():
    process(subtotal="0.10", tax_amount=None, grand_total=Decimal("1E+1"))
    process(invoice_number="B-777", grand_total="-99999999999999999.99", subtotal="0")
    fail()
    failed, negative, first = report()
    assert (first["Subtotal"], first["Tax Amount"], first["Grand Total"]) == ("0.10", "", "10")
    assert (negative["Subtotal"], negative["Grand Total"]) == ("0", "-99999999999999999.99")
    assert failed["Discrepancy Summary"] == "Not evaluated"
    assert {failed[name] for name in ("Grand Total", "Final Decision", "Vendor Name")} == {""}


@pytest.mark.parametrize("text", [
    "=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1", "\n=1", "  =1", "＝1"])
def test_formulas_are_neutralised(text):
    assert safe_text(text) == f"'{text}"


def test_ordinary_text_is_unchanged_and_documents_cannot_inject_formulas():
    assert [safe_text(text) for text in ("", "INV-1", "A=B", "'x")] == ["", "INV-1", "A=B", "'x"]
    evil = '=HYPERLINK("http://x","y")'
    process(vendor_name=evil, invoice_number="+1-1", purchase_order_number="@PO",
            items=[("-9", evil, "1", "2")])
    [row] = report()
    assert (row["Vendor Name"], row["Invoice Number"], row["PO Number"]) == (
        f"'{evil}", "'+1-1", "'@PO")
    runs = select()
    lines = read(db.get_line_item_results, [run["run_id"] for run in runs])
    for line in parse(to_csv(build_line_item_report(runs, lines), LINE_ITEM_COLUMNS)):
        assert not any(value.startswith(("=", "+", "-", "@")) for value in line.values())


def test_line_item_report():
    run = process(items=[("LAP-14", "Laptop 14 inch", "6", "52000.00"),
                         ("CAB-9", "Cable", "4", "10.50")])
    process(invoice_number="B-777")
    runs = select(decisions=(REJECTED,))
    lines = read(db.get_line_item_results, [entry["run_id"] for entry in runs])
    assert set(lines) == {run.run_id}
    rows = {row["Item"]: row for row in parse(to_csv(
        build_line_item_report(runs, lines), LINE_ITEM_COLUMNS))}
    laptop, cable, monitor = (
        rows[name] for name in ("Laptop 14 inch", "Cable", "Monitor 24 inch"))
    assert (laptop["Quantity (Invoice)"], laptop["Quantity (PO)"], laptop["Quantity (Result)"]) == (
        "6", "5", "MISMATCH")
    assert (laptop["Unit Price (Invoice)"], laptop["Unit Price (Result)"]) == ("52000.00", "MATCH")
    assert (cable["Line Match"], cable["Unit Price (Invoice)"], cable["Unit Price (PO)"]) == (
        "NOT_ON_PO", "10.50", "")
    assert (monitor["Line Match"], monitor["Quantity (Invoice)"], monitor["Quantity (PO)"]) == (
        "NOT_INVOICED", "", "10")


# --- Charts and pages ----------------------------------------------------------------------


def test_charts_show_the_calculated_values():
    process()
    usd("U-1")
    process(invoice_number="B-777", purchase_order_number="PO-99")
    result, runs = metrics(), select()
    [pie] = decision_chart(result.decisions).data
    assert dict(zip(pie.labels, pie.values)) == {"Approved": 2, "Rejected": 1}
    assert sum(trend_chart(count_by_period(runs, "Daily"), monthly=False).data[0].y) == 3
    assert list(count_chart(count_findings(runs), "Runs").data[0].x) == [1]
    figure = value_chart(result.values)
    assert len({bar.xaxis for bar in figure.data}) == 2  # A separate scale per currency.
    assert {(bar.y[0], bar.name): bar.x[0] for bar in figure.data} == {
        ("INR", "Approved"): 463740, ("INR", "Rejected"): 463740, ("USD", "Approved"): 118}


def open_page(name):
    page = AppTest.from_string(f"import app; app.{name}()", default_timeout=30).run()
    assert not page.exception
    return page


def cards(page):
    return [metric.value for metric in page.metric]


def test_pages_with_an_empty_database():
    page = open_page("overview_page")
    assert cards(page) == ["0", "0", "0", "0", "–", "–"]
    assert not page.multiselect
    assert "No reports available" in " ".join(entry.value for entry in open_page("reports_page").markdown)


def test_dashboard_and_report_filters_update_the_page():
    process()
    process()
    usd("U-1", ACME)
    page = open_page("overview_page")
    assert cards(page) == ["2", "2", "0", "0", "100.0%", "INR 463,740.00", "USD 118.00"]
    page.multiselect(key="dashboard_currencies").select("USD").run()
    assert not page.exception
    assert cards(page) == ["1", "1", "0", "0", "100.0%", "USD 118.00"]

    reports = open_page("reports_page")
    assert len(reports.dataframe[0].value) == 3
    reports.multiselect(key="reports_decisions").select(REJECTED).run()
    assert not reports.exception
    assert list(reports.dataframe[0].value["Final Decision"]) == [REJECTED]
