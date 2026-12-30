"""Tests for document parsing and extraction. Gemini is replaced by a stand-in.

Run from the project folder:  python -m pytest
"""

import io
import json
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pymupdf
from openpyxl import Workbook

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from google.genai import errors  # noqa: E402

from modules import ai_extractor  # noqa: E402
from modules.ai_extractor import (  # noqa: E402
    ExtractionError,
    extract_with_gemini,
    validate_extraction,
)
from modules.pdf_parser import parse_pdf  # noqa: E402
from modules.po_parser import parse_purchase_order  # noqa: E402
from modules.schemas import Invoice, ParsedDocument, PurchaseOrder, parse_number  # noqa: E402

INVOICE_PDF = (PROJECT / "sample_data/invoices/sample_invoice.pdf").read_bytes()
PO_FOLDER = PROJECT / "sample_data/purchase_orders"


def line(code, description, quantity, price, tax, total):
    return {
        "description": description, "item_code": code, "quantity": quantity, "unit": "Nos",
        "unit_price": price, "tax_rate": 18, "tax_amount": tax, "line_total": total,
    }


def invoice_answer(**changes) -> dict:
    """The answer a perfect model would give for the sample invoice."""
    answer = {
        "vendor_name": "Northwind Demo Supplies Pvt Ltd",
        "vendor_address": "12 Sample Street, Chennai 600001",
        "vendor_gstin": "33ABCDE1234F1Z5",
        "invoice_number": "INV-2026-0147",
        "invoice_date": "18 Jun 2026",
        "purchase_order_number": "PO-2026-0088",
        "currency": "INR",
        "line_items": [
            line("LAP-14", "Laptop 14 inch", 5, 52000.0, 46800.0, 306800.0),
            line("MON-24", "Monitor 24 inch", 10, 11500.0, 20700.0, 135700.0),
            line("KEY-01", "Wireless keyboard", 15, 1200.0, 3240.0, 21240.0),
        ],
        "subtotal": 393000.0,
        "tax_amount": 70740.0,
        "grand_total": 463740.0,
        "warnings": [],
    }
    return answer | changes


def po_answer() -> dict:
    answer = invoice_answer(po_number="PO-2026-0088", po_date="02 Jun 2026")
    for name in ("invoice_number", "invoice_date", "purchase_order_number"):
        del answer[name]
    return answer


def make_pdf(*page_texts: str) -> bytes:
    with pymupdf.open() as document:
        for text in page_texts:
            document.new_page().insert_text((50, 50), text)
        return document.tobytes()


def make_xlsx(rows: list[list], *other_sheets: list[list]) -> bytes:
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    for sheet_rows in other_sheets:
        sheet = workbook.create_sheet()
        for row in sheet_rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class PdfParserTests(unittest.TestCase):
    def test_valid_invoice(self):
        parsed = parse_pdf("invoice.pdf", INVOICE_PDF, "application/pdf")
        self.assertEqual(parsed.status, "success")
        self.assertIn("INV-2026-0147", parsed.text)

    def test_blank_and_zero_byte_files(self):
        self.assertIn("blank", parse_pdf("a.pdf", make_pdf("")).error)
        self.assertIn("empty", parse_pdf("a.pdf", b"").error)

    def test_wrong_or_damaged_files(self):
        self.assertIn("not supported", parse_pdf("a.txt", INVOICE_PDF).error)
        self.assertIn("valid PDF", parse_pdf("a.pdf", b"hello").error)
        self.assertIn("does not match", parse_pdf("a.pdf", INVOICE_PDF, "image/png").error)
        self.assertEqual(parse_pdf("a.pdf", b"%PDF-1.7 broken").status, "failed")

    def test_password_protected(self):
        with pymupdf.open(stream=INVOICE_PDF) as document:
            data = document.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
        self.assertIn("password", parse_pdf("a.pdf", data).error)

    def scanned_pdf(self, *first_pages: str) -> bytes:
        with pymupdf.open(stream=INVOICE_PDF) as source:
            image = source[0].get_pixmap()
        with pymupdf.open(stream=make_pdf(*first_pages)) if first_pages else pymupdf.open() as document:
            page = document.new_page()
            page.insert_image(page.rect, pixmap=image)
            return document.tobytes()

    def test_scan_is_not_reported_as_success(self):
        parsed = parse_pdf("scan.pdf", self.scanned_pdf())
        self.assertEqual(parsed.status, "needs_ocr")
        self.assertIn("OCR", parsed.error)

    def test_one_scanned_page_is_a_warning(self):
        parsed = parse_pdf("mixed.pdf", self.scanned_pdf("Invoice text that is long enough " * 3))
        self.assertEqual(parsed.status, "success")
        self.assertIn("Page 2", parsed.warnings[0])


