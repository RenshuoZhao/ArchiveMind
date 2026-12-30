"""Dual-mode read-only personnel MCP server (per-user stdio + shared Streamable HTTP).

- stdio mode: launched per session by archive_mcp_client; reads ARCHIVE_MCP_SESSION from
  isolated child environment.
- Streamable HTTP mode: runs as a persistent multi-tenant ASGI server (`stateless_http=True`);
  requires a valid HMAC-signed delegation token (`X-Archive-Delegation-Token` or Bearer) on
  every HTTP request and never falls back to process environment credentials.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# Loading the existing agents package initializes toolkit settings; this
# read-only server never invokes a model and does not require a provider key.
os.environ.setdefault("USE_FAKE_MODEL", "true")

from agents.mcp_auth import MCP_DELEGATION_HEADER, verify_delegated_token  # noqa: E402
from agents.workflow_tools import (  # noqa: E402
    workflow_applied_corrections,
    workflow_change_followups,
    workflow_change_reports,
    workflow_change_reviews,
    workflow_employee,
    workflow_employment_at,
    workflow_employment_evidence,
    workflow_evidence_withdrawals,
    workflow_find_employee,
    workflow_history,
    workflow_review_reopens,
    workflow_revisions,
    workflow_search_evidence,
    workflow_session,
    workflow_transfer_evidence,
)

server = FastMCP("personnel-archive-readonly")
_SESSION_RE = re.compile(r"[A-Za-z0-9._-]{1,256}")


def _resolve_session(ctx_server: FastMCP = server) -> str | None:
    req = None
    try:
        ctx = ctx_server.get_context()
        if ctx is not None and getattr(ctx, "request_context", None) is not None:
            req = getattr(ctx.request_context, "request", None)
    except Exception:
        req = None
    if req is not None:
        headers = getattr(req, "headers", None)
        token = ""
        if headers is not None:
            token = (headers.get(MCP_DELEGATION_HEADER) or "").strip()
            if not token:
                auth = (headers.get("authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
        if not token:
            return None
        try:
            return verify_delegated_token(token, single_use=True)
        except ValueError:
            return None
    session = os.environ.get("ARCHIVE_MCP_SESSION", "")
    return session if _SESSION_RE.fullmatch(session) else None


def _call(tool, arguments):
    session = _resolve_session(server)
    if not session:
        return {"status": "unauthenticated", "message": "需要已认证的业务会话。"}
    token = workflow_session.set(session)
    try:
        return json.loads(tool.invoke(arguments))
    finally:
        workflow_session.reset(token)


async def _acall(tool, arguments, ctx_server: FastMCP):
    session = _resolve_session(ctx_server)
    if not session:
        return {"status": "unauthenticated", "message": "需要已认证的业务会话。"}
    token = workflow_session.set(session)
    try:
        raw = await tool.ainvoke(arguments)
        return json.loads(raw)
    finally:
        workflow_session.reset(token)


@server.tool()
def find_employee(name: str, birth_date: str | None = None) -> dict:
    """Find an authorised employee; ask for clarification when names are ambiguous."""
    return _call(workflow_find_employee, {"name": name, "birth_date": birth_date})


@server.tool()
def get_employee(employee_id: int) -> dict:
    """Read one employee through the existing business authorization checks."""
    return _call(workflow_employee, {"employee_id": employee_id})


@server.tool()
def get_employment_history(employee_id: int) -> dict:
    """Read authorised employment history; end dates are exclusive."""
    return _call(workflow_history, {"employee_id": employee_id})


@server.tool()
def get_employment_at(employee_id: int, as_of: str) -> dict:
    """Query employment at YYYY-MM-DD and report missing or overlapping records."""
    return _call(workflow_employment_at, {"employee_id": employee_id, "as_of": as_of})


@server.tool()
def get_change_reports(employee_id: int, report_id: int | None = None) -> dict:
    """Read change claims; a claim does not prove a change occurred."""
    return _call(workflow_change_reports, {"employee_id": employee_id, "report_id": report_id})


@server.tool()
def get_change_reviews(employee_id: int, report_id: int | None = None) -> dict:
    """Read human review records; they do not establish intent."""
    return _call(workflow_change_reviews, {"employee_id": employee_id, "report_id": report_id})


@server.tool()
def get_applied_corrections(employee_id: int, report_id: int | None = None) -> dict:
    """Read applied correction/renewal lineage with facts; never grants execution permission."""
    return _call(workflow_applied_corrections, {"employee_id": employee_id, "report_id": report_id})


@server.tool()
def get_change_evidence_withdrawals(employee_id: int, report_id: int | None = None) -> dict:
    """Read claim/material link withdrawal history; original evidence is retained."""
    return _call(workflow_evidence_withdrawals, {"employee_id": employee_id, "report_id": report_id})


@server.tool()
def get_change_review_reopens(employee_id: int) -> dict:
    """Read markers blocking original reviewed claims; absence never proves execution permission."""
    return _call(workflow_review_reopens, {"employee_id": employee_id})


@server.tool()
def get_change_followups(employee_id: int) -> dict:
    """Read links between prior and follow-up review claims for an authorised employee."""
    return _call(workflow_change_followups, {"employee_id": employee_id})


@server.tool()
def get_employment_evidence(employee_id: int, evidence_ids: list[int] | None = None) -> dict:
    """Read source materials linked to employment; linkage does not prove truth."""
    return _call(workflow_employment_evidence, {"employee_id": employee_id, "evidence_ids": evidence_ids})


@server.tool()
def search_employment_evidence(employee_id: int, query: str, limit: int = 5) -> dict:
    """Search one authorised employee's source materials and return ranked snippets with offsets."""
    return _call(workflow_search_evidence, {"employee_id": employee_id, "query": query, "limit": limit})


