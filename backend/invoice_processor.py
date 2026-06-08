"""
Invoice/receipt PDF processor.

Watches invoices/ for new PDFs, extracts structured data via Claude,
writes an Excel file alongside the PDF, then moves the PDF to invoices/processed/.

Usage:
    ANTHROPIC_API_KEY=... python backend/invoice_processor.py
"""

import sys
import time
import shutil
import logging
from pathlib import Path
from typing import Optional, List

import pdfplumber
import anthropic
from pydantic import BaseModel
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

INVOICES_DIR = Path(__file__).parent.parent / "invoices"
PROCESSED_DIR = INVOICES_DIR / "processed"

client = anthropic.Anthropic()

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(bold=True, color="FFFFFF")


# ---------------------------------------------------------------------------
# Pydantic models for structured extraction
# ---------------------------------------------------------------------------

class LineItem(BaseModel):
    description: str
    quantity: float
    unit_rate: Optional[float] = None
    line_total: Optional[float] = None


class InvoiceData(BaseModel):
    vendor_name: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    due_date: Optional[str] = None
    billing_address: Optional[str] = None
    line_items: List[LineItem] = []
    subtotal: Optional[float] = None
    tax: Optional[float] = None
    total: Optional[float] = None
    currency: Optional[str] = None
    notes: Optional[str] = None


# ---------------------------------------------------------------------------
# PDF text extraction
# ---------------------------------------------------------------------------

def extract_text_from_pdf(pdf_path: Path) -> str:
    with pdfplumber.open(pdf_path) as pdf:
        pages = [page.extract_text() or "" for page in pdf.pages]
    return "\n".join(pages).strip()


# ---------------------------------------------------------------------------
# Claude structured extraction
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are an expert at extracting structured data from invoices and receipts. "
    "Extract every field you can find. For single-item purchases with no explicit "
    "quantity, use quantity=1. Return null for fields you cannot find."
)

USER_PROMPT_TEMPLATE = (
    "Extract the invoice/receipt data from the following document text:\n\n{text}"
)


def extract_invoice_data(text: str) -> InvoiceData:
    response = client.messages.parse(
        model="claude-opus-4-8",
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": USER_PROMPT_TEMPLATE.format(text=text),
            }
        ],
        output_format=InvoiceData,
    )
    return response.parsed_output


# ---------------------------------------------------------------------------
# Excel creation
# ---------------------------------------------------------------------------

def _apply_header(cell, value: str) -> None:
    cell.value = value
    cell.font = HEADER_FONT
    cell.fill = HEADER_FILL
    cell.alignment = Alignment(horizontal="left")


def _set_col_width(ws, col: int, value: str, max_width: int = 50) -> None:
    letter = get_column_letter(col)
    current = ws.column_dimensions[letter].width or 0
    needed = min(len(str(value)) + 2, max_width)
    if needed > current:
        ws.column_dimensions[letter].width = needed


def create_excel_file(data: InvoiceData, output_path: Path, source_filename: str) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Invoice"

    # Summary section
    summary_rows = [
        ("Source File", source_filename),
        ("Vendor", data.vendor_name),
        ("Invoice #", data.invoice_number),
        ("Date", data.invoice_date),
        ("Due Date", data.due_date),
        ("Billing Address", data.billing_address),
        ("Currency", data.currency),
        ("Subtotal", data.subtotal),
        ("Tax", data.tax),
        ("Total", data.total),
        ("Notes", data.notes),
    ]

    _apply_header(ws["A1"], "Field")
    _apply_header(ws["B1"], "Value")
    _set_col_width(ws, 1, "Billing Address")
    _set_col_width(ws, 2, "Value")

    for row_idx, (field, value) in enumerate(summary_rows, start=2):
        ws.cell(row=row_idx, column=1, value=field)
        ws.cell(row=row_idx, column=2, value=value)
        _set_col_width(ws, 1, field)
        _set_col_width(ws, 2, str(value) if value is not None else "")

    # Blank separator row
    separator_row = len(summary_rows) + 3

    # Line items section
    _apply_header(ws.cell(row=separator_row, column=1), "Description")
    _apply_header(ws.cell(row=separator_row, column=2), "Quantity")
    _apply_header(ws.cell(row=separator_row, column=3), "Unit Rate")
    _apply_header(ws.cell(row=separator_row, column=4), "Line Total")
    _set_col_width(ws, 3, "Unit Rate")
    _set_col_width(ws, 4, "Line Total")

    for item_idx, item in enumerate(data.line_items, start=1):
        r = separator_row + item_idx
        ws.cell(row=r, column=1, value=item.description)
        ws.cell(row=r, column=2, value=item.quantity)
        ws.cell(row=r, column=3, value=item.unit_rate)
        ws.cell(row=r, column=4, value=item.line_total)
        _set_col_width(ws, 1, item.description)

    wb.save(output_path)
    log.info("Excel written: %s", output_path)


# ---------------------------------------------------------------------------
# End-to-end processor
# ---------------------------------------------------------------------------

def process_pdf(pdf_path: Path) -> None:
    log.info("Processing: %s", pdf_path.name)
    try:
        text = extract_text_from_pdf(pdf_path)
        if not text:
            log.warning("No text extracted from %s — skipping", pdf_path.name)
            return

        data = extract_invoice_data(text)

        xlsx_path = INVOICES_DIR / (pdf_path.stem + ".xlsx")
        create_excel_file(data, xlsx_path, pdf_path.name)

        dest = PROCESSED_DIR / pdf_path.name
        shutil.move(str(pdf_path), str(dest))
        log.info("Moved to processed: %s", dest.name)

    except Exception:
        log.exception("Failed to process %s", pdf_path.name)


# ---------------------------------------------------------------------------
# Watchdog handler
# ---------------------------------------------------------------------------

class InvoiceHandler(FileSystemEventHandler):
    def on_created(self, event):
        if not event.is_directory and event.src_path.lower().endswith(".pdf"):
            time.sleep(1)  # let the file finish writing
            process_pdf(Path(event.src_path))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    INVOICES_DIR.mkdir(exist_ok=True)
    PROCESSED_DIR.mkdir(exist_ok=True)

    existing = list(INVOICES_DIR.glob("*.pdf"))
    if existing:
        log.info("Processing %d existing PDF(s)…", len(existing))
        for pdf in existing:
            process_pdf(pdf)

    observer = Observer()
    observer.schedule(InvoiceHandler(), str(INVOICES_DIR), recursive=False)
    observer.start()
    log.info("Watching %s for new PDFs — press Ctrl+C to stop", INVOICES_DIR)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


if __name__ == "__main__":
    if not anthropic.Anthropic().api_key:
        log.error("ANTHROPIC_API_KEY not set")
        sys.exit(1)
    main()
