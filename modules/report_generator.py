"""Builds the CSV reports from saved runs.

A value that is not known is an empty cell, never 0. Amounts are written exactly as
they were saved, without thousands separators.
"""

import csv
import io
from decimal import Decimal

from modules.analytics import local_time

REPORT_COLUMNS = (
    "Processing Run ID", "Invoice Number", "Vendor Name", "Vendor GSTIN", "PO Number",
    "Invoice Date", "Currency", "Subtotal", "Tax Amount", "Grand Total", "Final Decision",
    "Risk Level", "Reconciliation Status", "Duplicate Status", "Processing Status",
    "Processing Timestamp", "Discrepancy Summary", "Current Result",
)

# field name -> column name. Each becomes three columns: invoice, PO and result.
LINE_FIELDS = {
    "quantity": "Quantity", "unit": "Unit", "unit_price": "Unit Price", "tax_rate": "Tax Rate %",
    "tax_amount": "Tax Amount", "line_total": "Line Total",
}
LINE_ITEM_COLUMNS = (
    "Processing Run ID", "Invoice Number", "Vendor Name", "PO Number", "Currency", "Final Decision",
    "Item", "Item Code", "Line Match",
    *(f"{label} ({part})" for label in LINE_FIELDS.values() for part in ("Invoice", "PO", "Result")),
    "Match Explanation",
)

NUMBER_COLUMNS = {"Subtotal", "Tax Amount", "Grand Total"} | {
    f"{label} ({part})"
    for name, label in LINE_FIELDS.items() if name != "unit" for part in ("Invoice", "PO")
}


def build_report(runs: list[dict]) -> list[dict[str, str]]:
    """Return one row per processing run. Expects runs from analytics.load_runs()."""
    return [
        dict(zip(REPORT_COLUMNS, (
            run["run_id"], run["invoice_number"] or "", run["vendor_name"] or "",
            run["vendor_gstin"] or "", run["po_number"] or "", run["invoice_date"] or "",
            run["currency"] or "", _number(run["subtotal"]), _number(run["tax_amount"]),
            _number(run["grand_total"]), run["final_decision"] or "", run["risk_level"] or "",
            run["reconciliation_status"] or "", run["duplicate_status"] or "",
            run["processing_status"],
            local_time(run["processing_timestamp"]).isoformat(sep=" ", timespec="seconds"),
            _summary(run), "Yes" if run["is_current"] else "No",
        ), strict=True))
        for run in runs
    ]


def _summary(run: dict) -> str:
    if run["processing_status"] == "FAILED":
        return "Not evaluated"  # An empty cell could look like "no problems".
    return "; ".join(run["findings"]) or "None"


def build_line_item_report(
    runs: list[dict], results: dict[str, dict[str, list]]
) -> list[dict[str, str]]:
    """Return one row per compared line. `results` is from get_line_item_results()."""
    rows = []
    for run in runs:
        result = results.get(run["run_id"], {})
        for line in result.get("comparisons", []):
            match = line["match"]
            billed = _only_line(result["invoice_lines"], match["invoice_indexes"])
            ordered = _only_line(result["po_lines"], match["po_indexes"])
            statuses = {item["field_name"]: item["status"] for item in line["field_comparisons"]}
            row = {
                "Processing Run ID": run["run_id"],
                "Invoice Number": run["invoice_number"] or "",
                "Vendor Name": run["vendor_name"] or "",
                "PO Number": run["po_number"] or "",
                "Currency": run["currency"] or "",
                "Final Decision": run["final_decision"] or "",
                "Item": line["description"],
                "Item Code": billed.get("item_code") or ordered.get("item_code") or "",
                "Line Match": match["status"],
                "Match Explanation": match["explanation"],
            }
            for name, label in LINE_FIELDS.items():
                convert = (lambda value: value or "") if name == "unit" else _number
                row[f"{label} (Invoice)"] = convert(billed.get(name))
                row[f"{label} (PO)"] = convert(ordered.get(name))
                row[f"{label} (Result)"] = statuses.get(name, "")
            rows.append({column: row[column] for column in LINE_ITEM_COLUMNS})
    return rows


def _only_line(lines: list[dict], indexes: list[int]) -> dict:
    """An uncertain match can involve several lines. Then no single value would be right."""
    return lines[indexes[0]] if len(indexes) == 1 else {}


def _number(saved: str | None) -> str:
    """Return exact decimal text. Converting it proves that it really is a number."""
    return "" if saved is None else f"{Decimal(saved):f}"


def safe_text(value: str) -> str:
    """Stop a spreadsheet program from running text as a formula.

    Text from an invoice could be written as "=HYPERLINK(...)". An apostrophe in front
    makes Excel, LibreOffice and Google Sheets treat it as ordinary text.
    """
    risky = ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")
    return f"'{value}" if value.startswith(risky) or value.lstrip().startswith(risky) else value


def to_csv(rows: list[dict[str, str]], columns: tuple[str, ...]) -> bytes:
    """Return the CSV file. The marker that utf-8-sig adds makes Excel show ₹ and ü correctly."""
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(columns)
    for row in rows:
        # Numbers keep a leading minus. They were checked by _number().
        writer.writerow(
            row[column] if column in NUMBER_COLUMNS else safe_text(row[column]) for column in columns
        )
    return text.getvalue().encode("utf-8-sig")
