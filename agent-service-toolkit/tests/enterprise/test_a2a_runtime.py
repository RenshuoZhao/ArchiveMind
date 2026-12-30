"""Runtime guarantees: checkpoints, bounded retry, recovery, confirmation, fault injection.

Everything here is offline: a fake business backend, a real SQLite task store in `tmp_path`,
and injected faults. The point of the file is to pin the recovery *boundary* — what a re-run
is allowed to repeat and what it must never repeat.
"""
import asyncio
import json

import httpx
import pytest

from a2a import protocol as p
from a2a.faults import Faults, SimulatedCrash
from a2a.reader import HttpReader
from a2a.roles import ArchiveRole, TransferDraftRole, WriteError
from a2a.runtime import Runtime, Settings
from a2a.server import create_app
from a2a.store import TaskStore

SESSION = "abc123.session-token"
MATERIAL = "11111111-2222-3333-4444-555555555555"
REPORT_PATH = f"/api/material-tasks/{MATERIAL}/review-report"
TASK_PATH = f"/api/material-tasks/{MATERIAL}"

HISTORY = [
    {"id": 11, "employeeId": 1001, "departmentId": 1, "departmentName": "研发部",
     "validFrom": "2020-01-01", "validTo": "2023-01-01", "current": False},
    {"id": 12, "employeeId": 1001, "departmentId": 2, "departmentName": "产品部",
     "validFrom": "2023-01-01", "validTo": None, "current": True},
]


class FakeBusiness:
    """Stands in for the business service, including its submit idempotency."""

    def __init__(self):
        self.calls: list[str] = []
        self.posts = 0
        self.transfer_id: int | None = None
        self.report = {"taskVersion": 3, "readiness": "REVIEWABLE", "findings": [],
                       "nextActions": ["确认后提交"]}
        self.fail: dict[str, str] = {}
        self.write_error: tuple[str, str, int] | None = None

    async def get(self, path):
        self.calls.append(path)
        if path in self.fail:
            from a2a.roles import ReaderError
            raise ReaderError(self.fail[path])
        if path == "/api/me":
            return {"username": "hr1", "role": "HR"}
        if path == "/api/employees/1001/employment-history":
            return HISTORY
        if path == "/api/employees/1001/employment-evidence":
            return []
        if path == REPORT_PATH:
            if self.transfer_id is not None:
                return {**self.report, "readiness": "SUBMITTED"}
            return self.report
        if path == TASK_PATH:
            return {"id": MATERIAL, "transfer_id": self.transfer_id, "state": "READY"}
        raise AssertionError(f"unexpected read {path}")

    async def post(self, path, payload):
        self.calls.append(path)
        if path != f"/api/material-tasks/{MATERIAL}/submit":
            raise AssertionError(f"unexpected write {path}")
        if self.write_error is not None:
            raise WriteError(*self.write_error)
        if self.transfer_id is not None:
            # Same key and version -> the transfer that already exists. This is the business
            # layer's guarantee, mirrored here so the test can prove it is relied upon.
            return {"id": MATERIAL, "transfer_id": self.transfer_id}
        self.posts += 1
        self.transfer_id = 900 + self.posts
        return {"id": MATERIAL, "transfer_id": self.transfer_id}


def fast_settings(**overrides) -> Settings:
    base = dict(max_attempts=3, lease_seconds=30.0, task_timeout=5.0, backoff_base=0.0,
                backoff_cap=0.0)
    base.update(overrides)
    return Settings(**base)


def build(tmp_path, role, business, *, faults=None, settings=None, name="tasks.sqlite3"):
    store = TaskStore(tmp_path / name)
    runtime = Runtime(role, store, lambda _session: business, faults=faults,
                      settings=settings or fast_settings(), worker_id="worker-a")
    return runtime, store


def submit(runtime, text, message_id="msg-00000001", blocking=True):
    return runtime.submit(message_id=message_id, context_id=message_id, text=text,
                          session=SESSION, blocking=blocking)


# --- checkpoints --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_every_business_read_becomes_a_checkpointed_step(tmp_path):
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness())
    view, _ = await submit(runtime, "查询员工 1001 的任职历史")
    assert view["status"]["state"] == "completed"
    checkpoint = p.task_view(store.get(view["id"]))["metadata"]["checkpoint"]
    assert checkpoint["steps"] == ["/api/me", "/api/employees/1001/employment-history",
                                   "/api/employees/1001/employment-evidence"]
    assert checkpoint["attempt"] == 1


@pytest.mark.asyncio
async def test_the_checkpoint_records_where_a_crash_happened(tmp_path):
    faults = Faults.from_spec("crash_after_step=2")
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness(), faults=faults)
    view, _ = await submit(runtime, "查询员工 1001 的任职历史")
    task = store.get(view["id"])
    assert task["state"] == "working", "a crash must not look like a finished task"
    assert json.loads(task["checkpoint_json"])["steps"] == [
        "/api/me", "/api/employees/1001/employment-history"]
    kinds = [f["kind"] for f in json.loads(task["fault_log_json"])]
    assert "crash" in kinds


