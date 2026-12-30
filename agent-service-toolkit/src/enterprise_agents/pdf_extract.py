"""Sandboxed PDF extraction with table reconstruction, scanned-PDF detection, and pluggable OCR.

Runs pypdf parsing inside an isolated child process so malformed/bomb PDFs cannot
exhaust the FastAPI worker heap or hang the event loop. Preserves strict byte,
page, character, timeout, and secret-scanning boundaries.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Callable

from enterprise_agents.sensitive import reject_secrets
from enterprise_agents.store import LedgerError

MAX_PDF_BYTES = 2 * 1024 * 1024
MAX_PDF_PAGES = 20
MAX_PDF_CHARS = 10_000
PDF_PARSE_TIMEOUT_SECONDS = 8.0

_WORKER_SCRIPT = r"""
import io, json, re, sys, unicodedata
from pypdf import PdfReader

data = sys.stdin.buffer.read()
if not data.startswith(b"%PDF-"):
    sys.stdout.write(json.dumps({"error": "PDF_MAGIC_INVALID"}))
    sys.exit(0)

reader = PdfReader(io.BytesIO(data), strict=False)
max_pages = int(sys.argv[1])
max_chars = int(sys.argv[2])
if len(reader.pages) > max_pages:
    sys.stdout.write(json.dumps({"error": "PDF_TOO_MANY_PAGES", "pages": len(reader.pages)}))
    sys.exit(0)


def _split_columns(line: str) -> list[str]:
    cells = [c.strip() for c in re.split(r"\s{3,}|\t+", line.strip()) if c.strip()]
    return cells


def _reconstruct_tables(raw_text: str) -> tuple[str, int]:
    lines = raw_text.splitlines()
    out: list[str] = []
    tables = 0
    i = 0
    while i < len(lines):
        cols = _split_columns(lines[i])
        if len(cols) >= 2:
            block = [cols]
            j = i + 1
            while j < len(lines):
                nxt = _split_columns(lines[j])
                if len(nxt) >= 2 and abs(len(nxt) - len(cols)) <= 1:
                    block.append(nxt)
                    j += 1
                else:
                    break
            if len(block) >= 2:
                width = max(len(r) for r in block)
                norm_rows = [r + [""] * (width - len(r)) for r in block]
                out.append("| " + " | ".join(norm_rows[0]) + " |")
                out.append("| " + " | ".join(["---"] * width) + " |")
                for row in norm_rows[1:]:
                    out.append("| " + " | ".join(row) + " |")
                tables += 1
                i = j
                continue
        stripped = lines[i].strip()
        if stripped:
            out.append(stripped)
        i += 1
    return "\n".join(out).strip(), tables


parts = []
total_chars = 0
tables_detected = 0
image_count = 0
for page in reader.pages:
    try:
        image_count += len(getattr(page, "images", []) or [])
    except Exception:
        pass
    try:
        txt = page.extract_text(extraction_mode="layout") or ""
    except Exception:
        txt = page.extract_text() or ""
    txt = unicodedata.normalize("NFKC", txt).replace("\u200b", "").strip()
    if txt:
        reconstructed, page_tables = _reconstruct_tables(txt)
        tables_detected += page_tables
        if reconstructed:
            total_chars += len(reconstructed)
            if total_chars > max_chars:
                sys.stdout.write(json.dumps({"error": "PDF_TEXT_TOO_LONG"}))
                sys.exit(0)
            parts.append(reconstructed)

text = "\n\n".join(parts).strip()
sys.stdout.write(json.dumps({
    "text": text,
    "pages": len(reader.pages),
    "tables_detected": tables_detected,
    "image_count": image_count,
}, ensure_ascii=False))
"""


def _run_external_ocr_cmd(cmd: str, raw_bytes: bytes) -> str:
    proc = subprocess.run(
        cmd,
        shell=True,
        input=raw_bytes,
        capture_output=True,
        timeout=PDF_PARSE_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise LedgerError("PDF_OCR_FAILED", 422)
    return proc.stdout.decode("utf-8", "replace").strip()


def parse_pdf_sandboxed(
    raw_bytes: bytes,
    *,
    ocr_handler: Callable[[bytes], str] | None = None,
) -> dict[str, object]:
    if not raw_bytes or len(raw_bytes) > MAX_PDF_BYTES:
        raise LedgerError("PDF_SIZE_INVALID", 413 if len(raw_bytes) > MAX_PDF_BYTES else 422)
    if not raw_bytes.startswith(b"%PDF-"):
        raise LedgerError("PDF_MAGIC_INVALID", 422)
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _WORKER_SCRIPT, str(MAX_PDF_PAGES), str(MAX_PDF_CHARS)],
            input=raw_bytes,
            capture_output=True,
            timeout=PDF_PARSE_TIMEOUT_SECONDS,
            env={"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8"},
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise LedgerError("PDF_PARSE_TIMEOUT", 422) from None
    if proc.returncode != 0:
        raise LedgerError("PDF_PARSE_FAILED", 422)
    try:
        payload = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        raise LedgerError("PDF_PARSE_FAILED", 422) from None
    if "error" in payload:
        raise LedgerError(str(payload["error"]), 422)

    text = str(payload.get("text") or "").strip()
    pages = int(payload.get("pages") or 0)
    tables_detected = int(payload.get("tables_detected") or 0)
    image_count = int(payload.get("image_count") or 0)
    meaningful_chars = len(re.sub(r"[\s|_-]+", "", text))
    is_scanned = meaningful_chars == 0 or (image_count > 0 and meaningful_chars < max(20, pages * 15))
    ocr_used = False
    warnings: list[str] = []

    if is_scanned:
        warnings.append("SCANNED_OR_LOW_TEXT_DENSITY")
        ocr_cmd = os.getenv("ARCHIVE_PDF_OCR_CMD", "").strip()
        if ocr_handler is not None or ocr_cmd:
            try:
                ocr_text = ocr_handler(raw_bytes) if ocr_handler is not None else _run_external_ocr_cmd(ocr_cmd, raw_bytes)
            except LedgerError:
                raise
            except Exception:
                raise LedgerError("PDF_OCR_FAILED", 422) from None
            ocr_text = str(ocr_text or "").strip()
            if ocr_text:
                if len(ocr_text) > MAX_PDF_CHARS:
                    raise LedgerError("PDF_TEXT_TOO_LONG", 422)
                text = ocr_text
                ocr_used = True
                warnings.append("OCR_FALLBACK_APPLIED")

    if not text:
        raise LedgerError("PDF_NO_EXTRACTABLE_TEXT", 422)
    if len(text) > MAX_PDF_CHARS:
        raise LedgerError("PDF_TEXT_TOO_LONG", 422)

    reject_secrets(text)
    if ocr_used:
        mode = "ocr"
        quality = "scanned_ocr"
    elif is_scanned:
        mode = "layout"
        quality = "low_density_warning"
    elif tables_detected > 0:
        mode = "layout"
        quality = "tabular_reconstructed"
    else:
        mode = "layout"
        quality = "good"

    return {
        "text": text,
        "pages": pages,
        "tables_detected": tables_detected,
        "image_count": image_count,
        "is_scanned": is_scanned,
        "ocr_used": ocr_used,
        "extraction_mode": mode,
        "extraction_quality": quality,
        "warnings": warnings,
    }
