"""Read the text of a PDF with PyMuPDF. Scanned pages are reported, not guessed at."""

import pymupdf

from modules.file_validation import find_file_problem
from modules.schemas import ParsedDocument

MAX_PAGES = 30
# A real invoice has far more letters and digits than this. Fewer means a scan.
MIN_DOCUMENT_CHARACTERS = 40
MIN_PAGE_CHARACTERS = 15

# Show problems through ParsedDocument instead of printing them in the terminal.
pymupdf.TOOLS.mupdf_display_errors(False)


def parse_pdf(file_name: str, data: bytes, mime_type: str | None = None) -> ParsedDocument:
    """Extract the text of a PDF and report clearly when that is not possible."""

    def failed(message: str, status: str = "failed") -> ParsedDocument:
        return ParsedDocument(source_document=file_name, status=status, error=message)

    problem = find_file_problem(file_name, data, ["pdf"], mime_type)
    if problem:
        return failed(problem)

    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.needs_pass:
                return failed("The PDF is password-protected. Upload an unlocked copy.")
            if document.page_count == 0:
                return failed("The PDF has no pages.")
            if document.page_count > MAX_PAGES:
                return failed(f"The PDF has more than {MAX_PAGES} pages.")
            # sort=True reads top to bottom, which keeps table rows together.
            pages = [page.get_text("text", sort=True).strip() for page in document]
            has_images = [bool(page.get_images()) for page in document]
    except Exception:  # PyMuPDF raises several unrelated types for damaged files.
        return failed("The PDF is damaged or cannot be read.")

    characters = [sum(character.isalnum() for character in page) for page in pages]
    if sum(characters) < MIN_DOCUMENT_CHARACTERS:
        if sum(characters) == 0 and not any(has_images):
            return failed("The PDF is blank: it contains no text or images.")
        return failed(
            "The PDF has little or no readable text, so it is probably a scan. Scanned PDFs are "
            "not supported, because OCR is not included. Nothing was extracted. Upload a PDF "
            "with selectable text, or check the document manually.",
            status="needs_ocr",
        )

    warnings = [
        f"Page {number} has little or no readable text and may be a scan. Check it manually."
        for number, (count, image) in enumerate(zip(characters, has_images), start=1)
        if count < MIN_PAGE_CHARACTERS and image
    ]
    return ParsedDocument(
        source_document=file_name,
        status="success",
        text="\n\n".join(page for page in pages if page),
        warnings=warnings,
    )