# --- bounded retry ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_transient_read_fault_is_retried_and_the_task_completes(tmp_path):
    faults = Faults.from_spec("read_fail=1")
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness(), faults=faults)
    view, _ = await submit(runtime, "查询员工 1001 的任职历史")
    assert view["status"]["state"] == "completed"
    assert view["metadata"]["attempts"] == 2
    kinds = [f["kind"] for f in view["metadata"]["faults"]]
    assert kinds.count("read_fault") == 1 and "retry" in kinds


@pytest.mark.asyncio
async def test_retries_stop_at_the_configured_limit(tmp_path):
    business = FakeBusiness()
    business.fail["/api/employees/1001/employment-history"] = "UNAVAILABLE"
    runtime, store = build(tmp_path, ArchiveRole(), business,
                           settings=fast_settings(max_attempts=3))
    view, _ = await submit(runtime, "查询员工 1001 的任职历史")
    assert view["status"]["state"] == "failed"
    assert view["status"]["errorCode"] == "BUSINESS_UNAVAILABLE"
    assert view["metadata"]["attempts"] == 3
    # One identity read per attempt: the retry loop re-verifies rather than resuming past it.
    assert business.calls.count("/api/me") == 3
    assert business.calls.count("/api/employees/1001/employment-history") == 3


@pytest.mark.asyncio
async def test_a_refusal_is_never_retried(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, ArchiveRole(), business)
    view, _ = await submit(runtime, "查一下张三")
    assert view["status"]["state"] == "rejected"
    assert view["status"]["errorCode"] == "EMPLOYEE_ID_REQUIRED"
    assert view["metadata"]["attempts"] == 1
    assert business.calls == ["/api/me"], "a refusal must not cost a second identity read"


@pytest.mark.asyncio
async def test_a_refused_write_ends_the_task_without_retrying(tmp_path):
    """`STALE_ARCHIVE` is a decision about the data, not a fault: retrying repeats it."""
    business = FakeBusiness()
    business.write_error = ("STALE_ARCHIVE", "档案已变化，请重新核验并确认", 409)
    runtime, store = build(tmp_path, TransferDraftRole(), business,
                           settings=fast_settings(max_attempts=5))
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    final = store.get(task_id)
    assert final["state"] == "failed"
    assert final["error_code"] == "STALE_ARCHIVE"
    # Two attempts in total: one that paused, one that submitted. The *write* was tried
    # exactly once, which is the point — a refusal must not be re-sent.
    assert final["attempts"] == 2
    assert business.calls.count(f"/api/material-tasks/{MATERIAL}/submit") == 1
    assert business.posts == 0


# --- background execution -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_non_blocking_send_returns_before_the_work_finishes(tmp_path):
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness())
    view, started = await submit(runtime, "查询员工 1001 的任职历史", blocking=False)
    assert started is True
    assert view["status"]["state"] == "working"
    await runtime.wait_background()
    assert store.get(view["id"])["state"] == "completed"


@pytest.mark.asyncio
async def test_a_replayed_message_id_does_not_run_the_role_twice(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, ArchiveRole(), business)
    first, _ = await submit(runtime, "查询员工 1001 的任职历史")
    calls = len(business.calls)
    second, started = await submit(runtime, "查询员工 1001 的任职历史")
    assert second["id"] == first["id"] and started is False
    assert len(business.calls) == calls


# --- recovery -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_recovery_requeues_a_stranded_task_and_it_completes_on_the_next_request(tmp_path):
    faults = Faults.from_spec("crash_after_step=1")
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness(), faults=faults)
    view, _ = await submit(runtime, "查询员工 1001 的任职历史", blocking=False)
    await runtime.wait_background()
    task_id = view["id"]
    assert store.get(task_id)["state"] == "working"

    assert runtime.recover() == 1
    assert store.get(task_id)["state"] == "submitted"

    await runtime.resume(task_id, SESSION)
    await runtime.wait_background()
    final = store.get(task_id)
    assert final["state"] == "completed"
    assert final["recoveries"] == 1
    assert final["attempts"] == 2, "the resumed attempt is a second attempt, not a first"
    kinds = [f["kind"] for f in p.task_view(final)["metadata"]["faults"]]
    assert "recovered" in kinds


@pytest.mark.asyncio
async def test_recovery_leaves_a_paused_task_alone(tmp_path):
    runtime, store = build(tmp_path, TransferDraftRole(), FakeBusiness())
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    assert view["status"]["state"] == "input-required"
    assert runtime.recover() == 0, "a paused task waits for a human, not for a worker"
    assert store.get(view["id"])["state"] == "input-required"


