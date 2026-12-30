"""Tests for dual-mode MCP transport (stdio + Streamable HTTP with token delegation)."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

import agents.archive_mcp_client as mcp_client
import agents.workflow_tools as workflow_tools
import archive_mcp_server
from agents.mcp_auth import (
    MCP_DELEGATION_HEADER,
    issue_delegated_token,
    verify_delegated_token,
)


def test_delegated_token_lifecycle_and_tamper_rejection(monkeypatch):
    monkeypatch.setenv("ARCHIVE_MCP_DELEGATION_SECRET", "unit-test-secret-key")
    tok = issue_delegated_token("sess-hr-1001", ttl_seconds=60, now=1_000.0)
    assert verify_delegated_token(tok, now=1_020.0) == "sess-hr-1001"

    # Expired token fails deterministically
    with pytest.raises(ValueError, match="DELEGATION_TOKEN_EXPIRED"):
        verify_delegated_token(tok, now=1_061.0)

    # Tampered signature / body fails
    parts = tok.split(".")
    bad_sig = parts[0] + "." + parts[1] + "." + ("0" if parts[2][0] != "0" else "1") + parts[2][1:]
    with pytest.raises(ValueError, match="INVALID_DELEGATION_TOKEN"):
        verify_delegated_token(bad_sig, now=1_010.0)

    # Bad session cookie rejected at issue time
    with pytest.raises(ValueError, match="invalid business session"):
        issue_delegated_token("bad cookie; drop table")


def test_validate_mcp_url_blocks_ssrf(monkeypatch):
    monkeypatch.delenv("ARCHIVE_MCP_ALLOWED_HOSTS", raising=False)
    assert mcp_client.validate_mcp_url("http://127.0.0.1:8082/mcp").startswith("http://127.0.0.1")
    assert mcp_client.validate_mcp_url("http://localhost:8082/mcp").startswith("http://localhost")
    assert mcp_client.validate_mcp_url("http://archive-mcp:8082/mcp").startswith("http://archive-mcp")

    with pytest.raises(ValueError, match="not permitted"):
        mcp_client.validate_mcp_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError, match="not permitted"):
        mcp_client.validate_mcp_url("http://evil.example.com/mcp")


@pytest.mark.asyncio
async def test_http_mcp_rejects_missing_delegation_even_with_env_session(monkeypatch):
    monkeypatch.setenv("ARCHIVE_MCP_DELEGATION_SECRET", "http-secret-1")
    monkeypatch.setenv("ARCHIVE_MCP_SESSION", "ambient-env-session-must-not-leak")
    http_srv = archive_mcp_server.build_http_mcp_server(streamable_http_path="/")
    app = http_srv.streamable_http_app()

    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with http_srv.session_manager.run():
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        )
        try:
            async with streamable_http_client(
                "http://127.0.0.1:8000/", http_client=client, terminate_on_close=False
            ) as (r, w, _):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    res = await s.call_tool("get_employee", {"employee_id": 1001})
                    payload = res.structuredContent or json.loads(res.content[0].text)
                    assert payload["status"] == "unauthenticated"
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_http_mcp_concurrent_token_delegation_isolation(monkeypatch):
    monkeypatch.setenv("ARCHIVE_MCP_DELEGATION_SECRET", "http-secret-2")
    monkeypatch.setenv("ARCHIVE_WORKFLOW_TRANSPORT", "mcp_http")
    monkeypatch.setenv("ARCHIVE_MCP_URL", "http://127.0.0.1:8000/")

    seen_sessions: list[str] = []

    async def fake_aget(path: str, event_name: str | None = None) -> str:
        sess = workflow_tools.workflow_session.get() or ""
        seen_sessions.append(sess)
        await asyncio.sleep(0.01)
        return json.dumps({"status": "ok", "data": {"id": 1001, "caller": sess}})

    monkeypatch.setattr(workflow_tools, "_aget", fake_aget)

    http_srv = archive_mcp_server.build_http_mcp_server(streamable_http_path="/")
    app = http_srv.streamable_http_app()

    async with http_srv.session_manager.run():
        shared = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
            auth=mcp_client._DelegatedTokenAuth(),
        )
        monkeypatch.setattr(mcp_client, "_OVERRIDE_HTTP_CLIENT", shared)
        try:
            async def call_for(sess_name: str):
                async with mcp_client.request_mcp_tools(sess_name) as tools:
                    tool = next(t for t in tools if t.name == "workflow_employee")
                    raw = await tool.ainvoke({"employee_id": 1001})
                    return json.loads(raw)

            res_a, res_b = await asyncio.gather(call_for("sess-hr-alice"), call_for("sess-emp-bob"))
            assert res_a["data"]["caller"] == "sess-hr-alice"
            assert res_b["data"]["caller"] == "sess-emp-bob"
            assert sorted(seen_sessions) == ["sess-emp-bob", "sess-hr-alice"]
        finally:
            await shared.aclose()
