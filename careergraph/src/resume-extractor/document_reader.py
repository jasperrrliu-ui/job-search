"""Extract resume text without interpreting experience or skills."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pymupdf
import pytesseract
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from PIL import Image

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 10
MIN_DIRECT_TEXT_CHARS = 40
MIN_DOCUMENT_TEXT_CHARS = 20
MAX_EXTRACTED_CHARS = 120_000
OCR_DPI = 200
OCR_TIMEOUT_SECONDS = 20


class DocumentReadError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class TextPage:
    page_number: int
    text: str
    method: str  # pdf_text, ocr, or docx_text


def read_resume(filename: str, content: bytes) -> list[TextPage]:
    """Read a PDF or DOCX; OCR only PDF pages with little extractable text."""
    if not content:
        raise DocumentReadError("empty_file", "The uploaded file is empty", 400)
    if len(content) > MAX_FILE_BYTES:
        raise DocumentReadError("file_too_large", "Resume exceeds 10 MB", 413)

    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        if not content.startswith(b"%PDF-"):
            raise DocumentReadError("invalid_pdf", "File is not a valid PDF", 400)
        pages = _read_pdf(content)
    elif suffix == ".docx":
        if not content.startswith(b"PK"):
            raise DocumentReadError("invalid_docx", "File is not a valid DOCX", 400)
        pages = _read_docx(content)
    else:
        raise DocumentReadError("unsupported_type", "Upload a PDF or DOCX file", 415)

    combined = "\n".join(page.text for page in pages)
    if len(combined) > MAX_EXTRACTED_CHARS:
        raise DocumentReadError("too_much_text", "Resume text exceeds the supported limit", 413)
    if sum(ch.isalnum() for ch in combined) < MIN_DOCUMENT_TEXT_CHARS:
        raise DocumentReadError(
            "unreadable_resume",
            "We could not read enough text. Upload a clearer PDF or DOCX file",
        )
    return pages


def _read_pdf(content: bytes) -> list[TextPage]:
    try:
        document = pymupdf.open(stream=content, filetype="pdf")
    except Exception as exc:
        raise DocumentReadError("invalid_pdf", "Could not open PDF", 400) from exc

    with document:
        if document.needs_pass:
            raise DocumentReadError("password_protected", "Remove the PDF password and upload again")
        if document.page_count > MAX_PDF_PAGES:
            raise DocumentReadError("too_many_pages", "PDF exceeds 10 pages", 413)

        pages: list[TextPage] = []
        for number, page in enumerate(document, start=1):
            direct_text = page.get_text("text", sort=True).strip()
            if sum(ch.isalnum() for ch in direct_text) >= MIN_DIRECT_TEXT_CHARS:
                pages.append(TextPage(number, direct_text, "pdf_text"))
                continue

            try:
                pixmap = page.get_pixmap(
                    dpi=OCR_DPI, colorspace=pymupdf.csRGB, alpha=False
                )
                image = Image.frombytes(
                    "RGB", (pixmap.width, pixmap.height), pixmap.samples
                )
                ocr_text = pytesseract.image_to_string(
                    image, lang="eng", timeout=OCR_TIMEOUT_SECONDS
                ).strip()
            except (pytesseract.TesseractNotFoundError, RuntimeError) as exc:
                raise DocumentReadError(
                    "ocr_unavailable", "OCR could not read the PDF page", 503
                ) from exc
            pages.append(TextPage(number, ocr_text, "ocr"))
        return pages


def _read_docx(content: bytes) -> list[TextPage]:
    try:
        document = Document(BytesIO(content))
    except Exception as exc:
        raise DocumentReadError("invalid_docx", "Could not open DOCX", 400) from exc

    lines: list[str] = []
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            if block.text.strip():
                lines.append(block.text.strip())
        elif isinstance(block, Table):
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                line = " | ".join(cell for cell in cells if cell)
                if line:
                    lines.append(line)
    return [TextPage(1, "\n".join(lines), "docx_text")]
