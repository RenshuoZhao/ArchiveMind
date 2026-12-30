"""One role, one process, one HTTP surface: a card and a JSON-RPC endpoint.

The surface is intentionally tiny. There is no admin route, no OpenAPI schema and no route
that takes a user id from the caller, because the only thing this process may do is answer
a discovered capability for the session that was handed to it.

The business session arrives in a header (`X-Archive-Session`), never in the message body.
That keeps the credential out of anything a model or a transcript would see: the message is
data, the header is transport. The role re-verifies `/api/me` on every attempt, so a stale or
revoked session is refused here as well as at the backend.

Execution is delegated to `a2a.runtime`. Two consequences are visible here:

* `message/send` accepts `configuration.blocking`. The default is `true` because every
  existing caller wants the answer, and making background the default would let callers
  believe a task finished when it had only started.
* `tasks/get` is not a pure read: a request that carries a session is the only way a task
  left `submitted` by a restart can resume, since sessions are never persisted. Polling with
  a session is therefore also the recovery trigger.
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager, nullcontext
from typing import Any, Callable, Mapping

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from a2a import protocol as p
from a2a.faults import Faults
from a2a.roles import Reader, Role
from a2a.runtime import Runtime, Settings
from a2a.store import StoreUnavailable, TaskStore

SESSION_HEADER = "x-archive-session"
SESSION_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,256}")

ReaderFactory = Callable[[str], Reader]


def _session(request: Request) -> str | None:
    value = request.headers.get(SESSION_HEADER, "")
    return value if SESSION_PATTERN.fullmatch(value) else None


def _blocking(params: Mapping[str, Any], rpc_id: Any) -> bool:
    """`configuration.blocking`, defaulting to synchronous execution."""
    configuration = params.get("configuration")
    if configuration is None:
        return True
    if not isinstance(configuration, Mapping):
        raise p.ProtocolError(p.INVALID_PARAMS, "configuration 必须是对象。", rpc_id)
    value = configuration.get("blocking", True)
    if not isinstance(value, bool):
        raise p.ProtocolError(p.INVALID_PARAMS, "configuration.blocking 必须是布尔值。", rpc_id)
    return value


def create_app(role: Role, *, store: TaskStore, url: str, reader_factory: ReaderFactory,
               runtime: Runtime | None = None, recover_on_start: bool = True,
               telemetry=None) -> FastAPI:
    runtime = runtime or Runtime(role, store, reader_factory, faults=Faults.from_env(),
                                 settings=Settings.from_env())
    if telemetry is not None:
        runtime.telemetry = telemetry

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if recover_on_start:
            runtime.recover()
        yield

    app = FastAPI(title=f"a2a-{role.name}", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    card = role.card(url)

    @app.get("/.well-known/agent-card.json")
    async def agent_card() -> JSONResponse:
        # Public by design: discovery precedes authorization. The card carries no data.
        return JSONResponse(card.as_dict(), headers={"Cache-Control": "no-store"})

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok", "role": role.name, "protocolVersion": p.PROTOCOL_VERSION}

    async def send(params: Mapping[str, Any], rpc_id, session: str) -> dict:
        message = p.parse_message(params, rpc_id)
        confirmation = p.parse_confirmation(params, rpc_id)
        if confirmation is not None:
            # A follow-up message in the same context continues the task; it does not create
            # a new one. The decision is addressed to a task id, so there is no guessing.
            return await runtime.confirm(confirmation.task_id, message.message_id,
                                         confirmation.decision, confirmation.note, session)
        review = p.parse_review(params, rpc_id)
        view, _started = await runtime.submit(message_id=message.message_id,
                                              context_id=message.context_id or message.message_id,
                                              text=message.text, session=session,
                                              blocking=_blocking(params, rpc_id),
                                              payload=review.as_dict() if review else None)
        return view

    async def dispatch(payload, session: str) -> dict:
        method, params, rpc_id = p.parse_request(payload)
        if method == p.METHOD_SEND:
            return p.success(rpc_id, await send(params, rpc_id, session))
        task_id = p.parse_task_id(params, rpc_id)
        try:
            task = store.get(task_id)
        except StoreUnavailable:
            raise p.ProtocolError(p.INTERNAL_ERROR, "任务存储不可用。", rpc_id) from None
        if task is None:
            raise p.ProtocolError(p.TASK_NOT_FOUND, "任务不存在。", rpc_id)
        if method == p.METHOD_GET:
            if task["state"] == "submitted":
                # The only credential this process will ever have for this task is the one
                # on this request. Polling is what lets a restarted task continue.
                await runtime.resume(task_id, session)
                task = store.get(task_id) or task
            return p.success(rpc_id, p.task_view(task))
        canceled = runtime.cancel(task_id)
        if canceled is None:
            raise p.ProtocolError(p.TASK_NOT_CANCELABLE, "任务已结束，无法取消。", rpc_id)
        return p.success(rpc_id, p.task_view(canceled))

    @app.post("/")
    async def rpc(request: Request):
        rpc_id = None
        # Continue the caller's trace when one arrives; a fresh one otherwise. The span
        # wraps dispatch so a protocol error is recorded on the same trace as the request.
        span = (runtime.telemetry.remote_span("a2a.rpc", request.headers, role=role.name)
                if runtime.telemetry is not None else nullcontext(None))
        with span as current:
            try:
                payload = p.decode(await request.body())
                if isinstance(payload, dict):
                    rpc_id = payload.get("id")
                    if current is not None:
                        current.set_attribute("rpc.method", str(payload.get("method") or ""))
                session = _session(request)
                if session is None:
                    raise p.ProtocolError(p.UNAUTHENTICATED, "缺少有效的业务会话。", rpc_id)
                method, params, rpc_id = p.parse_request(payload)
                if method == p.METHOD_STREAM:
                    message = p.parse_message(params, rpc_id)
                    review = p.parse_review(params, rpc_id)
                    view, _started = await runtime.submit(
                        message_id=message.message_id,
                        context_id=message.context_id or message.message_id,
                        text=message.text,
                        session=session,
                        blocking=False,
                        payload=review.as_dict() if review else None,
                    )
                    task_id = view["id"]

                    async def event_stream():
                        last_state = None
                        yield f"data: {json.dumps(p.success(rpc_id, view), ensure_ascii=False)}\n\n"
                        last_state = view.get("status", {}).get("state")
                        deadline = asyncio.get_running_loop().time() + 45.0
                        while last_state not in p.TERMINAL and last_state != "input-required":
                            if asyncio.get_running_loop().time() >= deadline:
                                break
                            await asyncio.sleep(0.05)
                            cur = store.get(task_id)
                            if cur is None:
                                break
                            cur_view = p.task_view(cur)
                            cur_state = cur_view.get("status", {}).get("state")
                            if cur_state != last_state or cur_state in p.TERMINAL or cur_state == "input-required":
                                yield f"data: {json.dumps(p.success(rpc_id, cur_view), ensure_ascii=False)}\n\n"
                                last_state = cur_state

                    return StreamingResponse(
                        event_stream(),
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                    )
                body = await dispatch(payload, session)
            except p.ProtocolError as exc:
                body = p.failure(exc.rpc_id if exc.rpc_id is not None else rpc_id, exc.code,
                                 exc.message)
            except StoreUnavailable:
                body = p.failure(rpc_id, p.INTERNAL_ERROR, "任务存储不可用。")
        # A JSON-RPC error is still a 200: the HTTP layer delivered the request.
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    return app
