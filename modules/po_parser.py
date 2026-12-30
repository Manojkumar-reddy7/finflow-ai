"""Read purchase orders from PDF or Excel files.

Excel line items are taken straight from the cells, which is exact. Only the rest
of the sheet (vendor, PO number, totals) is left as text for the AI to interpret.
"""

import io
import re
from datetime import datetime
from decimal import Decimal

import pandas as pd

from modules.file_validation import find_file_problem, get_extension
from modules.pdf_parser import parse_pdf
from modules.schemas import LineItem, ParsedDocument, parse_number

PO_EXTENSIONS = ["pdf", "xlsx", "xls"]
EXCEL_ENGINES = {"xlsx": "openpyxl", "xls": "calamine"}
MAX_ROWS = 2000
MAX_COLUMNS = 200
MAX_SHEETS = 20

# Headings we recognise for each field, in lower case without punctuation.
COLUMN_NAMES = {
    "description": {
        "description", "item description", "item", "item name", "product", "product name",
        "product description", "particulars", "material", "material description",
        "description of goods", "goods", "service", "details",
    },
    "item_code": {
        "item code", "code", "sku", "part no", "part number", "item no", "item number",
        "product code", "material code",
    },
    "quantity": {"quantity", "qty", "order qty", "ordered qty", "ordered quantity", "qty ordered"},
    "unit": {"unit", "uom", "units", "unit of measure"},
    "unit_price": {"unit price", "price", "rate", "unit rate", "unit cost", "price per unit"},
    "tax_rate": {
        # Not plain "tax" or "gst": those could be a rate or an amount.
        "tax rate", "tax percent", "gst rate", "gst percent", "vat rate", "vat percent",
    },
    "tax_amount": {"tax amount", "gst amount", "tax value", "vat amount"},
    "line_total": {
        "line total", "total", "amount", "total amount", "total price", "line amount", "net amount",
        "value",
    },
}
IGNORED_COLUMNS = {"", "no", "s no", "sr no", "sl no", "sno", "line", "line no"}
EXPECTED_COLUMNS = ["description", "quantity", "unit_price", "line_total"]
NUMBER_FIELDS = ["quantity", "unit_price", "tax_rate", "tax_amount", "line_total"]

# Labels that mark the end of the item table.
TOTAL_LABEL = re.compile(
    r"(sub|grand|net|order|tax)?[\s-]*(total|amount)\b|(c|s|i|ut)?gst\b|tax\b|vat\b|round", re.IGNORECASE
)


def parse_purchase_order(
    file_name: str, data: bytes, mime_type: str | None = None
) -> ParsedDocument:
    """Read a PDF, XLSX or XLS purchase order."""
    problem = find_file_problem(file_name, data, PO_EXTENSIONS, mime_type)
    if problem:
        return ParsedDocument(source_document=file_name, status="failed", error=problem)
    if get_extension(file_name) == "pdf":
        return parse_pdf(file_name, data, mime_type)
    return _parse_excel(file_name, data)


def _parse_excel(file_name: str, data: bytes) -> ParsedDocument:
    def failed(message: str) -> ParsedDocument:
        return ParsedDocument(source_document=file_name, status="failed", error=message)

    extension = get_extension(file_name)
    long_sheets = set()
    try:
        with pd.ExcelFile(io.BytesIO(data), engine=EXCEL_ENGINES[extension]) as workbook:
            if len(workbook.sheet_names) > MAX_SHEETS:
                return failed(f"The workbook has more than {MAX_SHEETS} sheets.")
            # An XLSX sheet can claim a million rows in a tiny file, so reading stops one row
            # after the limit. XLS sheets are always read whole.
            nrows = None
            if extension == "xlsx":
                nrows = MAX_ROWS + 1
                long_sheets = {
                    sheet.title for sheet in workbook.book if (sheet.max_row or 0) > MAX_ROWS
                }
            # header=None because the item table rarely starts on the first row.
            sheets = pd.read_excel(workbook, sheet_name=None, header=None, dtype=object, nrows=nrows)
        sheets = {name: frame.dropna(axis="columns", how="all") for name, frame in sheets.items()}
    except Exception:  # The Excel libraries raise many unrelated types.
        return failed("The workbook is damaged, password-protected or cannot be read.")
    if any(len(frame) > MAX_ROWS for frame in sheets.values()):
        return failed(f"The workbook has a sheet with more than {MAX_ROWS} rows.")
    if any(len(frame.columns) > MAX_COLUMNS for frame in sheets.values()):
        return failed(f"The workbook has a sheet with more than {MAX_COLUMNS} columns.")

    sheets = {name: _to_rows(frame) for name, frame in sheets.items()}
    sheets = {name: rows for name, rows in sheets.items() if any(cell != "" for row in rows for cell in row)}
    if not sheets:
        return failed("The workbook contains no data.")

    # Use the first sheet with an item table, or the first sheet with any data.
    headers = {name: _find_header(rows) for name, rows in sheets.items()}
    sheet_name = next((name for name in sheets if headers[name]), next(iter(sheets)))
    rows = sheets[sheet_name]

    warnings = []
    if len(sheets) > 1:
        warnings.append(f'Only the sheet "{sheet_name}" was read. The workbook has other sheets.')
    if sheet_name in long_sheets:
        warnings.append(f"The sheet continues below row {MAX_ROWS}. That part was not read.")

    if headers[sheet_name] is None:
        warnings.append("No item table was recognised, so the line items were read by AI.")
        return ParsedDocument(file_name, "success", _to_text(rows), None, warnings)

    header_row, columns = headers[sheet_name]
    items, end_row = _read_items(rows, header_row, columns, warnings)
    if not items:
        warnings.append("The item table has no rows that could be read.")
    for name in EXPECTED_COLUMNS:
        if name not in columns:
            warnings.append(f"The item table has no {name.replace('_', ' ')} column.")

    for index, heading in enumerate(rows[header_row]):
        if index not in columns.values() and _normalise_heading(heading) not in IGNORED_COLUMNS:
            warnings.append(f'The column "{heading}" was not recognised and was not read.')

    # The item rows are already read, so they are not sent to the AI.
    other_rows = rows[:header_row] + rows[end_row:]
    return ParsedDocument(file_name, "success", _to_text(other_rows), items, warnings)


