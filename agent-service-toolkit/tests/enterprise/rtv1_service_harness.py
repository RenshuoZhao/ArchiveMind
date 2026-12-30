"""Offline service harness for RTV1: synthetic backend + scripted fake model.

A Fake Model proves API -> graph -> tools -> backend -> response plumbing and
conversation state. It does not measure real model language understanding.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from agents import archive_assistant
from enterprise_eval.rtv1_readonly_backend import start_server
from service import service as service_module
from service.workflow_conversations import ConversationStore

AUTH_SECRET = "fake-secret"


class ScriptedModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def bind_tools(self, tools, **kwargs):
        return self

    def bind(self, **kwargs):
        return self

    async def ainvoke(self, messages, config=None, **kwargs):
        self.calls.append(list(messages))
        if not self.responses:
            raise RuntimeError("script exhausted")
        return self.responses.pop(0)


def tool_call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def final(text):
    return AIMessage(content=text)


def install_graph(monkeypatch, responses):
    fake = ScriptedModel(responses)
    monkeypatch.setattr(archive_assistant, "get_model", lambda name: fake)
    graph = archive_assistant.build_workflow_graph()
    monkeypatch.setattr(service_module, "secure_workflow_graph", graph)
    return fake


@pytest.fixture()
def rtv1_service(monkeypatch):
    server, thread, backend = start_server()
    port = server.server_address[1]
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ARCHIVE_WORKFLOW_TRANSPORT", "direct")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_STRATEGY", "window")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_WINDOW", "65536")
    monkeypatch.setattr(service_module.settings, "AUTH_SECRET", SecretStr(AUTH_SECRET),
                        raising=False)
    monkeypatch.setattr(service_module.settings, "WORKFLOW_QUERY_TIMEOUT_SECONDS", 5,
                        raising=False)
    store = ConversationStore()
    monkeypatch.setattr(service_module, "workflow_conversations", store)
    try:
        yield SimpleNamespace(server=server, backend=backend, store=store, port=port)
    finally:
        server.shutdown()
        server.server_close()


@asynccontextmanager
async def asgi_client():
    transport = httpx.ASGITransport(app=service_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def headers(session="good", csrf="good", bearer=AUTH_SECRET):
    data = {"X-CSRF-TOKEN": csrf}
    if bearer is not None:
        data["Authorization"] = f"Bearer {bearer}"
    return data


async def post_conversation(client, message, *, thread_id=None, answering=True,
                            session="good", csrf="good", bearer=AUTH_SECRET):
    payload = {"message": message, "include_trace": True,
               "answering_clarification": answering}
    if thread_id:
        payload["thread_id"] = thread_id
    return await client.post("/secure-workflow/conversation", json=payload,
                             headers=headers(session, csrf, bearer),
                             cookies={"JSESSIONID": session})


async def post_query(client, message, *, session="good", csrf="good", bearer=AUTH_SECRET):
    return await client.post("/secure-workflow/query",
                             json={"message": message, "include_trace": True},
                             headers=headers(session, csrf, bearer),
                             cookies={"JSESSIONID": session})


def run(coro):
    return asyncio.run(coro)


def trace_tools(data):
    return [(item.get("tool"), item.get("arguments", {}))
            for item in (data.get("trace") or []) if item.get("type") == "tool_call"]
