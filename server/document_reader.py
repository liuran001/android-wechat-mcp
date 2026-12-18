#!/usr/bin/env python3
"""Bounded text extraction from safely exported attachment copies."""
from __future__ import annotations

import codecs
import csv
import html
import json
import os
import re
from pathlib import Path
from typing import Any


TEXT_EXTENSIONS = {".txt", ".md", ".log", ".json", ".xml", ".csv", ".html", ".htm", ".srt", ".vtt"}
DEFAULT_MAX_DOCUMENT_BYTES = 128 * 1024 * 1024
MAX_DOCUMENT_BYTES_ENV = "WECHAT_MCP_MAX_DOCUMENT_BYTES"
XLSX_MAX_SHEETS = 10
XLSX_MAX_ROWS_PER_SHEET = 200
PARSED_BINARY_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls"}


def _document_byte_limit(value: int | str | None = None) -> int:
    if value is None:
        value = os.environ.get(MAX_DOCUMENT_BYTES_ENV)
    try:
        return max(1, int(value)) if value is not None else DEFAULT_MAX_DOCUMENT_BYTES
    except (TypeError, ValueError):
        return DEFAULT_MAX_DOCUMENT_BYTES


def _decode(path: Path, max_bytes: int, source_truncated: bool = False) -> tuple[str, bool]:
    """Decode a bounded prefix without ever reading the whole source file."""
    for encoding in ("utf-8-sig", "gb18030", "utf-16", "utf-8"):
        errors = "replace" if encoding == "utf-8" else "strict"
        decoder = codecs.getincrementaldecoder(encoding)(errors=errors)
        parts: list[str] = []
        try:
            with path.open("rb") as stream:
                remaining = max_bytes
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    parts.append(decoder.decode(chunk, final=False))
                # A byte limit may end in the middle of a multibyte character.
                parts.append(decoder.decode(b"", final=not source_truncated))
            return "".join(parts), source_truncated
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("document", b"", 0, 1, "no supported encoding")


def _bounded(parts: list[str], max_chars: int) -> tuple[str, bool]:
    text = "\n".join(part for part in parts if part is not None)
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "\n…[内容已截断]", True


def read_document(
    path: str | Path,
    max_chars: int = 20000,
    max_pages: int = 30,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        return {"readable": False, "error": "file_not_found"}
    max_chars = max(1000, min(100000, int(max_chars)))
    max_pages = max(1, min(200, int(max_pages)))
    max_bytes = _document_byte_limit(max_bytes)
    ext = path.suffix.lower()
    size = path.stat().st_size
    base: dict[str, Any] = {"path": str(path), "size": size, "extension": ext}
    try:
        if ext in PARSED_BINARY_EXTENSIONS and size > max_bytes:
            return {
                **base,
                "readable": False,
                "error": "file_too_large",
                "max_bytes": max_bytes,
                "limit_reasons": ["max_bytes"],
            }
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            if reader.is_encrypted:
                return {**base, "readable": False, "error": "encrypted_pdf"}
            parts = []
            pages = min(len(reader.pages), max_pages)
            for i in range(pages):
                parts.append(f"\n--- 第 {i + 1} 页 ---\n" + (reader.pages[i].extract_text() or ""))
            text, truncated = _bounded(parts, max_chars)
            return {**base, "readable": True, "format": "pdf", "pages_read": pages, "pages_total": len(reader.pages), "text": text, "truncated": truncated or pages < len(reader.pages)}
        if ext == ".docx":
            from docx import Document
            doc = Document(str(path))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text.strip() for cell in row.cells))
            text, truncated = _bounded(parts, max_chars)
            return {**base, "readable": True, "format": "docx", "paragraphs": len(doc.paragraphs), "tables": len(doc.tables), "text": text, "truncated": truncated}
        if ext == ".pptx":
            from pptx import Presentation
            deck = Presentation(str(path))
            parts = []
            slides = list(deck.slides)[:max_pages]
            for index, slide in enumerate(slides, 1):
                lines = []
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        lines.append(shape.text.strip())
                    if getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            lines.append(" | ".join(cell.text.strip() for cell in row.cells))
                parts.append(f"\n--- 第 {index} 页 ---\n" + "\n".join(lines))
            text, truncated = _bounded(parts, max_chars)
            return {**base, "readable": True, "format": "pptx", "slides_read": len(slides), "slides_total": len(deck.slides), "text": text, "truncated": truncated or len(slides) < len(deck.slides)}
        if ext == ".xlsx":
            from openpyxl import load_workbook
            book = load_workbook(str(path), read_only=True, data_only=True)
            try:
                parts = []
                rows_read = 0
                limit_reasons = []
                row_limited_sheets = []
                sheets_total = len(book.worksheets)
                if sheets_total > XLSX_MAX_SHEETS:
                    limit_reasons.append("max_sheets")
                for sheet in book.worksheets[:XLSX_MAX_SHEETS]:
                    parts.append(f"\n--- 工作表：{sheet.title} ---")
                    rows = sheet.iter_rows(max_row=XLSX_MAX_ROWS_PER_SHEET + 1, values_only=True)
                    for row_number, row in enumerate(rows, 1):
                        if row_number > XLSX_MAX_ROWS_PER_SHEET:
                            row_limited_sheets.append(sheet.title)
                            break
                        values = ["" if v is None else str(v) for v in row]
                        if any(values):
                            parts.append("\t".join(values))
                            rows_read += 1
                if row_limited_sheets:
                    limit_reasons.append("max_rows_per_sheet")
                text, truncated = _bounded(parts, max_chars)
                result = {
                    **base,
                    "readable": True,
                    "format": "xlsx",
                    "sheets": sheets_total,
                    "rows_read": rows_read,
                    "text": text,
                    "truncated": truncated or bool(limit_reasons),
                }
                if limit_reasons:
                    result["limit_reasons"] = limit_reasons
                    result["limits"] = {
                        "max_sheets": XLSX_MAX_SHEETS,
                        "max_rows_per_sheet": XLSX_MAX_ROWS_PER_SHEET,
                    }
                if row_limited_sheets:
                    result["row_limited_sheets"] = row_limited_sheets
                return result
            finally:
                book.close()
        if ext in TEXT_EXTENSIONS:
            text, input_truncated = _decode(path, max_bytes, source_truncated=size > max_bytes)
            if ext in (".html", ".htm"):
                text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
                text = re.sub(r"(?s)<[^>]+>", " ", text)
                text = html.unescape(text)
                text = re.sub(r"[ \t]+", " ", text)
            text, truncated = _bounded([text], max_chars)
            if input_truncated and not truncated:
                text += "\n…[内容已截断]"
            result = {
                **base,
                "readable": True,
                "format": ext.lstrip("."),
                "text": text,
                "truncated": truncated or input_truncated,
            }
            if input_truncated:
                result.update({
                    "max_bytes": max_bytes,
                    "bytes_read": min(size, max_bytes),
                    "limit_reasons": ["max_bytes"],
                })
            return result
        if ext in (".doc", ".ppt", ".xls"):
            return {**base, "readable": False, "error": "legacy_office_requires_conversion"}
        return {**base, "readable": False, "error": "unsupported_document_type"}
    except Exception as exc:
        return {**base, "readable": False, "error": f"{type(exc).__name__}: {exc}"}