class PurchaseOrderParserTests(unittest.TestCase):
    def test_sample_files(self):
        for name in ("sample_po.xlsx", "sample_po.xls"):
            with self.subTest(name):
                parsed = parse_purchase_order(name, (PO_FOLDER / name).read_bytes())
                self.assertEqual((parsed.status, parsed.warnings), ("success", []))
                self.assertEqual(len(parsed.line_items), 3)
                self.assertEqual(parsed.line_items[1].unit_price, Decimal("11500"))
                self.assertIn("463740", parsed.text)
                self.assertNotIn("Laptop", parsed.text)  # Items are not sent to the AI.
        parsed = parse_purchase_order("po.pdf", (PO_FOLDER / "sample_po.pdf").read_bytes())
        self.assertIn("PO-2026-0088", parsed.text)

    def test_missing_columns_and_values(self):
        data = make_xlsx([["Item", "Qty", "Rate"], ["Chair", 0, None], ["Desk", "two", "1,250.50"]])
        parsed = parse_purchase_order("po.xlsx", data)
        chair, desk = parsed.line_items
        self.assertEqual(chair.quantity, Decimal(0))  # Zero is a value...
        self.assertIsNone(chair.unit_price)  # ...and an empty cell is not.
        self.assertIsNone(desk.quantity)
        self.assertEqual(desk.unit_price, Decimal("1250.50"))
        self.assertTrue(any("no line total column" in text for text in parsed.warnings))
        self.assertTrue(any("quantity is not a number" in text for text in parsed.warnings))

    def test_percentages_unknown_columns_and_gaps(self):
        rows = [["Item", "Qty", "Rate", "Tax Rate", "Amount", "Tax"], ["Desk", 1, 100, 0.18, 118, 18],
                [], ["Lamp", 2, 50, 0.18, 118, 18], ["Total", None, None, None, 236]]
        parsed = parse_purchase_order("po.xlsx", make_xlsx(rows, [["Other"]]))
        self.assertEqual(parsed.line_items[0].tax_rate, Decimal(18))
        warnings = " ".join(parsed.warnings)
        for expected in ("18%", '"Tax" was not recognised', "were not read", "Only the sheet"):
            self.assertIn(expected, warnings)

    def test_round_percentages_are_read(self):
        rows = [["Item", "Qty", "Rate", "Tax Rate"], ["Desk", 1, 100, 0.1], ["Lamp", 1, 100, 0.2]]
        items = parse_purchase_order("po.xlsx", make_xlsx(rows)).line_items
        self.assertEqual([item.tax_rate for item in items], [Decimal(10), Decimal(20)])

    def test_items_whose_names_start_like_totals(self):
        rows = [["Item", "Qty", "Rate", "Amount"], ["Tax consulting", 1, 100, 100],
                ["Total station", 1, 50, 50], ["Tax 18%", None, None, 27], ["Total", 2, None, 177]]
        self.assertEqual(len(parse_purchase_order("po.xlsx", make_xlsx(rows)).line_items), 2)

    def test_no_item_table_is_left_to_the_ai(self):
        parsed = parse_purchase_order("po.xlsx", make_xlsx([["PO", "PO-1"], ["Total", 1e20]]))
        self.assertIsNone(parsed.line_items)
        self.assertIn("PO-1", parsed.text)

    def test_empty_unsupported_and_fake_files(self):
        self.assertIn("no data", parse_purchase_order("po.xlsx", make_xlsx([])).error)
        self.assertIn("not supported", parse_purchase_order("po.csv", b"a,b").error)
        self.assertIn("valid XLSX", parse_purchase_order("po.xlsx", b"PK\x03\x04junk").error)
        self.assertIn("damaged", parse_purchase_order("po.xls", b"\xd0\xcf\x11\xe0junk").error)


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.parsed = parse_pdf("invoice.pdf", INVOICE_PDF)

    def extract(self, answer, parsed=None, document_type=Invoice):
        """Run the extraction with `answer` standing in for Gemini's reply."""
        parsed = parsed or self.parsed
        text = answer if isinstance(answer, str) else json.dumps(answer)
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch.object(ai_extractor, "_call_gemini", return_value=text),
        ):
            data = extract_with_gemini(parsed, document_type)
        return validate_extraction(data, parsed, document_type)

    def test_complete_invoice_with_several_items(self):
        result = self.extract(invoice_answer())
        self.assertEqual(result.metadata.warnings, [])
        self.assertEqual(result.metadata.missing_fields, [])
        self.assertEqual(result.metadata.extraction_status, "success")
        self.assertEqual(result.document.invoice_date, "2026-06-18")
        self.assertEqual(len(result.document.line_items), 3)
        self.assertEqual(result.document.grand_total, Decimal("463740"))

    def test_pdf_and_excel_orders_give_the_same_result(self):
        documents = []
        for name in ("sample_po.pdf", "sample_po.xlsx"):
            parsed = parse_purchase_order(name, (PO_FOLDER / name).read_bytes())
            result = self.extract(po_answer(), parsed, PurchaseOrder)
            self.assertEqual(result.metadata.extraction_status, "success", result.metadata)
            documents.append(result.document)
        self.assertEqual(*documents)

    def test_missing_fields_are_none_and_zero_is_kept(self):
        parsed = ParsedDocument("a.pdf", "success", text="Invoice INV-9 Tax 0.00 Total 50.00")
        answer = {name: None for name in invoice_answer()} | {
            "invoice_number": "INV-9", "tax_amount": 0, "grand_total": 50, "line_items": [],
            "warnings": ["No vendor shown"],
        }
        result = self.extract(answer, parsed)
        self.assertIsNone(result.document.vendor_name)
        self.assertEqual(result.document.tax_amount, Decimal(0))
        self.assertIn("vendor_name", result.metadata.missing_fields)
        self.assertIn("line_items", result.metadata.missing_fields)
        self.assertNotIn("tax_amount", result.metadata.missing_fields)
        self.assertEqual(result.metadata.warnings, ["AI note: No vendor shown"])

    def test_invented_values_are_removed(self):
        answer = invoice_answer(grand_total=999999, invoice_number="INV-FAKE", currency="USD")
        result = self.extract(answer)
        for name in ("grand_total", "invoice_number", "currency"):
            self.assertIsNone(getattr(result.document, name))
            self.assertIn(name, result.metadata.missing_fields)
        self.assertEqual(len(result.metadata.warnings), 3)
        # The digit 1 appears only inside GSTINs and item codes, which do not count.
        self.assertIsNone(self.extract(invoice_answer(tax_amount=1)).document.tax_amount)

    def test_inconsistent_amounts_and_ambiguous_dates_are_flagged(self):
        parsed = ParsedDocument("a.pdf", "success", text=self.parsed.text + " 03/04/2026")
        answer = invoice_answer(invoice_date="03/04/2026", subtotal=46800)
        result = self.extract(answer, parsed)
        self.assertEqual(result.document.invoice_date, "03/04/2026")
        warnings = " ".join(result.metadata.warnings)
        self.assertIn("2026-03-04 or 2026-04-03", warnings)
        self.assertIn("does not match the grand total", warnings)

    def test_malformed_answers(self):
        bad_item = invoice_answer(line_items=[{"quantity": "many"}])
        for answer in ("not json", "[]", "{}", bad_item, invoice_answer(subtotal=True)):
            with self.subTest(str(answer)[:20]), self.assertRaises(ExtractionError):
                self.extract(answer)

    def test_missing_api_key(self):
        for file_values in ({}, {"GEMINI_API_KEY": ""}, {"GEMINI_API_KEY": "your_gemini_api_key_here"}):
            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}),
                patch("modules.settings.dotenv_values", return_value=file_values),
                self.assertRaisesRegex(ExtractionError, "No Gemini API key"),
            ):
                extract_with_gemini(self.parsed, Invoice)

    def test_api_failures_have_clear_messages_without_the_key(self):
        cases = {400: "error 400", 403: "rejected", 404: "not available", 429: "rate limit",
                 503: "temporarily", 504: "too long"}
        failures = [
            (errors.APIError(code, {"error": {"message": "secret-key", "status": "X"}}), text)
            for code, text in cases.items()
        ]
        failures += [(TimeoutError("secret-key"), "too long"), (OSError("secret-key"), "Could not reach")]
        settings = ai_extractor.GeminiSettings("secret-key", "some-model")
        self.assertNotIn("secret-key", repr(settings))
        for failure, expected in failures:
            with self.subTest(expected), patch.object(ai_extractor.genai, "Client", side_effect=failure):
                with self.assertRaisesRegex(ExtractionError, expected) as caught:
                    ai_extractor._call_gemini("prompt", {}, settings)
                self.assertNotIn("secret-key", str(caught.exception))


class NumberTests(unittest.TestCase):
    def test_numbers_in_text(self):
        text = "KEY-01 5Nos Rs.500 INR750 ₹1,23,456.50 18% Total:90 1.234,56 INV-2026-0147"
        numbers = ai_extractor._numbers_in(text)
        for expected in ("5", "500", "750", "123456.50", "18", "90", "1234.56"):
            self.assertIn(Decimal(expected), numbers)
        for code in ("1", "2026", "147"):
            self.assertNotIn(Decimal(code), numbers)

    def test_parse_number(self):
        cases = {"1,23,456.50": "123456.50", "Rs. 1,200": "1200", "₹ 99": "99", "18%": "18",
                 "(500)": "-500", "-5": "-5", "0": "0", "0.00": "0", ".5": "0.5", "INR 7": "7"}
        for text, expected in cases.items():
            self.assertEqual(parse_number(text), Decimal(expected), text)
        for empty in (None, "", "N/A", "-"):
            self.assertIsNone(parse_number(empty))
        for bad in ("two", "1.2.3", "1,2", "5 or 6", True):
            with self.assertRaises(ValueError):
                parse_number(bad)


if __name__ == "__main__":
    unittest.main()
