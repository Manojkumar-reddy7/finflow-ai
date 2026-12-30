"""Reads uploaded files in a separate process with a time limit.

A PDF or workbook of a few kilobytes can be built so that opening it takes hours or
crashes the library that reads it. In a separate process, that cannot stop the app:
the process is ended, and the user gets a clear message.
"""

import os
import subprocess
import sys
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from modules.file_validation import find_file_problem, get_extension
from modules.pdf_parser import parse_pdf
from modules.po_parser import PO_EXTENSIONS, parse_purchase_order
from modules.schemas import ParsedDocument
from modules.settings import SECRET_NAMES

PROJECT_FOLDER = Path(__file__).resolve().parent.parent
TIME_LIMIT_SECONDS = 30

# kind of document -> (function that reads it, allowed extensions)
PARSERS = {"invoice": (parse_pdf, ["pdf"]), "purchase_order": (parse_purchase_order, PO_EXTENSIONS)}
RESULT = TypeAdapter(ParsedDocument)


def read_document(kind: str, file_name: str, data: bytes) -> ParsedDocument:
    """Read an "invoice" or "purchase_order". Problems are reported in the result."""

    def failed(message: str) -> ParsedDocument:
        return ParsedDocument(source_document=file_name, status="failed", error=message)

    problem = find_file_problem(file_name, data, PARSERS[kind][1])
    if problem:
        return failed(problem)

    # The process does not need the secrets or the file name, so it does not get them.
    environment = {name: value for name, value in os.environ.items() if name not in SECRET_NAMES}
    try:
        process = subprocess.run(
            [sys.executable, "-m", "modules.document_reader", kind, get_extension(file_name)],
            input=data, capture_output=True, timeout=TIME_LIMIT_SECONDS, cwd=PROJECT_FOLDER,
            env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return failed("The file is too complex to read safely.")
    except OSError:
        return failed("The file could not be read. Please try again.")
    try:
        parsed = RESULT.validate_json(process.stdout)
    except ValidationError:  # The process crashed, so there is no usable answer.
        return failed("The file is damaged or cannot be read.")
    parsed.source_document = file_name
    return parsed


def _main(kind: str, extension: str) -> None:
    """Runs in the separate process: file on standard input, result on standard output."""
    parsed = PARSERS[kind][0](f"document.{extension}", sys.stdin.buffer.read())
    sys.stdout.buffer.write(RESULT.dump_json(parsed))


if __name__ == "__main__":
    _main(*sys.argv[1:])
