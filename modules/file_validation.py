"""Safety checks on uploaded files, made before anything opens them."""

import io
import zipfile

MAX_FILE_SIZE_MB = 10  # Keep in step with maxUploadSize in .streamlit/config.toml.
MAX_UNZIPPED_SIZE_MB = 100

# The first bytes of a file reveal its real type, whatever its extension says.
FILE_SIGNATURES = {
    "pdf": b"%PDF-",
    "xlsx": b"PK\x03\x04",
    "xls": b"\xd0\xcf\x11\xe0",
}

# Browsers send these when they do not know a file's type.
GENERIC_MIME_TYPES = {"", "application/octet-stream"}
MIME_TYPES = {
    "pdf": {"application/pdf", "application/x-pdf"},
    "xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel",
        "application/zip",
        "application/x-zip-compressed",
    },
    "xls": {"application/vnd.ms-excel", "application/msexcel", "application/x-msexcel"},
}


def get_extension(file_name: str) -> str:
    """Return the lower-case extension without its dot, or "" if there is none."""
    return file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""


def find_file_problem(
    file_name: str, data: bytes, allowed_extensions: list[str], mime_type: str | None = None
) -> str | None:
    """Return a message describing what is wrong with a file, or None if it is fine."""
    extension = get_extension(file_name)
    if extension not in allowed_extensions or extension not in FILE_SIGNATURES:
        allowed = ", ".join(name.upper() for name in allowed_extensions)
        return f"This file type is not supported. Use: {allowed}."
    if not data:
        return "The file is empty."
    if len(data) > MAX_FILE_SIZE_MB * 1024 * 1024:
        return f"The file is larger than {MAX_FILE_SIZE_MB} MB."

    mime_type = (mime_type or "").lower()
    if mime_type not in GENERIC_MIME_TYPES | MIME_TYPES[extension]:
        return f"The file's type does not match its {extension.upper()} extension."
    if not data.startswith(FILE_SIGNATURES[extension]):
        return f"This does not look like a valid {extension.upper()} file."
    if extension == "xlsx":
        return _find_xlsx_problem(data)
    return None


def _find_xlsx_problem(data: bytes) -> str | None:
    """An XLSX is a ZIP archive: check it is a workbook and not a "zip bomb"."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile:
        return "This does not look like a valid XLSX file."

    if not any(entry.filename.startswith("xl/") for entry in entries):
        return "This does not look like a valid XLSX file."
    if sum(entry.file_size for entry in entries) > MAX_UNZIPPED_SIZE_MB * 1024 * 1024:
        return "The workbook is too large to open safely."
    return None