@pytest.mark.asyncio
async def test_a_live_lease_cannot_be_stolen(tmp_path):
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness())
    view, _ = await submit(runtime, "查询员工 1001 的任职历史", blocking=False)
    await runtime.wait_background()
    # A finished task is not claimable at all; the point is the lease guard on a live one.
    store.set_state(view["id"], "working")
    store.expire_lease(view["id"])
    store.claim("worker-b", lease_seconds=60.0, task_id=view["id"])
    assert store.claim("worker-c", lease_seconds=60.0, task_id=view["id"]) is None


@pytest.mark.asyncio
async def test_a_task_without_a_session_is_not_executed(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, ArchiveRole(), business)
    task = store.create(role="archive-query", message_id="msg-00000009",
                        context_id="ctx-00000009", text="查询员工 1001 的任职历史")
    view, started = await runtime._start(task["id"], blocking=False)
    assert started is False
    assert view["status"]["state"] == "submitted"
    assert business.calls == [], "no credential, no execution"
    kinds = [f["kind"] for f in p.task_view(store.get(task["id"]))["metadata"]["faults"]]
    assert "no_session" in kinds


# --- confirmation and the one write ------------------------------------------------------

@pytest.mark.asyncio
async def test_the_pause_states_what_it_is_asking_for(tmp_path):
    runtime, store = build(tmp_path, TransferDraftRole(), FakeBusiness())
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    assert view["status"]["state"] == "input-required"
    assert view["metadata"]["awaiting"] == "confirmation"
    assert "确认" in view["status"]["message"]["parts"][0]["text"]
    assert view["artifacts"][0]["metadata"]["task_version"] == 3


