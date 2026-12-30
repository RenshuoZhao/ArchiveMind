"""Tests for PDF table reconstruction, scanned OCR fallback, and Gateway rate-limit/retry/degradation."""
from __future__ import annotations

import json

import pytest

from core.gateway import (
    AllProvidersUnavailableError,
    CircuitBreaker,
    GatewayRateLimitError,
    RateLimiter,
    ResilientChatModel,
    RetryPolicy,
    build_degraded_assessment,
)
from enterprise_agents.contracts import TaskInput
from enterprise_agents.engine import Engine, validate_assessment
from enterprise_agents.pdf_extract import parse_pdf_sandboxed
from enterprise_agents.store import Ledger, LedgerError


def _pdf_with_stream(stream_bytes: bytes) -> bytes:
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream_bytes)} >> stream\n".encode() + stream_bytes + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for o in objs:
        offs.append(len(out))
        out.extend(o)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offs:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


def test_pdf_table_reconstruction_to_markdown():
    stream = (
        b"BT /F1 12 Tf "
        b"1 0 0 1 72 720 Tm (Employee) Tj 1 0 0 1 210 720 Tm (OldDept) Tj 1 0 0 1 360 720 Tm (NewDept) Tj "
        b"1 0 0 1 72 700 Tm (LinZhou) Tj 1 0 0 1 210 700 Tm (Research) Tj 1 0 0 1 360 700 Tm (Platform) Tj "
        b"ET"
    )
    res = parse_pdf_sandboxed(_pdf_with_stream(stream))
    assert res["tables_detected"] >= 1
    assert res["extraction_quality"] == "tabular_reconstructed"
    assert "| Employee | OldDept | NewDept |" in res["text"]
    assert "| LinZhou | Research | Platform |" in res["text"]


def test_pdf_scanned_detection_and_pluggable_ocr_with_secret_guard():
    scanned_pdf = _pdf_with_stream(b"")  # Valid PDF page with zero extractable text stream
    with pytest.raises(LedgerError) as exc:
        parse_pdf_sandboxed(scanned_pdf)
    assert exc.value.code == "PDF_NO_EXTRACTABLE_TEXT"

    ok = parse_pdf_sandboxed(scanned_pdf, ocr_handler=lambda _b: "林舟调岗证明：原研发部调入测试部。")
    assert ok["is_scanned"] is True
    assert ok["ocr_used"] is True
    assert ok["extraction_mode"] == "ocr"
    assert ok["extraction_quality"] == "scanned_ocr"
    assert "OCR_FALLBACK_APPLIED" in ok["warnings"]

    # OCR output still passes through secret scanning
    with pytest.raises(LedgerError) as sec:
        parse_pdf_sandboxed(scanned_pdf, ocr_handler=lambda _b: "api_key=sk-1234567890abcdef1234567890")
    assert sec.value.code == "SENSITIVE_CONTENT_REJECTED"


@pytest.mark.asyncio
async def test_gateway_rate_limiter_and_transient_retry():
    class TransientOnce:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, inp, config=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("transient timeout")
            return "recovered-on-retry"

    limiter = RateLimiter(max_concurrency=2, max_rpm=2, clock=lambda: 100.0)
    gw = ResilientChatModel(
        TransientOnce(),
        None,
        breaker=CircuitBreaker(failure_threshold=3),
        rate_limiter=limiter,
        retry_policy=RetryPolicy(max_retries=1, base_delay_seconds=0.0, jitter_ratio=0.0),
    )
    # Call 1 consumes 2 RPM tokens (initial + 1 retry) -> recovers cleanly without circuit trip
    assert await gw.ainvoke("hi") == "recovered-on-retry"
    assert gw.breaker.snapshot()["failures"] == 0
    # Next call exceeds 2 RPM quota -> rate limiter raises 429-tagged AllProvidersUnavailableError/GatewayRateLimitError
    with pytest.raises((GatewayRateLimitError, AllProvidersUnavailableError)):
        await gw.ainvoke("hi-again")


@pytest.mark.asyncio
async def test_engine_graceful_degradation_on_total_model_outage(monkeypatch, tmp_path):
    class DeadModel:
        async def ainvoke(self, _messages, config=None):
            raise TimeoutError("provider outage")

    store = Ledger(tmp_path / "degrade.sqlite3")
    task = store.create(
        "hr",
        TaskInput(
            business="material_review",
            request_key="degrade-req-0001",
            material_id="11111111-1111-1111-1111-111111111111",
            as_of="2025-04-01",
        ),
    )

    async def fake_get(path: str):
        if path == "/api/me":
            return {"username": "hr", "role": "HR"}
        if path.endswith("/review-report"):
            return {"taskVersion": 1, "readiness": "REVIEWABLE", "findings": [], "employee": {"id": 1001, "name": "林舟"}}
        if path.startswith("/api/material-tasks/"):
            return {
                "id": "11111111-1111-1111-1111-111111111111",
                "version": 1,
                "state": "READY",
                "title": "调岗通知",
                "content": "林舟自研发部调岗至平台部。",
                "draft_json": json.dumps({"employeeId": 1001}),
            }
        return {}

    # Default (degradation off) still fails strictly with 502 MODEL_UNAVAILABLE
    monkeypatch.delenv("ENTERPRISE_DEGRADE_ON_OUTAGE", raising=False)
    with pytest.raises(LedgerError) as strict:
        await Engine(store, DeadModel()).run(task["id"], "hr", "HR", 0, fake_get)
    assert strict.value.code == "MODEL_UNAVAILABLE"

    # Opt-in outage degradation completes with valid verbatim-cited fallback draft
    task2 = store.create(
        "hr",
        TaskInput(
            business="material_review",
            request_key="degrade-req-0002",
            material_id="11111111-1111-1111-1111-111111111111",
            as_of="2025-04-01",
        ),
    )
    monkeypatch.setenv("ENTERPRISE_DEGRADE_ON_OUTAGE", "true")
    done = await Engine(store, DeadModel()).run(task2["id"], "hr", "HR", 0, fake_get)
    assert done["state"] == "COMPLETED"
    res = json.loads(done["result_json"])
    assert res["metrics"]["degraded"] is True
    assert any(w["code"] == "MODEL_OUTAGE_DEGRADED" for w in res["warnings"])
    validate_assessment(json.dumps(res["assessment"], ensure_ascii=False), res["sources"])