@server.tool()
def get_transfer_revisions(employee_id: int) -> dict:
    """Read transfer audit revisions for an authorised employee."""
    return _call(workflow_revisions, {"employee_id": employee_id})


@server.tool()
def get_transfer_evidence(transfer_id: int) -> dict:
    """Read transfer materials; backend checks access to the transfer's employee."""
    return _call(workflow_transfer_evidence, {"transfer_id": transfer_id})


_HTTP_TOOL_SPECS = (
    ("find_employee", find_employee, workflow_find_employee),
    ("get_employee", get_employee, workflow_employee),
    ("get_employment_history", get_employment_history, workflow_history),
    ("get_employment_at", get_employment_at, workflow_employment_at),
    ("get_change_reports", get_change_reports, workflow_change_reports),
    ("get_change_reviews", get_change_reviews, workflow_change_reviews),
    ("get_applied_corrections", get_applied_corrections, workflow_applied_corrections),
    ("get_change_evidence_withdrawals", get_change_evidence_withdrawals, workflow_evidence_withdrawals),
    ("get_change_review_reopens", get_change_review_reopens, workflow_review_reopens),
    ("get_change_followups", get_change_followups, workflow_change_followups),
    ("get_employment_evidence", get_employment_evidence, workflow_employment_evidence),
    ("search_employment_evidence", search_employment_evidence, workflow_search_evidence),
    ("get_transfer_revisions", get_transfer_revisions, workflow_revisions),
    ("get_transfer_evidence", get_transfer_evidence, workflow_transfer_evidence),
)


def build_http_mcp_server(
    *,
    streamable_http_path: str = "/mcp",
    allowed_hosts: list[str] | None = None,
) -> FastMCP:
    """Construct a persistent stateless Streamable HTTP MCP server with async tools."""
    raw_hosts = os.getenv("ARCHIVE_MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,[::1]:*,archive-mcp:*")
    hosts = allowed_hosts if allowed_hosts is not None else [h.strip() for h in raw_hosts.split(",") if h.strip()]
    http_server = FastMCP(
        "personnel-archive-readonly",
        stateless_http=True,
        json_response=True,
        streamable_http_path=streamable_http_path,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
        ),
    )

    for tool_name, sync_fn, backing_tool in _HTTP_TOOL_SPECS:
        @functools.wraps(sync_fn)
        async def _async_handler(_tool=backing_tool, _srv=http_server, **kwargs):
            return await _acall(_tool, kwargs, _srv)

        http_server.add_tool(_async_handler, name=tool_name, description=sync_fn.__doc__ or "")
    return http_server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ArchiveMind read-only MCP server")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8082)
    args = parser.parse_args()
    if args.transport == "streamable-http":
        import uvicorn

        http_srv = build_http_mcp_server(streamable_http_path="/mcp")
        uvicorn.run(http_srv.streamable_http_app(), host=args.host, port=args.port, log_level="warning")
    else:
        server.run(transport="stdio")