@pytest.mark.asyncio
async def test_approval_resumes_the_task_and_writes_exactly_once(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    final = store.get(task_id)
    assert final["state"] == "completed"
    assert business.posts == 1
    artifact = p.task_view(final)["artifacts"][0]["metadata"]
    assert artifact["transfer_id"] == business.transfer_id


@pytest.mark.asyncio
async def test_a_replayed_confirmation_does_not_submit_twice(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    again = await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    assert again["status"]["state"] == "completed"
    assert business.posts == 1


@pytest.mark.asyncio
async def test_a_second_different_confirmation_is_refused(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    with pytest.raises(p.ProtocolError) as exc:
        await runtime.confirm(task_id, "msg-confirm-0002", "approve", "再点一次", SESSION)
    assert "第二次确认" in exc.value.message
    assert business.posts == 1


@pytest.mark.asyncio
async def test_declining_a_pause_writes_nothing(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    declined = await runtime.confirm(view["id"], "msg-confirm-0001", "decline", "材料不对", SESSION)
    assert declined["status"]["state"] == "rejected"
    assert declined["status"]["errorCode"] == "CONFIRMATION_DECLINED"
    assert business.posts == 0


@pytest.mark.asyncio
async def test_a_crash_after_the_write_does_not_create_a_second_transfer(tmp_path):
    """The one case the effect ledger exists for: committed write, lost bookkeeping."""
    business = FakeBusiness()
    faults = Faults.from_spec("write_then_crash=1")
    runtime, store = build(tmp_path, TransferDraftRole(), business, faults=faults)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()

    crashed = store.get(task_id)
    assert crashed["state"] == "working", "the crash must leave the task unfinished"
    assert business.posts == 1, "the business write did land before the crash"

    assert runtime.recover() == 1
    await runtime.resume(task_id, SESSION)
    await runtime.wait_background()

    final = store.get(task_id)
    assert final["state"] == "completed"
    assert business.posts == 1, "recovery must not submit a second transfer"
    metadata = p.task_view(final)["artifacts"][0]["metadata"]
    assert metadata["reconciled"] is True
    assert metadata["transfer_id"] == business.transfer_id
    effect = store.effect_of(task_id, "submit")
    assert effect["state"] == "done" and json.loads(effect["result_json"])["reconciled"] is True


@pytest.mark.asyncio
async def test_a_pending_effect_that_never_landed_is_submitted_after_recovery(tmp_path):
    """The other half of reconciliation: the intent exists, the business says it did not happen."""
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    task_id = view["id"]
    store.effect_begin(task_id, "submit", "a2a-recovered-key")
    assert runtime.recover() == 0
    await runtime.confirm(task_id, "msg-confirm-0001", "approve", "已核对", SESSION)
    await runtime.wait_background()
    assert business.posts == 1
    assert store.effect_of(task_id, "submit")["state"] == "done"


@pytest.mark.asyncio
async def test_a_material_that_is_not_ready_is_refused_before_any_write(tmp_path):
    business = FakeBusiness()
    business.report = {"taskVersion": 3, "readiness": "NEEDS_ATTENTION",
                       "findings": ["请补充500字以内的办理原因"]}
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, f"提交材料 {MATERIAL}")
    assert view["status"]["state"] == "rejected"
    assert view["status"]["errorCode"] == "DRAFT_NOT_READY"
    assert business.posts == 0


@pytest.mark.asyncio
async def test_a_missing_material_id_is_refused_not_guessed(tmp_path):
    business = FakeBusiness()
    runtime, store = build(tmp_path, TransferDraftRole(), business)
    view, _ = await submit(runtime, "把那个调岗材料提交了")
    assert view["status"]["state"] == "rejected"
    assert view["status"]["errorCode"] == "MATERIAL_ID_REQUIRED"
    assert business.posts == 0


# --- server integration -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_confirmation_travels_as_a_message_in_the_same_context(tmp_path):
    business = FakeBusiness()
    store = TaskStore(tmp_path / "tasks.sqlite3")
    runtime = Runtime(TransferDraftRole(), store, lambda _s: business,
                      settings=fast_settings(), worker_id="worker-a")
    app = create_app(TransferDraftRole(), store=store, url="http://127.0.0.1:8093",
                     reader_factory=lambda _s: business, runtime=runtime)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://peer") as http:
        headers = {"X-Archive-Session": SESSION}
        first = (await http.post("/", json=send_body(f"提交材料 {MATERIAL}"), headers=headers)).json()
        task = first["result"]
        assert task["status"]["state"] == "input-required"

        confirm = send_body("确认提交", message_id="msg-confirm-0001", context_id=task["contextId"])
        confirm["params"]["metadata"] = {"confirmation": {"taskId": task["id"],
                                                          "decision": "approve", "note": "已核对"}}
        answered = (await http.post("/", json=confirm, headers=headers)).json()
        assert "error" not in answered
        await runtime.wait_background()

        polled = (await http.post("/", json={"jsonrpc": "2.0", "id": "2", "method": p.METHOD_GET,
                                             "params": {"id": task["id"]}},
                                  headers=headers)).json()["result"]
    assert polled["status"]["state"] == "completed"
    assert business.posts == 1


@pytest.mark.asyncio
async def test_a_confirmation_for_a_task_that_is_not_paused_is_refused(tmp_path):
    business = FakeBusiness()
    store = TaskStore(tmp_path / "tasks.sqlite3")
    runtime = Runtime(ArchiveRole(), store, lambda _s: business, settings=fast_settings())
    app = create_app(ArchiveRole(), store=store, url="http://127.0.0.1:8094",
                     reader_factory=lambda _s: business, runtime=runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://peer") as http:
        headers = {"X-Archive-Session": SESSION}
        task = (await http.post("/", json=send_body("查询员工 1001 的任职历史"),
                                headers=headers)).json()["result"]
        body = send_body("确认", message_id="msg-confirm-0001")
        body["params"]["metadata"] = {"confirmation": {"taskId": task["id"], "decision": "approve"}}
        answered = (await http.post("/", json=body, headers=headers)).json()
    assert answered["error"]["code"] == p.INVALID_PARAMS


# --- the reader's write path --------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_refused_write_is_not_reported_as_a_transient_read_failure():
    """A 409 must reach the role as a business code, not as `UNAVAILABLE`."""
    import httpx as _httpx

    def handler(request: _httpx.Request) -> _httpx.Response:
        if request.url.path == "/api/auth/csrf":
            return _httpx.Response(200, json={"token": "t", "headerName": "X-CSRF-TOKEN"})
        return _httpx.Response(409, json={"code": "STALE_ARCHIVE", "message": "档案已变化"})

    original = _httpx.AsyncClient

    class Patched(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = _httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    _httpx.AsyncClient = Patched
    try:
        reader = HttpReader(SESSION, base_url="http://business")
        with pytest.raises(WriteError) as exc:
            await reader.post("/api/material-tasks/x/submit", {"version": 1})
        assert exc.value.code == "STALE_ARCHIVE" and exc.value.status == 409
    finally:
        _httpx.AsyncClient = original


def send_body(text, message_id="msg-00000001", context_id=None, rpc_id="1"):
    message = {"role": "user", "messageId": message_id, "parts": [{"kind": "text", "text": text}]}
    if context_id:
        message["contextId"] = context_id
    return {"jsonrpc": "2.0", "id": rpc_id, "method": p.METHOD_SEND, "params": {"message": message}}


def test_the_simulated_crash_is_not_an_exception_a_role_handler_would_swallow():
    assert issubclass(SimulatedCrash, BaseException)
    assert not issubclass(SimulatedCrash, Exception)


def test_an_idle_runtime_claims_nothing(tmp_path):
    runtime, store = build(tmp_path, ArchiveRole(), FakeBusiness())
    assert store.claim(runtime.worker_id) is None
    assert asyncio.iscoroutinefunction(runtime.submit)
