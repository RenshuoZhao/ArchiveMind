"""Background execution, step checkpoints, bounded retry and crash recovery.

**Recovery semantics, stated once and enforced below.** The plan asks for a defined
boundary and warns against calling a re-run an exact step-level resumption. This is the
boundary:

1. A task is checkpointed at **business-read boundaries**, not at instruction boundaries.
   The checkpoint says which reads completed and therefore where the task died. It does not
   promise that execution can continue from the middle of a step.
2. Recovery **re-runs the last unfinished step from its start**. That is a re-run, and this
   module never calls it anything else.
3. Re-running a read-only step is safe by construction. Re-running the single write step is
   safe because **the business layer owns the idempotency key**: `submit` returns the
   existing transfer when `submit_key` and `submit_version` match, so a second call cannot
   create a second transfer request.
4. Recovery **always re-verifies authorization**: `/api/me` is read on every attempt by the
   role's template method, and no checkpoint can skip it. Business state is re-validated by
   the backend at submit time (`STALE_ARCHIVE`), not trusted from the checkpoint.
5. The task store (SQLite) and the business database (MySQL) are two systems and no single
   transaction spans them. The gap is covered by the effect ledger: a `pending` row means
   "may have been applied", and recovery **asks the business layer** whether it was, instead
   of assuming either way. When the answer cannot be obtained, the task fails with
   `EFFECT_UNCERTAIN` for a human to reconcile — it is not retried on a guess.

**Why execution is triggered by requests rather than by a free-running worker loop.** The
business session arrives in an HTTP header and is deliberately never written to disk. A
standalone worker process would therefore have to persist a credential to resume anything,
which is worse than the problem it solves. Instead the runtime holds sessions in memory for
the lifetime of the process, executes claimed tasks in the background of the request that
supplied the session, and — after a restart — resumes a task on the next request that
supplies a session for it. Until then the task stays `submitted` and `tasks/get` says so.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from uuid import uuid4

from a2a import protocol as p
from a2a.faults import Faults, SimulatedCrash
from a2a.roles import Outcome, ReaderError, Role, TaskContext
from a2a.store import StoreUnavailable, TaskStore

logger = logging.getLogger(__name__)

# Only these may be retried. `rejected` is a decision, not a fault: retrying a refusal would
# turn "the employee id is missing" into three more identical refusals.
RETRYABLE = frozenset({"BUSINESS_UNAVAILABLE", "EXECUTION_TIMEOUT", "ROLE_EXECUTION_FAILED",
                       "STORE_UNAVAILABLE"})


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    max_attempts: int = 3
    lease_seconds: float = 30.0
    task_timeout: float = 40.0
    backoff_base: float = 0.5
    backoff_cap: float = 8.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(max_attempts=max(1, _env_int("A2A_MAX_ATTEMPTS", 3)),
                   lease_seconds=max(0.5, _env_float("A2A_LEASE_SECONDS", 30.0)),
                   task_timeout=max(1.0, _env_float("A2A_TASK_TIMEOUT", 40.0)),
                   backoff_base=max(0.0, _env_float("A2A_BACKOFF_BASE", 0.5)),
                   backoff_cap=max(0.0, _env_float("A2A_BACKOFF_CAP", 8.0)))

    def backoff(self, attempt: int) -> float:
        return min(self.backoff_cap, self.backoff_base * (2 ** max(0, attempt - 1)))


class _SteppedReader:
    """The session reader seen by a role: counts steps, checkpoints them, injects faults.

    Wrapping the reader rather than instrumenting each role means a step is defined in one
    place — a completed business read — and a new role gets checkpointing without opting in.
    """

    def __init__(self, inner: Any, runtime: "Runtime", task_id: str,
                 steps: list[str], after_step: Callable[[int], None]):
        self.inner = inner
        self.runtime = runtime
        self.task_id = task_id
        self.steps = steps
        self.after_step = after_step

    async def get(self, path: str) -> Any:
        delay = self.runtime.faults.read_delay_seconds()
        if delay:
            await asyncio.sleep(delay)
        injected = self.runtime.faults.read_fault()
        if injected:
            self.runtime.store.record_fault(self.task_id, {"kind": "read_fault", "path": path,
                                                           "at": p.now()})
            raise ReaderError(injected)
        with _tool_span(self.runtime, path):
            value = await self.inner.get(path)
        self.steps.append(path)
        self.after_step(len(self.steps))
        return value

    async def post(self, path: str, payload: Mapping[str, Any]) -> Any:
        delay = self.runtime.faults.read_delay_seconds()
        if delay:
            await asyncio.sleep(delay)
        with _tool_span(self.runtime, path):
            value = await self.inner.post(path, payload)
        self.steps.append(path)
        self.after_step(len(self.steps))
        return value


def _template(path: str) -> str:
    """`/api/employees/1/history` -> `/api/employees/{id}/history`.

    A span is a place where identifiers accumulate; the template keeps the shape of the call
    traceable without writing a person's id into a second system.
    """
    return re.sub(r"\d+", "{id}", path)


def _tool_span(runtime, path):
    if runtime.telemetry is None:
        return nullcontext(None)
    return runtime.telemetry.span("tool.read", tool_path=_template(path))


class Runtime:
    """Owns task execution for one role in one process."""

    def __init__(self, role: Role, store: TaskStore, reader_factory: Callable[[str], Any], *,
                 faults: Faults | None = None, settings: Settings | None = None,
                 worker_id: str | None = None):
        self.role = role
        self.store = store
        self.reader_factory = reader_factory
        self.faults = faults or Faults()
        self.settings = settings or Settings()
        self.worker_id = worker_id or f"{role.name}:{uuid4().hex[:8]}"
        # Attached by the server when tracing is configured. Optional so a bare Runtime in a
        # unit test does not need a span exporter to work.
        self.telemetry = None
        # Session values live here and nowhere else: never in the task row, never in a log.
        self._sessions: dict[str, str] = {}
        self._inflight: dict[str, asyncio.Task] = {}
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ submission

    def remember_session(self, task_id: str, session: str) -> None:
        self._sessions[task_id] = session

    async def submit(self, *, message_id: str, context_id: str, text: str, session: str,
                     blocking: bool, payload: Mapping[str, Any] | None = None
                     ) -> tuple[dict, bool]:
        """Create the task and start it. Returns (task view, whether it was newly started)."""
        task = self.store.create(role=self.role.name, message_id=message_id,
                                 context_id=context_id, text=text, payload=payload)
        if task["state"] != "submitted":
            # Same messageId means the same task: replaying a delegation must not run it twice.
            return p.task_view(task), False
        self.remember_session(task["id"], session)
        return await self._start(task["id"], blocking=blocking)

    async def _start(self, task_id: str, *, blocking: bool) -> tuple[dict, bool]:
        claimed = self.store.claim(self.worker_id, lease_seconds=self.settings.lease_seconds,
                                   task_id=task_id)
        if claimed is None:
            return p.task_view(self.store.get(task_id)), False
        session = self._sessions.get(task_id)
        if session is None:
            # No credential, no execution. Put it back untouched and say why.
            self.store.record_fault(task_id, {"kind": "no_session", "at": p.now()})
            self.store.settle(task_id, self.worker_id, "submitted",
                              message="等待携带业务会话的请求以继续执行。", retry_in=0)
            return p.task_view(self.store.get(task_id)), False
        if blocking:
            await self._run_blocking(claimed, session)
            return p.task_view(self.store.get(task_id)), True
        self._schedule(claimed, session)
        return p.task_view(self.store.get(task_id)), True

    async def _run_blocking(self, task: dict, session: str) -> None:
        """A synchronous caller asked for an answer, so retries happen inside its request.

        Returning `submitted` to a caller that said `blocking: true` would be a non-answer.
        The loop is bounded by `attempts`, which `_retry_or_fail` increments on every failure
        and stops at `max_attempts`, so it cannot spin.
        """
        current = task
        while True:
            await self._execute(current, session)
            row = self.store.get(current["id"])
            if row is None or row["state"] != "submitted":
                return
            delay = max(0.0, (row.get("not_before") or 0) - time.time())
            if delay:
                await asyncio.sleep(delay)
            claimed = self.store.claim(self.worker_id,
                                       lease_seconds=self.settings.lease_seconds,
                                       task_id=current["id"])
            if claimed is None:
                return
            current = claimed

    def _schedule(self, task: dict, session: str) -> None:
        task_id = task["id"]
        if task_id in self._inflight:
            return
        job = asyncio.create_task(self._execute(task, session))
        self._inflight[task_id] = job
        self._background.add(job)

        def done(finished: asyncio.Task) -> None:
            self._inflight.pop(task_id, None)
            self._background.discard(finished)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                logger.warning("A2A background task %s ended with %r", task_id, type(error).__name__)

        job.add_done_callback(done)

    async def wait_background(self) -> None:
        """Await every background job. Tests and the drain path use this; the server does not."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    async def resume(self, task_id: str, session: str, *, blocking: bool = False) -> dict:
        """Give a task the session it was missing, and start it if nothing else owns it.

        This is the whole of cross-restart recovery: the store already put the task back in
        `submitted`, and the next request that carries a session for it is what makes it
        runnable again. `claim` decides whether this request is the one that gets to run it.
        """
        self.remember_session(task_id, session)
        view, _started = await self._start(task_id, blocking=blocking)
        return view

    def cancel(self, task_id: str) -> dict | None:
        """Stop the in-process job, then mark the row. Order matters: a row marked first
        would leave a job running that can still write."""
        job = self._inflight.pop(task_id, None)
        if job is not None:
            job.cancel()
        return self.store.set_state(task_id, "canceled", message="已取消。")

    # ------------------------------------------------------------------ execution

    async def _execute(self, task: dict, session: str) -> dict | None:
        task_id = task["id"]
        # A process that dies cannot increment its own attempt counter, so recoveries count
        # too: otherwise a task that crashes every time would be retried forever.
        attempt = max(int(task.get("attempts") or 0) + 1, int(task.get("recoveries") or 0) + 1)
        checkpoint = json.loads(task["checkpoint_json"]) if task.get("checkpoint_json") else {}
        steps: list[str] = list(checkpoint.get("steps") or [])
        confirmation = self.store.confirmation_of(task_id)
        ctx = TaskContext(
            task_id=task_id,
            attempt=attempt,
            checkpoint=checkpoint,
            payload=json.loads(task["payload_json"]) if task.get("payload_json") else {},
            confirmed=bool(confirmation and confirmation["decision"] == "approve"),
            begin_effect=lambda step, key: self.store.effect_begin(task_id, step, key),
            finish_effect=lambda step, result: self.store.effect_done(task_id, step, result),
            effect_of=lambda step: self.store.effect_of(task_id, step),
            after_write=self._after_write_hook(task_id),
        )

        def checkpoint_step(index: int) -> None:
            self.store.checkpoint(task_id, {"steps": list(steps), "attempt": attempt,
                                            "at": p.now()})
            if self.faults.should_crash_after_step(index):
                raise SimulatedCrash(f"injected crash after step {index}")

        reader = _SteppedReader(self.reader_factory(session), self, task_id, steps,
                                checkpoint_step)
        span = (self.telemetry.span("a2a.task", role=self.role.name, attempt=attempt,
                                    task_id=task_id)
                if self.telemetry is not None else nullcontext(None))
        try:
            with span:
                outcome = await asyncio.wait_for(
                    self.role.handle(task["text"], reader, ctx),
                    timeout=self.settings.task_timeout)
        except SimulatedCrash:
            # Stand in for a process death: the row keeps its lease, so nothing pretends the
            # task finished. `expire_lease` is what the passage of time would have done.
            self.store.record_fault(task_id, {"kind": "crash", "step": len(steps), "at": p.now()})
            logger.warning("A2A task %s crashed after step %s", task_id, len(steps))
            if attempt >= self.settings.max_attempts:
                # A crash on every attempt is not a transient fault; stop spending on it.
                self.store.settle(task_id, self.worker_id, "failed", error_code="REPEATED_CRASH",
                                  message=f"连续 {attempt} 次尝试均在执行中断，已停止恢复。",
                                  attempts=attempt)
                return self.store.get(task_id)
            self.store.expire_lease(task_id)
            return None
        except TimeoutError:
            return self._retry_or_fail(task_id, attempt, "EXECUTION_TIMEOUT",
                                       "角色执行超时，本次尝试未产生结论。")
        except StoreUnavailable:
            return self._retry_or_fail(task_id, attempt, "STORE_UNAVAILABLE",
                                       "任务存储不可用，本次尝试未完成。")
        except Exception:  # noqa: BLE001 - a peer must never receive an internal traceback
            logger.exception("A2A role execution failed")
            return self._retry_or_fail(task_id, attempt, "ROLE_EXECUTION_FAILED",
                                       "角色执行失败，本次尝试未产生结论。")
        return self._settle_outcome(task_id, attempt, outcome)

    def _after_write_hook(self, task_id: str) -> Callable[[], None]:
        """Called by a role immediately after a business write returns, before it reports."""
        def hook() -> None:
            if self.faults.should_crash_after_write():
                self.store.record_fault(task_id, {"kind": "crash_after_write", "at": p.now()})
                raise SimulatedCrash("injected crash after a committed business write")
        return hook

    def _settle_outcome(self, task_id: str, attempt: int, outcome: Outcome) -> dict | None:
        if outcome.state == "input-required":
            self.store.settle(task_id, self.worker_id, "input-required",
                              result=outcome.as_dict(), message=outcome.text,
                              error_code=outcome.error_code, attempts=attempt)
            return self.store.get(task_id)
        if outcome.state == "rejected":
            # A refusal is final. It is recorded with its code and never retried.
            self.store.settle(task_id, self.worker_id, "rejected", result=outcome.as_dict(),
                              error_code=outcome.error_code, message=outcome.text,
                              attempts=attempt)
            return self.store.get(task_id)
        if outcome.state == "failed":
            return self._retry_or_fail(task_id, attempt, outcome.error_code or "ROLE_FAILED",
                                       outcome.text, result=outcome.as_dict())
        self.store.settle(task_id, self.worker_id, "completed", result=outcome.as_dict(),
                          message=outcome.text, attempts=attempt)
        return self.store.get(task_id)

    def _retry_or_fail(self, task_id: str, attempt: int, code: str, message: str,
                       result: dict | None = None) -> dict | None:
        retryable = code in RETRYABLE
        if retryable and attempt < self.settings.max_attempts:
            delay = self.settings.backoff(attempt)
            self.store.record_fault(task_id, {"kind": "retry", "code": code, "attempt": attempt,
                                              "delay": delay, "at": p.now()})
            self.store.settle(task_id, self.worker_id, "submitted", error_code=code,
                              message=f"第 {attempt} 次尝试失败（{code}），将在 {delay:g} 秒后重试。",
                              attempts=attempt, retry_in=delay)
            return self.store.get(task_id)
        reason = ("超过重试上限" if retryable else "不可重试的错误")
        self.store.settle(task_id, self.worker_id, "failed", error_code=code,
                          message=f"{message}（第 {attempt} 次尝试，{reason}）", result=result,
                          attempts=attempt)
        return self.store.get(task_id)

    # ------------------------------------------------------------------ recovery

    def recover(self) -> int:
        """Requeue tasks whose owner is gone. Called once at startup, and by operators.

        `input-required` tasks are untouched: a paused task is waiting for a human, not for a
        worker, and requeueing it would resume work nobody approved.
        """
        recovered = 0
        try:
            stranded = self.store.stranded()
        except StoreUnavailable:
            return 0
        for row in stranded:
            updated = self.store.requeue_stranded(row["id"])
            if updated is None:
                continue
            recovered += 1
            checkpoint = json.loads(row["checkpoint_json"]) if row.get("checkpoint_json") else None
            self.store.record_fault(row["id"], {"kind": "recovered",
                                                "checkpoint": checkpoint, "at": p.now()})
            logger.warning("A2A task %s recovered (lease owner %s)", row["id"],
                           row.get("lease_owner"))
        return recovered

    # ------------------------------------------------------------------ confirmation

    async def confirm(self, task_id: str, message_id: str, decision: str, note: str,
                     session: str) -> dict:
        """Record a human decision and, when approved, resume the task.

        Duplicate delivery is the normal case, not an error: an HTTP client that lost the
        response will retry with the same message id. A *different* message id for a task
        that already has a decision is refused, because two humans clicking approve must not
        produce two submissions.
        """
        row = self.store.get(task_id)
        if row is None:
            raise p.ProtocolError(p.TASK_NOT_FOUND, "任务不存在。")
        existing = self.store.confirmation_of(task_id)
        if existing is not None:
            if existing["message_id"] == message_id:
                self.remember_session(task_id, session)
                return p.task_view(self.store.get(task_id))
            raise p.ProtocolError(p.INVALID_PARAMS, "该任务已有确认记录，不接受第二次确认。")
        if row["state"] != "input-required":
            raise p.ProtocolError(p.INVALID_PARAMS, "该任务当前不在等待确认状态。")
        recorded, status = self.store.confirm(task_id, message_id, decision, note)
        if status != "recorded":
            if recorded and recorded["message_id"] == message_id:
                return p.task_view(self.store.get(task_id))
            raise p.ProtocolError(p.INVALID_PARAMS, "该任务已有确认记录，不接受第二次确认。")
        self.remember_session(task_id, session)
        if decision == "decline":
            self.store.set_state(task_id, "rejected", error_code="CONFIRMATION_DECLINED",
                                 message="业务人员拒绝确认，未提交任何写入。")
            return p.task_view(self.store.get(task_id))
        claimed = self.store.claim(self.worker_id, lease_seconds=self.settings.lease_seconds,
                                   task_id=task_id, from_states=("input-required",))
        if claimed is None:
            return p.task_view(self.store.get(task_id))
        self._schedule(claimed, session)
        return p.task_view(self.store.get(task_id))