def _to_rows(frame: pd.DataFrame) -> list[list[object]]:
    """Convert a sheet to rows of cells, with "" for an empty cell."""
    return [
        ["" if pd.isna(cell) or str(cell).strip() == "" else cell for cell in row]
        for row in frame.itertuples(index=False, name=None)
    ]


def _to_text(rows: list[list[object]]) -> str:
    """Write rows as text, one per line, skipping empty cells."""

    def format_cell(cell: object) -> str:
        if isinstance(cell, datetime):
            return cell.strftime("%Y-%m-%d")
        if isinstance(cell, float):
            return f"{Decimal(str(round(cell, 6))).normalize():f}"
        return " ".join(str(cell).split())

    lines = [" | ".join(format_cell(cell) for cell in row if cell != "") for row in rows]
    return "\n".join(line for line in lines if line)


def _normalise_heading(cell: object) -> str:
    """Turn "Unit Price (INR)" into "unit price" and "GST %" into "gst percent"."""
    text = re.sub(r"\(%\)|%", " percent ", str(cell).lower())
    text = re.sub(r"\(.*?\)|[₹$€£]", " ", text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _find_header(rows: list[list[object]]) -> tuple[int, dict[str, int]] | None:
    """Find the item table's heading row. Returns its index and field -> column index."""
    for row_number, row in enumerate(rows):
        columns: dict[str, int] = {}
        for index, cell in enumerate(row):
            heading = _normalise_heading(cell) if isinstance(cell, str) else ""
            for name, headings in COLUMN_NAMES.items():
                if heading in headings and name not in columns:
                    columns[name] = index
        # Ordinary rows can contain one matching word, so ask for more evidence.
        has_item = "description" in columns or "item_code" in columns
        has_number = any(name in columns for name in NUMBER_FIELDS)
        if len(columns) >= 3 and has_item and has_number:
            return row_number, columns
    return None


def _read_items(
    rows: list[list[object]], header_row: int, columns: dict[str, int], warnings: list[str]
) -> tuple[list[LineItem], int]:
    """Read items below the heading. Returns them and the index of the row after them."""
    items: list[LineItem] = []
    row_number = header_row + 1

    while row_number < len(rows):
        row = rows[row_number]
        if not any(cell != "" for cell in row):
            if items:
                break
            row_number += 1
            continue
        if _is_total_row(row, columns):
            break
        items.append(_read_item(row, columns, len(items) + 1, warnings))
        row_number += 1

    # A gap in the table must not make later items disappear unnoticed.
    if any(_looks_like_item(row, columns) for row in rows[row_number:]):
        warnings.append("Some rows below the item table look like items but were not read.")
    return items, row_number


def _cell(row: list[object], columns: dict[str, int], name: str) -> object:
    return row[columns[name]] if name in columns else ""


def _is_total_row(row: list[object], columns: dict[str, int]) -> bool:
    label = str(next(cell for cell in row if cell != "")).strip()
    if label.lower().rstrip(":") in {"total", "grand total", "subtotal", "sub total", "sub-total"}:
        return True
    # "Tax consulting" with a quantity and price is an item; "Tax 18%" is not.
    priced = _cell(row, columns, "quantity") != "" and _cell(row, columns, "unit_price") != ""
    return bool(TOTAL_LABEL.match(label)) and not priced


def _looks_like_item(row: list[object], columns: dict[str, int]) -> bool:
    if not any(cell != "" for cell in row) or _is_total_row(row, columns):
        return False
    numbers = 0
    for name in ("quantity", "unit_price", "line_total"):
        try:
            numbers += parse_number(_cell(row, columns, name)) is not None
        except ValueError:
            pass
    return numbers >= 2


def _read_item(
    row: list[object], columns: dict[str, int], item_number: int, warnings: list[str]
) -> LineItem:
    values: dict[str, object] = {}
    for name in columns:
        cell = _cell(row, columns, name)
        if name not in NUMBER_FIELDS:
            # Excel often stores a code such as 1001 as the number 1001.0.
            values[name] = _to_text([[cell]])
            continue
        try:
            values[name] = parse_number(cell)
        except ValueError:
            warnings.append(f"Line {item_number}: the {name.replace('_', ' ')} is not a number.")

    # Excel stores a cell showing 18% as 0.18.
    tax_rate = values.get("tax_rate")
    is_number_cell = not isinstance(_cell(row, columns, "tax_rate"), str)
    if is_number_cell and isinstance(tax_rate, Decimal) and 0 < tax_rate < 1:
        values["tax_rate"] = (tax_rate * 100).normalize()
        warnings.append(
            f"Line {item_number}: tax rate {tax_rate} was read as {values['tax_rate']:f}%."
        )
    return LineItem(**values)
